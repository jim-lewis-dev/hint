"""Terminal capture through HINT's normal service lifecycle."""

import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import shlex
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from hint_capture import OUTPUT_LIMIT
from hint_config import HintError, command_deadline
from hint_runtime import RunManager, RuntimeServer, request


def body(command, timeout=5):
    return {"op": "run", "nonce": uuid.uuid4().hex, "timeout": timeout, "command": command}


class TerminalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="hint run ")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for patcher in (patch.dict(os.environ, HOME=str(self.home)),
                        patch("hint_signals.list_signals", return_value={})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.manager = RunManager()
        self.addCleanup(self.manager.close)

    def test_stdout_stderr_status_home_path_and_no_input(self):
        executable = self.home / ".local/bin/example"
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\nprintf 'marker 123' >&2\nexit 43\n")
        executable.chmod(0o755)
        item = body(r"cat; pwd; printf '\000\377no newline'; example")
        with patch("sys.stderr", new_callable=io.StringIO) as journal, patch("hint_playback.SERVICE_MODE", True):
            result = self.manager.dispatch(item)
        self.assertEqual(base64.b64decode(result["stdout"]), bytes(self.home) + b"\n\x00\xffno newline")
        self.assertEqual(base64.b64decode(result["stderr"]), b"marker 123")
        self.assertEqual((result["op"], result["name"], result["code"], result["reason"]), ("run", "HINT-001", 43, ""))
        status = self.manager.status()
        self.assertEqual(status["runs"][0]["exit_code"], 43)
        for text in ("marker", "example", item["nonce"], result["stdout"], result["stderr"]):
            self.assertNotIn(text, json.dumps(status) + journal.getvalue())

    def test_concurrent_pipe_drain_exact_boundary_and_overflow(self):
        # A sequential stdout.read() followed by stderr.read() would deadlock.
        for extra in (0, 1):
            n = OUTPUT_LIMIT // 2
            script = f"import sys; sys.stderr.buffer.write(b'a'*{n}); sys.stdout.buffer.write(b'b'*{n+extra})"
            cmd = shlex.join([sys.executable, "-c", script])
            result = self.manager.dispatch(body(cmd))
            self.assertEqual(base64.b64decode(result["stdout"]), b"b" * n)
            self.assertEqual(base64.b64decode(result["stderr"]), b"a" * n)
            self.assertEqual(result["code"], 125 if extra else 0)
            self.assertEqual(result["reason"], "output limit" if extra else "")
            self.assertEqual(self.manager.status()["runs"][-1]["exit_code"], result["code"])

    def test_timeout_stops_command_group_even_with_closed_pipes(self):
        result = self.manager.dispatch(body("printf before; exec >/dev/null 2>&1; sleep 30 & wait", timeout=1))
        self.assertEqual(base64.b64decode(result["stdout"]), b"before")
        self.assertEqual((result["code"], result["reason"]), (124, "timeout"))
        self.assertEqual(self.manager.status()["active_count"], 0)
        self.assertEqual(self.manager.dispatch(body("exit 0"))["code"], 0)

    def test_invalid_requests_and_short_deadline_do_not_launch(self):
        for change in ({"nonce": "X" * 32}, {"nonce": ""}, {"command": " "}, {"command": "x\0"},
                       {"timeout": True}, {"timeout": 0}, {"timeout": 291}, {"name": "test"}):
            with self.subTest(change=change), self.assertRaises(HintError):
                self.manager.dispatch(dict(body("touch ran"), **change))
        with command_deadline(time.monotonic() + 0.4), self.assertRaises(HintError):
            self.manager.dispatch(body("touch ran"))
        self.assertFalse((self.home / "ran").exists())

    def test_stop_and_duplicate_during_capture_then_update(self):
        item = body("printf secret >> called; exec sleep 30")
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.manager.dispatch, item)
            until = time.monotonic() + 3
            while not (self.home / "called").exists() and time.monotonic() < until:
                time.sleep(0.01)
            status = self.manager.status()
            self.assertNotIn("secret", json.dumps(status))
            self.assertEqual(status["active_count"], 1)
            update = {"op": "prepare_update"}
            self.assertFalse(self.manager.dispatch(update)["ready"])
            with self.assertRaisesRegex(HintError, "Duplicate"):
                self.manager.dispatch(item)
            self.assertEqual(self.manager.control("stop", status["runs"][0]["name"])["count"], 1)
            self.assertEqual(future.result(timeout=2)["code"], 143)
        with self.assertRaisesRegex(HintError, "Duplicate"):
            self.manager.dispatch(item)
        self.assertEqual((self.home / "called").read_text(), "secret")
        self.assertEqual(self.manager.status()["runs"][0]["state"], "stopped")
        self.assertTrue(self.manager.dispatch(update)["ready"])
        with self.assertRaisesRegex(HintError, "update"):
            self.manager.dispatch(body("exit 0"))

    def test_close_stops_capture_and_discards_history(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.manager.dispatch, body("touch started; exec sleep 30"))
            until = time.monotonic() + 3
            while not (self.home / "started").exists() and time.monotonic() < until:
                time.sleep(0.01)
            self.assertTrue((self.home / "started").exists())
            self.manager.close()
            self.assertEqual(future.result(timeout=2)["code"], 143)
        self.assertEqual(self.manager.status()["runs"], [])
        with self.assertRaisesRegex(HintError, "stopping"):
            self.manager.dispatch(body("exit 0"))

    def test_unbounded_writer_is_stopped_and_output_remains_bounded(self):
        result = self.manager.dispatch(body("exec yes abc"))
        self.assertEqual((result["code"], result["reason"]), (125, "output limit"))
        self.assertEqual(len(base64.b64decode(result["stdout"])), OUTPUT_LIMIT)
        self.assertEqual(self.manager.status()["active_count"], 0)

    def test_socket_round_trip(self):
        try:
            with socket.socket(socket.AF_UNIX):
                pass
        except PermissionError:
            if os.environ.get("REQUIRE_LOCAL_IPC") == "1":
                raise
            self.skipTest("Unix sockets unavailable")
        path = self.home / "ipc/control.sock"
        with RuntimeServer(self.manager, path):
            result = request(body("printf hello; exit 9"), path=path)
        self.assertEqual((base64.b64decode(result["stdout"]), result["code"]), (b"hello", 9))
