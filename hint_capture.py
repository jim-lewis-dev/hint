"""Bounded terminal replies for commands owned by the HINT service."""
from __future__ import annotations

import base64
import os
from pathlib import Path
import re
import selectors
import subprocess
import time

from hint_config import HintError, check_deadline
from hint_playback import ManagedAction, SHELL

OUTPUT_LIMIT = 384 * 1024
LABEL = "Terminal command"


class Capture:
    """Keep command text and bytes out of service status and history."""

    def __init__(self, command, timeout, nonce):
        if not isinstance(command, str) or not command.strip() or "\0" in command:
            raise HintError("Supply a nonempty command without NUL characters.")
        if type(timeout) is not int or not 1 <= timeout <= 290:
            raise HintError("Command timeout must be 1 to 290 seconds.")
        if not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{32}", nonce):
            raise HintError("Invalid HINT command identifier.")
        self.command = command
        self.timeout = timeout
        self.nonce = nonce

    def reserve(self, seen):
        # The manager lock serializes check and insertion, including launches
        # still in progress. Do not evict an unexpired ID under load.
        now = time.monotonic()
        while seen and next(iter(seen.values())) <= now:
            seen.popitem(last=False)
        if self.nonce in seen:
            raise HintError("Duplicate command. The original may have run. Check status.")
        if len(seen) >= 4096:
            raise HintError("Too many recent HINT commands. Try again later.")
        seen[self.nonce] = now + 300

    def launch(self, environment, cancelled):
        home = Path.home()
        environment["PATH"] = str(home / ".local/bin") + os.pathsep + (environment.get("PATH") or os.defpath)
        if cancelled():
            raise HintError("Command cancelled before launch.")
        deadline = check_deadline()
        now = time.monotonic()
        self.until = now + self.timeout
        if deadline is not None:
            self.until = min(self.until, deadline - 1)
        if self.until <= now:
            raise HintError("Too little time left to run this command. Nothing was started.")
        try:
            process = subprocess.Popen(
                [SHELL, "-c", "--", self.command], cwd=home, env=environment, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except (OSError, ValueError):
            raise HintError("Could not start the terminal command.") from None
        return ManagedAction(process, kind="run", detail=LABEL, pausable=False)

    def collect(self, action, name):
        process = action.process
        stdout, stderr = bytearray(), bytearray()
        reason = ""
        remaining = OUTPUT_LIMIT
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, stdout)
                selector.register(process.stderr, selectors.EVENT_READ, stderr)
                while selector.get_map() or action.poll() is None:
                    left = self.until - time.monotonic()
                    if left <= 0:
                        reason = "timeout"
                        break
                    # Both pipes can close before the command (or its group)
                    # exits. Avoid blocking forever or spinning on that case.
                    if not selector.get_map():
                        time.sleep(min(left, 0.02))
                        continue
                    for key, _ in selector.select(left):
                        data = os.read(key.fd, min(65536, remaining + 1))
                        if not data:
                            selector.unregister(key.fd)
                            continue
                        key.data.extend(data[:remaining])
                        if len(data) > remaining:
                            reason = "output limit"
                            break
                        remaining -= len(data)
                    if reason:
                        break
        finally:
            try:
                if action.poll() is None:
                    action.stop()
            finally:
                process.stdout.close()
                process.stderr.close()
        code = process.returncode
        if reason:
            code = 124 if reason == "timeout" else 125
        elif code < 0:
            code = 128 - code
        return {
            "op": "run", "name": name, "code": code, "reason": reason,
            "stdout": base64.b64encode(stdout).decode("ascii"),
            "stderr": base64.b64encode(stderr).decode("ascii"),
        }
