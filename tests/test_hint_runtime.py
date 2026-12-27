"""Managed action lifetimes and private IPC, isolated from desktop services."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from hint_config import HintError, command_deadline
from hint_runtime import RunManager, RuntimeServer, _ControlHandler, request


class ClientTimeoutTests(unittest.TestCase):
    def test_local_client_deadline_is_checked_by_service_before_dispatch(self):
        with patch("hint_runtime.socket.socket") as factory, patch("hint_runtime.time") as clock:
            clock.monotonic.return_value = 100
            connection = factory.return_value.__enter__.return_value
            connection.recv.return_value = b'{"ok":true,"value":{"fired":true}}\n'
            request({"op": "fire", "action": "test"}, timeout=1, path="unused.sock")
            raw = connection.sendall.call_args.args[0]
            self.assertEqual(json.loads(raw)["deadline"], 101)
        # Drive the actual stream handler without a desktop service or Unix socket.
        handler = Mock()
        handler.request.getsockopt.return_value = struct.pack("3i", os.getpid(), os.getuid(), os.getgid())
        handler.server.manager.dispatch.return_value = {"fired": True}
        handler.rfile = io.BytesIO(raw)
        handler.wfile = io.BytesIO()
        with patch("hint_config.time") as clock:
            clock.monotonic.return_value = 102
            _ControlHandler.handle(handler)
        handler.server.manager.dispatch.assert_not_called()
        self.assertIn("expired", json.loads(handler.wfile.getvalue())["error"])
        handler.rfile = io.BytesIO(b'{"op":"fire","action":"legacy"}\n')
        handler.wfile = io.BytesIO()
        _ControlHandler.handle(handler)
        handler.server.manager.dispatch.assert_called_once_with({"op": "fire", "action": "legacy"})
        self.assertTrue(json.loads(handler.wfile.getvalue())["ok"])

    def test_remote_worker_forwards_one_monotonic_deadline_to_its_local_service(self):
        deadline = time.monotonic() + 1
        with command_deadline(deadline), patch("hint_runtime.socket.socket") as factory:
            connection = factory.return_value.__enter__.return_value
            connection.recv.return_value = b'{"ok":true,"value":{"fired":true}}\n'
            request({"op": "fire", "action": "test"}, path="unused.sock")
            sent = json.loads(connection.sendall.call_args.args[0])
            self.assertEqual(sent["deadline"], deadline)
            self.assertTrue(all(0 < call.args[0] <= 1 for call in connection.settimeout.call_args_list))

    def test_malformed_or_truncated_local_mutation_reply_is_ambiguous(self):
        for response in (b"broken\n", b'{"ok":true}\n', b'{"ok":true,"value":{}'):
            with self.subTest(response=response), patch("hint_runtime.socket.socket") as factory:
                connection = factory.return_value.__enter__.return_value
                connection.recv.side_effect = [response, b""]
                with self.assertRaisesRegex(HintError, "may have taken effect"):
                    request({"op": "fire", "action": "test"}, path="unused.sock")
                connection.sendall.assert_called_once()

    def test_expiry_during_socket_connect_prevents_send(self):
        with patch("hint_runtime.socket.socket") as factory, patch("hint_runtime.time") as clock:
            clock.monotonic.side_effect = [100, 100, 102]
            connection = factory.return_value.__enter__.return_value
            with self.assertRaises(HintError):
                request({"op": "fire", "action": "test"}, timeout=1, path="unused.sock")
            connection.sendall.assert_not_called()

    def test_socket_timeouts_report_uncertainty_without_retrying_mutations(self):
        # socket.timeout is a distinct exception on Python 3.8. Exercise it even
        # on systems where the real Unix-socket integration test cannot run.
        for operation in ("fire", "status"):
            for stage in ("connect", "sendall", "recv"):
                with self.subTest(operation=operation, stage=stage):
                    with patch("hint_runtime.socket.socket") as factory:
                        connection = factory.return_value.__enter__.return_value
                        getattr(connection, stage).side_effect = socket.timeout("timed out")
                        with self.assertRaises(HintError) as caught:
                            request({"op": operation, "name": "stretch"}, path="unused.sock")
                        message = str(caught.exception)
                        self.assertIn("No reply from the HINT service.", message)
                        ambiguous = operation == "fire" and stage != "connect"
                        self.assertEqual("may have taken effect; it was not retried" in message, ambiguous)
                        self.assertEqual(factory.call_count, 1)
                        self.assertEqual(connection.connect.call_count, 1)
                        self.assertEqual(connection.sendall.call_count, int(stage != "connect"))


class FakeAction:
    def __init__(self, action):
        self.pid = 123
        self.kind = "command"
        self.detail = action
        self.pausable = True
        self.controllable = True
        self.untracked = False
        self.code = None
        self.events = []

    def poll(self):
        return self.code

    def pause(self):
        self.events.append("pause")

    def resume(self):
        self.events.append("resume")

    def stop(self):
        self.events.append("stop")
        self.code = -15


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.definitions = {"stretch": {"action": "original action"}}
        self.patch = patch("hint_signals.list_signals", side_effect=lambda: self.definitions.copy())
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.actions = []

        def launch(action=None, *, popup=None):
            value = FakeAction(popup if popup is not None else action)
            if popup is not None:
                value.kind = "popup"
                value.pausable = False
            self.actions.append(value)
            return value

        self.manager = RunManager(launch, recent_limit=3)
        self.addCleanup(self.manager.close)

    def test_worker_versions_survive_reconnect_and_clear_on_worker_exit(self):
        import hint
        args = hint.parser().parse_args(["--status", "--remote", "beacon"])
        self.assertNotIn("Messaging:", hint.render(self.manager.status(), args))
        self.manager.set_network_versions("nats-py=2.17.0")
        for state in ("connected", "unavailable", "connected"):
            self.manager.set_network_state(state)
            with patch("hint_runtime.request", return_value=self.manager.status()):
                reply = json.loads(hint.command_text("hint --status"))
            self.assertIn("Messaging: nats-py=2.17.0", hint.render(reply, args))
        self.manager.set_network_versions("")
        self.assertNotIn("network_versions", self.manager.status())

    def require_ipc(self):
        try:
            with socket.socket(socket.AF_UNIX):
                pass
        except PermissionError:
            if os.environ.get("REQUIRE_LOCAL_IPC") == "1":
                raise
            self.skipTest("this environment blocks Unix sockets; REQUIRE_LOCAL_IPC=1 makes this a required gate")

    def test_repeated_name_controls_all_runs_and_preserves_launch_snapshot(self):
        for _ in range(2):
            self.manager.dispatch({"op": "fire", "name": "stretch"})
        self.definitions["stretch"]["action"] = "changed action"
        self.manager.dispatch({"op": "fire", "name": "stretch"})
        runs = self.manager.status()["runs"]
        self.assertEqual([run["action"] for run in runs], ["original action", "original action", "changed action"])
        self.assertEqual(self.manager.control("pause", "stretch")["count"], 3)
        self.assertEqual(self.manager.control("pause", "stretch")["already"], 3)
        self.assertEqual(self.manager.control("resume", "stretch")["count"], 3)
        self.assertEqual(self.manager.control("stop", "stretch")["count"], 3)
        self.assertTrue(all(run["state"] == "stopped" for run in self.manager.status()["runs"]))
        self.assertIn("stretch", self.definitions)
        self.assertEqual(self.manager.control("stop", "stretch")["active"], 0)

    def test_temporary_numbers_advance_without_definitions_or_reuse(self):
        first = self.manager.dispatch({"op": "fire", "action": "first"})
        self.assertEqual(first["signal"], "HINT-001")
        self.manager.control("stop", "HINT-001")
        second = self.manager.dispatch({"op": "fire", "action": "second"})
        self.assertEqual(second["signal"], "HINT-002")
        self.assertEqual(set(self.definitions), {"stretch"})
        with self.assertRaisesRegex(HintError, "reserved"):
            self.manager.start("HINT-003", "third")

    def test_saved_and_temporary_popups_have_owned_runs_and_literal_text(self):
        message = 'Dinner!\n"Now"; $HOME; $(touch unexpected)'
        self.definitions["dinner"] = {"popup": message}
        self.assertTrue(self.manager.dispatch({"op": "fire", "name": "dinner"})["fired"])
        temporary = self.manager.dispatch({"op": "fire", "popup": message})
        self.assertEqual(temporary["signal"], "HINT-001")
        runs = self.manager.status()["runs"]
        self.assertEqual([run["popup"] for run in runs], [message, message])
        self.assertTrue(all("action" not in run for run in runs))
        self.assertEqual([run["kind"] for run in runs], ["popup", "popup"])
        self.assertEqual([action.detail for action in self.actions], [message, message])
        self.assertEqual(self.manager.control("pause", "dinner")["unsupported"], 1)
        self.assertEqual(self.manager.control("stop", "dinner")["count"], 1)
        self.assertEqual(self.manager.control("stop", "HINT-001")["count"], 1)

    def test_popup_request_validation_does_not_start_a_run(self):
        for body in ({"op": "fire", "action": "true", "popup": "hello"},
                     {"op": "fire", "name": "stretch", "popup": "hello"},
                     {"op": "fire", "popup": " "}, {"op": "fire", "popup": "a\0b"},
                     {"op": "fire", "popup": 3}):
            with self.subTest(body=body), self.assertRaises(HintError):
                self.manager.dispatch(body)
        self.assertEqual(self.actions, [])

    def test_expired_saved_action_cannot_launch_after_slow_lookup(self):
        with patch("hint_config.time") as clock:
            clock.monotonic.side_effect = [100, 102]
            with command_deadline(101), self.assertRaisesRegex(HintError, "expired"):
                self.manager.dispatch({"op": "fire", "name": "stretch"})
        self.assertEqual(self.actions, [])
        self.assertTrue(self.manager.dispatch({"op": "fire", "name": "stretch"})["fired"])

    def test_expiry_during_path_probe_cancels_before_spawn(self):
        def delayed_launch(action, *, environment, cancelled):
            clock.monotonic.return_value = 102
            cancelled()
            self.fail("expired action passed the launch check")

        manager = RunManager()
        self.addCleanup(manager.close)
        with patch("hint_config.time") as clock, patch("hint_playback.launch", delayed_launch):
            clock.monotonic.return_value = 100
            with command_deadline(101), self.assertRaisesRegex(HintError, "expired"):
                manager.start(None, "test")
        self.assertEqual(manager.status()["active_count"], 0)

    def test_simultaneous_fires_receive_distinct_temporary_names(self):
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda _: self.manager.start(None, "anything"), range(20)))
        self.assertEqual({result["signal"] for result in results},
                         {f"HINT-{number:03d}" for number in range(1, 21)})
        self.assertEqual(self.manager.status()["active_count"], 20)

    def test_blocked_second_launch_keeps_status_controls_and_other_launches_responsive(self):
        self.manager.start("stretch", "already running")
        launching = threading.Event()
        release = threading.Event()
        original_launcher = self.manager._launcher

        def launch(action):
            if action == "blocked network file":
                launching.set()
                self.assertTrue(release.wait(timeout=3), "test did not release launcher")
            return original_launcher(action)

        self.manager._launcher = launch
        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = executor.submit(self.manager.start, "stretch", "blocked network file")
            self.assertTrue(launching.wait(timeout=1))
            try:
                status = executor.submit(self.manager.status).result(timeout=0.5)
                self.assertEqual([run["state"] for run in status["runs"]], ["running", "starting"])
                paused = executor.submit(self.manager.control, "pause", "stretch").result(timeout=0.5)
                self.assertEqual((paused["count"], paused["unsupported"]), (1, 1))
                fired = executor.submit(self.manager.start, None, "independent").result(timeout=0.5)
                self.assertTrue(fired["fired"])
                stopped = executor.submit(self.manager.control, "stop", "stretch").result(timeout=0.5)
                self.assertEqual((stopped["count"], stopped["pending"]), (2, 1))
                self.assertEqual(self.actions[0].events, ["pause", "stop"])
                repeated = executor.submit(self.manager.control, "stop", "stretch").result(timeout=0.5)
                self.assertEqual(repeated["already"], 1)
            finally:
                release.set()
            with self.assertRaisesRegex(HintError, "stopped while starting"):
                pending.result(timeout=1)
        self.assertEqual(self.actions[-1].events, ["stop"])
        self.assertTrue(all(run["state"] == "stopped" for run in self.manager.status("stretch")["runs"]))

    def test_pending_launch_reserves_name_and_blocks_update_until_cancellation_finishes(self):
        launching = threading.Event()
        release = threading.Event()
        original_launcher = self.manager._launcher

        def launch(action):
            if action == "blocked":
                launching.set()
                self.assertTrue(release.wait(timeout=3))
            return original_launcher(action)

        self.manager._launcher = launch
        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = executor.submit(self.manager.start, None, "blocked")
            self.assertTrue(launching.wait(timeout=1))
            try:
                busy = executor.submit(self.manager.dispatch, {"op": "prepare_update"}).result(timeout=0.5)
                self.assertFalse(busy["ready"])
                self.assertEqual(busy["active"], 1)
                next_run = executor.submit(self.manager.start, None, "ready").result(timeout=0.5)
                self.assertEqual(next_run["signal"], "HINT-002")
                self.manager.control("stop", "HINT-002")
                stopped = self.manager.control("stop", "HINT-001")
                self.assertEqual(stopped["pending"], 1)
                self.assertFalse(self.manager.dispatch({"op": "prepare_update"})["ready"])
            finally:
                release.set()
            with self.assertRaisesRegex(HintError, "stopped while starting"):
                pending.result(timeout=1)
        self.assertTrue(self.manager.dispatch({"op": "prepare_update"})["ready"])

    def test_close_cancels_pending_launch_and_stops_child_returned_after_close(self):
        launching = threading.Event()
        release = threading.Event()
        child = FakeAction("late child")

        def launch(action):
            launching.set()
            self.assertTrue(release.wait(timeout=3))
            return child

        self.manager._launcher = launch
        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = executor.submit(self.manager.start, None, "blocked")
            self.assertTrue(launching.wait(timeout=1))
            try:
                executor.submit(self.manager.close).result(timeout=0.5)
            finally:
                release.set()
            with self.assertRaisesRegex(HintError, "stopped while starting"):
                pending.result(timeout=1)
        self.assertEqual(child.events, ["stop"])
        self.assertEqual(self.manager.status()["active_count"], 0)

    def test_failed_launch_releases_pending_run_and_records_failure(self):
        def fail(action):
            raise HintError("Network file could not be read")

        self.manager._launcher = fail
        with self.assertRaisesRegex(HintError, "Network file could not be read"):
            self.manager.start(None, "unavailable")
        status = self.manager.status()
        self.assertEqual(status["active_count"], 0)
        self.assertEqual(status["runs"][-1]["state"], "failed")
        self.assertEqual(status["runs"][-1]["detail"], "Network file could not be read")
        self.assertFalse(any(key.startswith("_") for key in status["runs"][-1]))
        self.assertTrue(self.manager.dispatch({"op": "prepare_update"})["ready"])

    def test_failed_stop_of_cancelled_late_child_remains_retryable(self):
        child = FakeAction("late child")
        stop = child.stop
        child.stop = lambda: (_ for _ in ()).throw(HintError("temporary control failure"))

        def launch(action):
            self.manager.control("stop", "stretch")
            return child

        self.manager._launcher = launch
        with self.assertRaisesRegex(HintError, "Could not stop cancelled run"):
            self.manager.start("stretch", "blocked")
        self.assertEqual(self.manager.status("stretch")["active_count"], 1)
        child.stop = stop
        result = self.manager.control("stop", "stretch")
        self.assertEqual((result["count"], result["pending"]), (1, 0))
        self.assertEqual(child.events, ["stop"])

    def test_builtin_launcher_receives_a_stable_session_and_live_cancellation_check(self):
        launching = threading.Event()
        release = threading.Event()
        options = {}
        child = FakeAction("late child")

        def launch(action, *, environment, cancelled):
            options.update(environment=environment, cancelled=cancelled)
            launching.set()
            self.assertTrue(release.wait(timeout=3))
            return child

        self.manager._launcher = None
        with patch.dict(os.environ, {"DISPLAY": ":before"}), patch("hint_playback.launch", side_effect=launch):
            with ThreadPoolExecutor(max_workers=2) as executor:
                pending = executor.submit(self.manager.start, None, "blocked")
                self.assertTrue(launching.wait(timeout=1))
                try:
                    self.assertFalse(options["cancelled"]())
                    session = executor.submit(self.manager.dispatch, {
                        "op": "session", "environment": {"DISPLAY": ":after"}
                    }).result(timeout=0.5)
                    self.assertTrue(session["updated"])
                    self.assertEqual(options["environment"]["DISPLAY"], ":before")
                    self.assertEqual(os.environ["DISPLAY"], ":after")
                    self.manager.control("stop", "HINT-001")
                    self.assertTrue(options["cancelled"]())
                finally:
                    release.set()
                with self.assertRaisesRegex(HintError, "stopped while starting"):
                    pending.result(timeout=1)
        self.assertEqual(child.events, ["stop"])

    def test_deleted_definition_does_not_hide_or_orphan_running_action(self):
        self.manager.dispatch({"op": "fire", "name": "stretch"})
        self.definitions.clear()
        self.assertEqual(len(self.manager.status("stretch")["runs"]), 1)
        self.assertEqual(self.manager.control("stop", "stretch")["count"], 1)

    def test_partial_control_reports_unsupported_and_failures(self):
        for _ in range(3):
            self.manager.start("stretch", "anything")
        self.actions[1].pausable = False
        self.manager._active[1]["pausable"] = False
        self.actions[2].pause = lambda: (_ for _ in ()).throw(HintError("unavailable"))
        result = self.manager.control("pause", "stretch")
        self.assertEqual((result["count"], result["unsupported"], len(result["failed"])), (1, 1, 1))
        self.assertEqual(result["failed"][0]["reason"], "unavailable")

    def test_terminal_history_is_bounded_and_preserves_exit_status(self):
        for code in range(5):
            self.manager.start(None, "anything")
            self.actions[-1].code = code
            self.manager.status()
        runs = self.manager.status()["runs"]
        self.assertEqual(len(runs), 3)
        self.assertEqual([run["exit_code"] for run in runs], [2, 3, 4])
        self.assertTrue(all(run["state"] == "failed" for run in runs))
        self.manager.start(None, "anything")
        self.actions[-1].code = 0
        self.assertEqual(self.manager.status()["runs"][-1]["state"], "finished")

    def test_untracked_launcher_exit_is_not_claimed_as_closed_window(self):
        self.manager.start(None, "external document")
        self.actions[-1].untracked = True
        self.actions[-1].code = 0
        result = self.manager.status()["runs"][-1]
        self.assertEqual(result["state"], "launched")
        self.assertEqual(result["tracking"], "unavailable")

    def test_untracked_launcher_failure_is_failed(self):
        self.manager.start(None, "external document")
        self.actions[-1].untracked = True
        self.actions[-1].code = 3
        result = self.manager.status()["runs"][-1]
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["exit_code"], 3)

    def test_corrupt_definitions_do_not_hide_or_prevent_control_of_live_runs(self):
        self.manager.start("stretch", "anything")
        self.manager.start(None, "anything")
        with patch("hint_signals.list_signals", side_effect=HintError("invalid signals.json")):
            result = self.manager.status()
            self.assertEqual(result["definitions"], {})
            self.assertEqual(result["display_times"], {})
            self.assertEqual(result["definitions_error"], "invalid signals.json")
            self.assertEqual(result["active_count"], 2)
            self.assertEqual(len(self.manager.status("stretch")["runs"]), 1)
            self.assertEqual(self.manager.control("pause", "stretch")["count"], 1)
            self.assertEqual(self.manager.control("stop", "stretch")["count"], 1)
            self.assertEqual(self.manager.control("stop", "HINT-001")["count"], 1)
            self.assertEqual(self.manager.control("stop", "stretch")["active"], 0)

    def test_status_includes_server_formatted_schedule_times(self):
        self.definitions["stretch"]["time"] = "2027-02-10 09:00:00"
        with patch("hint_signals.display_time", return_value="2027-02-10 09:00:00 CST"):
            result = self.manager.status()
        self.assertEqual(result["display_times"], {"2027-02-10 09:00:00": "2027-02-10 09:00:00 CST"})

    def test_slow_definition_read_does_not_hold_the_run_registry_lock(self):
        self.manager.start("stretch", "anything")
        reading = threading.Event()
        release = threading.Event()
        stopped = threading.Event()

        def read():
            reading.set()
            release.wait(timeout=2)
            return self.definitions.copy()

        def stop():
            self.manager.control("stop", "stretch")
            stopped.set()

        with patch("hint_signals.list_signals", side_effect=read):
            status_thread = threading.Thread(target=self.manager.status)
            status_thread.start()
            self.assertTrue(reading.wait(timeout=1))
            stop_thread = threading.Thread(target=stop)
            stop_thread.start()
            try:
                self.assertTrue(stopped.wait(timeout=0.5), "storage read blocked stop")
            finally:
                release.set()
                status_thread.join(timeout=2)
                stop_thread.join(timeout=2)

    def test_busy_update_does_not_interrupt_runs_and_idle_lease_blocks_new_work(self):
        self.manager.start("stretch", "anything")
        self.assertFalse(self.manager.dispatch({"op": "prepare_update"})["ready"])
        self.assertEqual(self.actions[-1].events, [])
        self.manager.control("stop", "stretch")
        lease = self.manager.dispatch({"op": "prepare_update"})
        self.assertTrue(lease["ready"])
        with self.assertRaisesRegex(HintError, "preparing an update"):
            self.manager.start(None, "anything")
        with patch("hint_signals.fire_due") as due:
            self.manager.tick()
            due.assert_not_called()
        with self.assertRaisesRegex(HintError, "Invalid"):
            self.manager.dispatch({"op": "cancel_update", "token": "other"})
        self.manager.dispatch({"op": "cancel_update", "token": lease["token"]})
        self.assertTrue(self.manager.start(None, "anything")["fired"])

    def test_expired_update_lease_does_not_leave_service_stuck(self):
        self.manager.dispatch({"op": "prepare_update"})
        self.manager._update_deadline = time.monotonic() - 1
        self.assertTrue(self.manager.start(None, "anything")["fired"])

    def test_session_refresh_is_whitelisted_and_does_not_restart_active_runs(self):
        with patch.dict(os.environ, {"DISPLAY": ":old", "WAYLAND_DISPLAY": "wayland-old",
                                     "XAUTHORITY": "/old/auth", "XDG_SESSION_TYPE": "x11",
                                     "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/bus"}):
            self.manager.start("stretch", "anything")
            result = self.manager.dispatch({"op": "session", "environment": {
                "WAYLAND_DISPLAY": "wayland-new", "XDG_SESSION_TYPE": "wayland"
            }})
            self.assertTrue(result["updated"])
            self.assertNotIn("DISPLAY", os.environ)
            self.assertNotIn("XAUTHORITY", os.environ)
            self.assertEqual(os.environ["WAYLAND_DISPLAY"], "wayland-new")
            self.assertEqual(os.environ["XDG_SESSION_TYPE"], "wayland")
            self.assertEqual(os.environ["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/run/user/bus")
            self.assertEqual(self.manager.status()["active_count"], 1)
            self.assertEqual(self.actions[0].events, [])
            self.manager.dispatch({"op": "session", "environment": {"DISPLAY": ":new"}})
            self.assertNotIn("WAYLAND_DISPLAY", os.environ)
            self.assertNotIn("XDG_SESSION_TYPE", os.environ)
            self.assertEqual(os.environ["DISPLAY"], ":new")

    def test_session_rejects_other_environment_keys_and_invalid_values_atomically(self):
        before = dict(os.environ)
        for environment in ({"DISPLAY": ":1", "PATH": "/untrusted"},
                            {"DISPLAY": ":1", "HOME": "/untrusted"},
                            {"DISPLAY": 1}, {"DISPLAY": ":1\0"},
                            {"XAUTHORITY": "/auth"}, {"DISPLAY": ""}, None):
            with self.subTest(environment=environment), self.assertRaises(HintError):
                self.manager.dispatch({"op": "session", "environment": environment})
            self.assertEqual(dict(os.environ), before)

    def test_tick_passes_owned_launcher_and_close_stops_owned_runs(self):
        with patch("hint_signals.fire_due") as due:
            self.manager.tick()
            due.assert_called_once_with(launcher=self.manager.start)
        self.manager.start(None, "anything")
        self.manager.close()
        self.assertIn("stop", self.actions[-1].events)
        with self.assertRaisesRegex(HintError, "stopping"):
            self.manager.start(None, "anything")

    @unittest.skipUnless(all(hasattr(os, name) for name in ("waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT")),
                         "requires non-reaping child-exit observation")
    def test_tick_reaps_finished_child_without_status_or_another_launch(self):
        from hint_playback import launch
        actions = []

        def owned_launch(action):
            run = launch(action)
            actions.append(run)
            return run

        manager = RunManager(owned_launch)
        try:
            manager.start("clock", "exit 0")
            pid = actions[0].pid
            deadline = time.monotonic() + 3
            event = None
            while event is None and time.monotonic() < deadline:
                # Observe completion without collecting the child ourselves.
                event = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                if event is None:
                    time.sleep(0.005)
            self.assertIsNotNone(event, "owned child did not finish")
            self.assertEqual(event.si_status, 0)
            with patch("hint_signals.fire_due"):
                manager.tick()
            with self.assertRaises(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
            self.assertEqual(manager.status("clock")["runs"][0]["state"], "finished")
        finally:
            manager.close()

    def test_real_commands_pause_resume_stop_without_touching_unrelated_process(self):
        manager = RunManager()
        unrelated = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            manager.start("stretch", "exec sleep 30")
            manager.start("stretch", "exec sleep 30")
            children = [run["pid"] for run in manager.status()["runs"]]
            self.assertEqual(manager.control("pause", "stretch")["count"], 2)
            for pid in children:
                deadline = time.monotonic() + 1
                event = None
                while event is None and time.monotonic() < deadline:
                    event = os.waitid(os.P_PID, pid, os.WSTOPPED | os.WNOHANG | os.WNOWAIT)
                    if event is None:
                        time.sleep(0.005)
                self.assertIsNotNone(event, "owned child did not actually suspend")
            self.assertEqual(manager.control("resume", "stretch")["count"], 2)
            manager.control("pause", "stretch")
            stopped = manager.control("stop", "stretch")
            self.assertEqual(stopped["count"], 2)
            self.assertEqual(stopped["pending"], 0)
            self.assertEqual(manager.status()["active_count"], 0)
            self.assertIsNone(unrelated.poll())
        finally:
            manager.close()
            unrelated.terminate()
            unrelated.wait(timeout=2)

    def test_ipc_roundtrip_permissions_duplicate_service_and_cleanup(self):
        self.require_ipc()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime/control.sock"
            with RuntimeServer(self.manager, path):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                result = request({"op": "fire", "name": "stretch"}, path=path)
                self.assertTrue(result["fired"])
                with self.assertRaisesRegex(HintError, "already running"):
                    RuntimeServer(path=path).start()
                self.assertEqual(request({"op": "status"}, path=path)["active_count"], 1)
                self.assertEqual(request({"op": "stop", "name": "stretch"}, path=path)["count"], 1)
            self.assertFalse(path.exists())
            self.assertFalse(any(path.parent.glob("*.json")))
            with self.assertRaisesRegex(HintError, "not running"):
                request({"op": "status"}, path=path)

    def test_bad_requests_do_not_launch_anything(self):
        self.require_ipc()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "control.sock"
            with RuntimeServer(self.manager, path):
                for body in ({"op": "unknown"}, {"op": "fire", "name": "stretch", "extra": 1},
                             {"op": "fire", "name": "stretch", "action": "inline"}):
                    with self.subTest(body=body), self.assertRaises(HintError):
                        request(body, path=path)
                with socket.socket(socket.AF_UNIX) as connection:
                    connection.connect(str(path))
                    connection.sendall(b"not JSON\n")
                    reply = json.loads(connection.recv(65536))
                    self.assertFalse(reply["ok"])
                self.assertEqual(self.actions, [])

    def test_no_retry_after_lost_fire_reply(self):
        self.require_ipc()
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "stall.sock")
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(path)
                server.listen(2)
                seen = []

                def stall():
                    connection, _ = server.accept()
                    with connection:
                        seen.append(connection.recv(65536))
                        time.sleep(0.15)

                thread = threading.Thread(target=stall)
                thread.start()
                with self.assertRaisesRegex(HintError, "may have taken effect; it was not retried"):
                    request({"op": "fire", "action": "anything"}, timeout=0.05, path=path)
                thread.join(timeout=1)
                self.assertEqual(len(seen), 1)


if __name__ == "__main__":
    unittest.main()
