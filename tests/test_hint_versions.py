"""Read-only worker inventory, unknowns, upstream releases and terminal output."""
import contextlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import hint
import hint_completion
import hint_network
import hint_versions as versions

STACK = ("human-interrupt=0.3.0@aaaaaaaaaaaa agent-messenger=0.2.0@bbbbbbbbbbbb "
         "nats-transport-wrapper=0.4.0@cccccccccccc nats-py=2.17.0")
REFS = {"HINT": "a"*12, "Messenger": "b"*12, "Transport": "c"*12,
        "nats-py": "2.17.0", "nats-server": "2.15.4"}


class Versions(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.refs = REFS.copy()
        self.roster = {"hosts": ["oak", "pine"], "coordinator": "oak"}
        self.workers = {"oak": STACK, "Pine": STACK}
        self.server = "2.15.4"
        self.requests = []
        self.settings = {"nats_server": "nats://user:private@oak:17422"}
        stack.enter_context(patch.object(hint, "config", return_value=self.settings))
        stack.enter_context(patch.object(hint_network, "hostname", return_value="oak"))
        stack.enter_context(patch.object(hint_network, "_run_client", side_effect=self.reply))
        stack.enter_context(patch.object(Path, "is_file", return_value=True))
        stack.enter_context(patch.object(versions, "_roster", return_value=self.roster))
        stack.enter_context(patch.object(versions, "_reference", side_effect=self.refs.get))

    def reply(self, kind, **kwargs):
        self.assertIs(kwargs["config"], self.settings)
        if kind == "discover":
            self.assertTrue(kwargs["inventory"])
            return {"hosts": ["hint_server_" + h for h in self.workers],
                    "broker": {"endpoint": "oak:17422", "version": self.server}}
        self.assertEqual(kind, "remote")
        self.assertEqual(kwargs["argv"], ["--status"])
        host = kwargs["recipient"][len("hint_server_"):]
        self.requests.append(host)
        if host not in self.workers:
            raise hint.HintError("secret connection error")
        return {"host": host, "op": "status", "network_versions": self.workers[host],
                "service": "running", "network": "connected", "definitions": {"private": "secret"}}

    def invoke(self, expected):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(hint.main(["--versions"]), expected, out.getvalue())
        text = out.getvalue()
        self.assertNotIn("secret", text)
        self.assertNotIn("private", text)
        return text

    def test_live_versions_and_fresh_upstreams(self):
        report = self.invoke(0)
        self.assertCountEqual(self.requests, ["Pine", "oak"])
        self.assertIn("oak:17422  running 2.15.4", report)
        self.assertIn("0.3.0", report)
        self.assertIn("aaaaaa", report)
        self.assertIn("Pine", report)
        self.assertEqual(report.count("current"), 3)

    def test_slow_discovery_uses_original_broker_and_keeps_peer_case(self):
        calls = []
        def slow(kind, **kwargs):
            if kind == "discover":
                calls.append(kwargs)
                if len(calls) == 1:
                    raise hint.HintError("discovery timed out")
                self.assertEqual(kwargs["config"]["nats_server"], self.settings["nats_server"])
                self.assertGreaterEqual(kwargs["config"]["discovery_timeout_seconds"], 5)
                kwargs["config"] = self.settings
            return self.reply(kind, **kwargs)
        with patch.object(hint_network, "_run_client", side_effect=slow):
            self.invoke(0)
        self.assertEqual(len(calls), 2)
        self.assertCountEqual(self.requests, ["oak", "Pine"])
        self.assertNotIn("discovery_timeout_seconds", self.settings)

    def test_paired_handshake_survives_discovery_outage_without_false_success(self):
        self.roster["broker"] = {"endpoint": "oak:17422", "version": "2.10.7"}
        with patch.object(hint_network, "_run_client", side_effect=hint.HintError("secret")):
            report = self.invoke(1)
        self.assertIn("Discovery failed", report)
        self.assertIn("running 2.10.7  latest stable 2.15.4  update", report)

    def test_two_different_broker_reports_fail_verification(self):
        self.roster["broker"] = {"endpoint": "other:3999", "version": self.server}
        self.assertIn("differ", self.invoke(1))

    def test_same_version_different_git_commit_and_numeric_updates(self):
        self.workers["Pine"] = STACK.replace("a"*12, "d"*12).replace("2.17.0", "2.9.0")
        self.server = "2.10.29"
        text = self.invoke(1)
        self.assertIn("HINT differs", text)
        self.assertIn("d"*12, text)
        self.assertIn("nats-py update", text)
        self.assertIn("running 2.10.29  latest stable 2.15.4  update", text)

    def test_offline_member_additional_discovery_and_older_worker(self):
        self.roster["hosts"].append("away")
        self.workers["extra"] = ""
        text = self.invoke(1)
        self.assertIn("away", text)
        self.assertIn("no verified reply", text)
        self.assertIn("extra", text)
        self.assertIn("no version report", text)
        self.assertCountEqual(self.requests, ["Pine", "oak", "extra", "away"])

    def test_no_false_current_when_roster_or_upstream_is_missing(self):
        self.refs.clear()
        with patch.object(versions, "_roster", side_effect=ValueError("private")):
            text = self.invoke(1)
        self.assertNotIn("current", text)
        self.assertIn("Paired computer list unavailable", text)
        self.assertIn("2.17.0", text)
        self.assertIn("2.15.4", text)

    def test_malformed_or_ambiguous_results(self):
        self.workers["oak"] = STACK + " agent-messenger=1.0.0"
        self.workers["pine"] = STACK
        self.workers["odd"] = "human-interrupt=1.0.0\x1b[31m nats-py=2.20.0"
        text = self.invoke(1)
        self.assertNotIn("\x1b", text)
        self.assertIn("ambiguous hostname", text)
        self.assertIn("Messenger unknown", text)
        self.assertIn("nats-py ahead", text)

    def test_mismatched_status_and_no_network(self):
        with patch.object(hint_network, "_run_client", return_value={"host": "wrong"}):
            text = self.invoke(1)
        self.assertIn("Discovery failed", text)
        self.assertIn("unverified reply", text)
        with patch.object(hint, "config", return_value={"nats_server": None}):
            with self.assertRaises(hint.HintError):
                hint.run(["--versions"])

    def test_local_only_operation_and_completion(self):
        for option in ("--remote=oak", "--status", "--ready", "--versions", "--timeout=5"):
            with self.assertRaises(hint.HintError):
                hint.run(["--versions", option])
        self.assertIn("error", json.loads(hint.command_text("hint --versions")))
        self.assertEqual(hint_completion.complete(["hint", "--ver"], 1), ["--versions"])
        self.assertEqual(hint_completion.complete(["hint", "--versions", ""], 2), ["--help"])
        self.assertNotIn("--versions", hint_completion.complete(["hint", "--remote=oak", ""], 2))
        self.assertFalse(self.requests)


class Sources(unittest.TestCase):
    def read(self, key, data):
        with patch.object(versions, "urlopen", return_value=io.BytesIO(json.dumps(data).encode())) as fetch:
            actual = versions._reference(key)
        url = fetch.call_args[0][0].full_url
        self.assertIn(urlsplit(url).hostname, ("api.github.com", "pypi.org"))
        self.assertTrue(url.startswith("https://"))
        return actual

    def test_fixed_release_sources_and_no_prereleases(self):
        self.assertEqual(self.read("HINT", {"object": {"type": "commit", "sha": "a"*40}}), "a"*12)
        self.assertIsNone(self.read("HINT", {"object": {"type": "commit", "sha": "bad"}}))
        self.assertEqual(self.read("nats-py", {"info": {"version": "2.18.0"}}), "2.18.0")
        self.assertIsNone(self.read("nats-py", {"info": {"version": "3.0.0", "yanked": True}}))
        release = dict(tag_name="v2.12.3", draft=False, prerelease=False)
        self.assertEqual(self.read("nats-server", release), "2.12.3")
        self.assertIsNone(self.read("nats-server", dict(release, prerelease=True)))
        self.assertIsNone(self.read("nats-server", dict(release, tag_name="v3.0.0-rc1")))
        self.assertEqual(versions._compare("2.14.0-rc1", "2.14.0"), "unknown")

    def test_handshake_never_returns_credentials(self):
        number = SimpleNamespace(major=2, minor=12, patch=4, prerelease="", build="")
        client = SimpleNamespace(connected_url=urlsplit("tls://u:secret@[::1]:5270"),
                                 connected_server_version=number)
        transport = SimpleNamespace(is_connected=True, _nc=client)
        self.assertEqual(versions.broker_info(transport), dict(endpoint="[::1]:5270", version="2.12.4"))
        transport.is_connected = False
        self.assertEqual(versions.broker_info(transport), {})
        self.assertEqual(versions.broker_info(object()), {})
