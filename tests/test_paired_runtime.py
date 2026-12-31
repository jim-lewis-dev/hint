"""Use a harmless zip module in a disposable home. Never read a real pairing."""
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import hint_run
from hint_config import HintError


class PairedRuntime(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(Path, "home", return_value=self.home))
        stack.enter_context(patch.dict(sys.modules))
        stack.enter_context(patch.object(hint_run, "_LEGACY_IMPORTS", {}))
        for key in ("identity", "exchange"):
            sys.modules.pop(key, None)
        self.legacy = self.home / ".local/bin/sync-subset"
        self.current = self.home / ".local/share/sync-subset/runtime/current.pyz"
        self.legacy.parent.mkdir(parents=True)
        self.current.parent.mkdir(parents=True)
        with ZipFile(self.legacy, "w") as app:
            app.writestr("identity.py", "class Installation:\n"
                         "    def __init__(self, home): self.home = home\n"
                         "    def load(self): return self\n")
            app.writestr("exchange.py", "tested = True\n")
        self.legacy.chmod(0o700)

    def test_stable_origin_for_long_running_receiver_and_publisher(self):
        before = sys.path[:]
        self.current.symlink_to(self.legacy)
        identity, node = hint_run._paired()
        self.assertEqual(node.home, self.home)
        self.assertEqual(Path(identity.__file__).parent, self.current)
        self.legacy.replace(self.current)
        self.current.with_name("active.json").write_text("{}")
        new = self.legacy.with_name("first")
        new.symlink_to(self.current)
        for name in ("second", "third"):
            new = new.rename(new.with_name(name))
            self.assertIs(hint_run._paired(client=True)[0], identity)
            self.assertEqual(Path(sys.modules["exchange"].__file__).parent, self.current)
        self.assertEqual(sys.path, before)

    def test_legacy_regular_file_only_before_migration(self):
        self.assertEqual(hint_run._archive(self.home), self.legacy)
        self.current.with_name("active.json").write_text("{}")
        with self.assertRaises(HintError):
            hint_run._paired()

    def test_older_worker_adopts_new_stable_link_before_first_move(self):
        previous = hint_run._paired(client=True)[0]
        self.current.symlink_to(self.legacy)
        current = hint_run._paired(client=True)[0]
        self.assertIsNot(current, previous)
        self.assertEqual(Path(current.__file__).parent, self.current)
        self.legacy.replace(self.current)
        self.assertIs(hint_run._paired()[0], current)

    def test_untrusted_links_missing_and_writable_targets_fail_closed(self):
        original = self.legacy.read_bytes()
        other = self.legacy.with_name("other")
        other.write_bytes(original)
        self.current.symlink_to(other)
        with self.assertRaises(HintError):
            hint_run._paired()
        self.current.unlink()
        self.current.symlink_to(self.legacy)
        self.legacy.chmod(0o722)
        with self.assertRaises(HintError):
            hint_run._paired()
        self.legacy.unlink()
        with self.assertRaises(HintError):
            hint_run._paired()
        self.legacy.symlink_to(other)
        with self.assertRaises(HintError):
            hint_run._paired()
        self.current.unlink()
        with self.assertRaises(HintError):
            hint_run._paired()
        self.assertNotIn("identity", sys.modules)

    def test_foreign_cached_module_is_rejected_without_path_leak(self):
        before = sys.path[:]
        self.current.symlink_to(self.legacy)
        sys.modules["identity"] = os
        with self.assertRaises(HintError):
            hint_run._paired(client=True)
        self.assertEqual(sys.path, before)
