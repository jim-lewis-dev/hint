"""Public CLI and paired command authorization, independent of a live broker."""
import asyncio
import base64
import contextlib
import io
import json
import shlex
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import hint
from hint_config import HintError
import hint_run
from hint_runtime import RunManager


class TerminalCLI(unittest.TestCase):
    def invoke(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = hint.main(list(args))
        return code, output.getvalue(), errors.getvalue()

    def test_local_uses_run_manager_and_preserves_each_stream(self):
        manager = RunManager()
        self.addCleanup(manager.close)
        with patch("hint_runtime.request", side_effect=lambda body, timeout: manager.dispatch(body)), \
                patch("hint_network._run_client") as network:
            result = self.invoke("--run", "printf 'two words'; printf 'warning' >&2; exit 37")
            self.assertEqual(result, (37, "two words", "warning"))
            network.assert_not_called()

    def test_invalid_options_and_unsigned_network_commands_never_launch(self):
        with patch("hint.execute") as execute, patch("hint_runtime.request") as service:
            for args in (["--run", " "], ["--run", "x", "--timeout", "0"],
                         ["--run", "x", "--timeout", "291"], ["--run", "x", "--remote"],
                         ["--remote", "--run", "x"], ["--timeout", "2", "--fire", "name"],
                         ["--run", "x", "--popup", "x"], ["--run", "x", "--fire", "name"]):
                self.assertNotEqual(self.invoke(*args)[0], 0)
            for text in ("hint --run whoami", "hint --run=whoami", "hint _run execute '{}'"):
                self.assertIn("error", json.loads(hint.command_text(text)))
            execute.assert_not_called()
            service.assert_not_called()

    def test_piped_bytes_and_terminal_controls(self):
        data = b"hi\x1b]52;c;AAA\x07\n\t\x00\xff"
        tty = io.StringIO()
        tty.isatty = lambda: True
        hint_run._write(tty, data)
        self.assertNotIn("\x1b", tty.getvalue())
        self.assertNotIn("\x07", tty.getvalue())
        self.assertIn("\n\t", tty.getvalue())
        pipe = io.TextIOWrapper(io.BytesIO())
        hint_run._write(pipe, data)
        self.assertEqual(pipe.buffer.getvalue(), data)

    def test_no_partial_stdout_from_invalid_reply(self):
        with patch("hint_run.execute", return_value=dict(op="run", code=0, reason="",
                                                         stdout="aGk=", stderr="***")):
            code, output, errors = self.invoke("--run", "printf hi")
        self.assertEqual(output, "")
        self.assertNotEqual(code, 0)
        self.assertIn("Invalid command result", errors)


class CoordinatorReads(unittest.IsolatedAsyncioTestCase):
    async def test_only_repeat_a_lost_inventory_request_on_a_new_connection(self):
        calls = []
        class Unavailable(ValueError):
            pass
        @contextlib.asynccontextmanager
        async def connection(node):
            async def ask(op):
                calls.append(op)
                if len(calls) == 1:
                    raise Unavailable("timeout")
                return {"coordinator": "hub", "publishers": ["desk"]}
            yield None, SimpleNamespace(ask=ask)
        module = SimpleNamespace(connection=connection, Unavailable=Unavailable)
        with patch.dict("sys.modules", exchange=module), patch.object(asyncio, "sleep"):
            self.assertEqual(await hint_run._coordinator(SimpleNamespace(name="desk")), "hub")
        self.assertEqual(calls, ["upgrade-info", "upgrade-info"])

    async def test_untrusted_reply_does_not_retry_or_send_a_command(self):
        module = SimpleNamespace(Unavailable=OSError)
        with patch.dict("sys.modules", exchange=module), patch.object(hint_run, "_send") as send, \
                patch.object(module, "connection", side_effect=ValueError("signature"), create=True) as connect:
            with self.assertRaisesRegex(HintError, "No command sent"):
                await hint_run._coordinator(SimpleNamespace(name="desk"))
            connect.assert_called_once()
            send.assert_not_called()


class PairedRun(unittest.TestCase):
    """Record approved test messages in place of the optional updater archive."""

    def setUp(self):
        self.registry = {"keys": {"hub": "hub", "sender": "sender", "peer": "peer"},
                         "updater_publishers": ["hub", "sender"]}
        self.proofs = []
        self.calls = []
        self.alter = lambda method, data: data
        self.manager = RunManager()
        self.addCleanup(self.manager.close)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.site = "sender"
        self.stack.enter_context(patch("hint_run._paired", side_effect=self.pair))
        self.stack.enter_context(patch("hint_run._coordinator", return_value="hub"))
        self.stack.enter_context(patch("hint_network._configured", return_value={"nats_server": "nats://test:4321"}))
        self.stack.enter_context(patch("hint_network._run_client", side_effect=self.network))
        self.service = self.stack.enter_context(patch("hint_runtime.request",
            side_effect=lambda body, timeout: self.manager.dispatch(body)))

    def pair(self, client=False):
        return self, SimpleNamespace(name=self.site, coordinator=self.site == "hub",
                                     key=self.site, pub=self.site, hub="hub", registry="test")

    def read(self, path):
        return self.registry

    def sign(self, key, data):
        self.proofs.append((key, json.dumps(data, sort_keys=True)))
        return len(self.proofs) - 1

    def verify(self, key, data, signature):
        if self.proofs[signature] != (key, json.dumps(data, sort_keys=True)):
            raise ValueError("unverified")

    def network(self, kind, *, config, recipient, argv):
        self.assertEqual(config["nats_server"], "nats://test:4321")
        self.site = recipient[len("hint_server_"):]
        self.calls.append((self.site, argv[1]))
        try:
            wire = shlex.join(["hint", *argv])
            if argv[1] == "execute":
                self.last = wire
            return self.alter(argv[1], json.loads(hint.command_text(wire)))
        finally:
            self.site = "sender"

    def test_round_trip_signed_once_and_refuse_replay(self):
        result = hint.run(["--remote", "peer", "--run", "printf '%s' \"don't repeat\"", "--timeout", "4"])
        self.assertEqual(self.calls, [("peer", "hello"), ("hub", "authorize"), ("peer", "execute")])
        self.assertEqual(base64.b64decode(result["stdout"]), b"don't repeat")
        self.assertEqual(self.service.call_args.kwargs["timeout"], 8)
        self.assertTrue(all("repeat" not in text for key, text in self.proofs))
        self.site = "peer"
        self.assertIn("Duplicate", json.loads(hint.command_text(self.last))["error"])
        self.assertEqual(len(self.manager._recent), 1)
        self.service.reset_mock()
        for wire in (self.last.replace("printf", "another"), self.last.replace("peer", "other")):
            self.assertIn("error", json.loads(hint.command_text(wire)))
        with patch("hint_run._SESSION", "1" * 32):
            self.assertIn("error", json.loads(hint.command_text(self.last)))
        with patch("hint_run.time.time", return_value=time.time() + 90):
            self.assertIn("error", json.loads(hint.command_text(self.last)))
        self.site = "another"
        self.assertIn("error", json.loads(hint.command_text(self.last)))
        self.service.assert_not_called()

    def test_wrong_role_or_unknown_receiver(self):
        for peer in ("unknown", "peer"):
            if peer == "peer":
                self.registry["updater_publishers"] = ["hub"]
            with self.assertRaises(HintError):
                hint.run(["--run", "true", "--remote", peer])
        self.service.assert_not_called()

    def test_old_peer_fails_without_fallback(self):
        self.alter = lambda method, data: {"error": "old peer"}
        with self.assertRaisesRegex(HintError, "No command sent"):
            hint.run(["--remote", "peer", "--run", "true"])
        self.assertEqual(self.calls, [("peer", "hello")])
        self.service.assert_not_called()

    def test_offline_before_send_never_claims_execution(self):
        with patch("hint_network._run_client", side_effect=HintError("timeout")) as network:
            with self.assertRaisesRegex(HintError, "No command sent"):
                hint.run(["--remote", "peer", "--run", "true"])
            network.assert_called_once()
        self.service.assert_not_called()

    def test_tampered_result_or_lost_reply_does_not_repeat(self):
        def tamper(method, data):
            if method == "execute":
                data["body"]["result"]["code"] = 0
            return data

        def lose(method, data):
            if method == "execute":
                raise HintError("Lost reply")
            return data

        for change in (tamper, lose):
            self.alter = change
            self.service.reset_mock()
            with self.assertRaisesRegex(HintError, "No verified result"):
                hint.run(["--run", "exit 17", "--remote", "peer"])
            self.service.assert_called_once()
