"""Read live HINT versions. Keep LAN identities and submitted commands off public services."""
from __future__ import annotations

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import queue
import re
import threading
import time
from urllib.request import Request, urlopen

import hint_network as network
from hint_config import NAME

GIT = {"HINT": "hint", "Messenger": "agent_messenger", "Transport": "nats_transport"}
PACKAGES = ("human-interrupt", "agent-messenger", "nats-transport-wrapper", "nats-py")
SOURCES = {key: f"https://api.github.com/repos/jim-lewis-dev/{repo}/git/ref/heads/main"
           for key, repo in GIT.items()}
SOURCES["nats-py"] = "https://pypi.org/pypi/nats-py/json"
SOURCES["nats-server"] = "https://api.github.com/repos/nats-io/nats-server/releases/latest"
STABLE = re.compile(r"[0-9]{1,8}(?:\.[0-9]{1,8}){2}")
REVISION = re.compile("[0-9a-f]{40}")


def broker_info(transport):
    """Read the handshake on the actual discovery session. Never return a URL or credentials."""
    try:
        # The wrapper currently exposes connectivity but no server metadata.
        return _handshake(transport._nc) if transport.is_connected else {}
    except (AttributeError, TypeError, ValueError, OverflowError):
        return {}


def _handshake(client):
    try:
        url = client.connected_url
        version = client.connected_server_version
        number = f"{version.major}.{version.minor}.{version.patch}"
        if version.prerelease:
            number += "-" + version.prerelease
        if version.build:
            number += "+" + version.build
        if (number != "0.0.0-unknown" and
                re.fullmatch(r"[0-9A-Za-z.+-]{3,80}", number) and
                re.fullmatch(r"[A-Za-z0-9._:%-]+", url.hostname or "") and url.port):
            host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
            return {"endpoint": f"{host}:{url.port}", "version": number}
    except (AttributeError, TypeError, ValueError, OverflowError):
        pass
    return {}


def _reference(component):
    request = Request(SOURCES[component], headers={"User-Agent": "HINT-version-check"})
    with urlopen(request, timeout=3) as response:
        data = json.loads(response.read(1024 * 1024))
    if component in GIT:
        value = data["object"]["sha"]
        if data["object"]["type"] == "commit" and REVISION.fullmatch(value):
            return value[:12]
    elif component == "nats-py":
        value = data["info"]["version"]
        if STABLE.fullmatch(value) and not data["info"].get("yanked"):
            return value
    elif data["draft"] is False and data["prerelease"] is False:
        tag = data["tag_name"]
        if tag.startswith("v") and STABLE.fullmatch(tag[1:]):
            return tag[1:]
    return None


async def _roster():
    """Use the paired updater's signed inventory, never a checkout as proof of a running worker."""
    from hint_run import _paired
    _, node = _paired(client=True)
    from exchange import connection
    async with connection(node) as (nc, client):
        info = await client.ask("upgrade-info")
        names = sorted(info["reports"])
        if (node.name not in names or info["coordinator"] not in names or
                not all(NAME.fullmatch(host) for host in names)):
            raise ValueError("Invalid roster")
        return {"hosts": names, "coordinator": info["coordinator"], "broker": _handshake(nc)}


def _checks(paired):
    # Bound the whole lookup even if a resolver or an HTTPS response stalls.
    results = queue.Queue()
    jobs = {key: (lambda key=key: _reference(key)) for key in SOURCES}
    if paired:
        jobs["roster"] = lambda: asyncio.run(asyncio.wait_for(_roster(), 3))

    def fetch(key):
        try:
            value = jobs[key]()
        except Exception:
            value = None
        results.put((key, value))

    for key in jobs:
        threading.Thread(target=fetch, args=(key,), daemon=True).start()
    return results, len(jobs)


def _packages(raw):
    fields = {}
    if isinstance(raw, str) and len(raw) <= 1024:
        for item in raw.split():
            key, _, value = item.partition("=")
            if key in PACKAGES:
                valid = re.fullmatch(r"[0-9][A-Za-z0-9.+!_-]{0,39}(?:@[0-9a-f]{12})?", value)
                fields[key] = value if valid and key not in fields else "?"
    return [fields.get(key, "?") for key in PACKAGES]


def _worker(host, settings, deadline):
    try:
        budget = deadline - time.monotonic()
        if budget <= 0:
            return {"error": "probe deadline"}
        status = network._run_client("remote", config=settings, timeout=budget,
                                     recipient=network._recipient(host), argv=["--status"])
        if status.get("error"):
            return {"error": "status unavailable"}
        if status.get("host") != host or status.get("op") != "status":
            return {"error": "unverified reply"}
        if status.get("service") != "running" or status.get("network") != "connected":
            return {"error": "worker unavailable"}
        if not status.get("network_versions"):
            return {"error": "no version report"}
        return {"packages": _packages(status["network_versions"])}
    except (network.HintError, AttributeError, OSError, ValueError):
        return {"error": "no verified reply"}


def _compare(value, reference):
    if not reference or not STABLE.fullmatch(value):
        return "unknown"
    if value == reference:
        return "current"
    current, target = (tuple(map(int, s.split("."))) for s in (value, reference))
    return "update" if current < target else "ahead"


def _check(row, refs):
    if "error" in row:
        return row["error"]
    if not any(refs.get(key) for key in (*GIT, "nats-py")):
        return "upstream unknown"
    issues = []
    for label, package in zip(GIT, row["packages"]):
        revision = package.partition("@")[2]
        if not refs.get(label) or not revision:
            issues.append(label + " unknown")
        elif revision != refs[label]:
            issues.append(label + " differs")
    client = _compare(row["packages"][-1], refs.get("nats-py"))
    if client != "current":
        issues.append("nats-py " + client)
    return ", ".join(issues) or "current"


def collect():
    settings = network._configured()
    paired = (Path.home() / ".local/share/sync-subset/config.json").is_file()
    deadline = time.monotonic() + 4
    pending, count = _checks(paired)
    warnings = []
    try:
        discovery = network.discovery(settings, inventory=True)
        hosts = set(network._peer_names(discovery["hosts"]))
        broker = discovery["broker"]
    except (network.HintError, OSError, KeyError, TypeError):
        hosts, broker = set(), {}
        warnings.append("Discovery failed. HINT replies are unconfirmed.")
    hosts.add(network.hostname())
    workers = {}
    # Start answering peers immediately while upstream checks are still running.
    with ThreadPoolExecutor(max_workers=8) as pool:
        limit = time.monotonic() + 7
        for host in sorted(hosts):
            workers[host] = pool.submit(_worker, host, settings, limit)
        refs = {}
        for _ in range(count):
            try:
                key, value = pending.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            refs[key] = value
        roster = refs.pop("roster", None)
        if paired and not roster:
            warnings.append("Paired computer list unavailable. Some computers may be missing.")
        if roster:
            paired_broker = roster.get("broker")
            if paired_broker and not broker:
                broker = dict(paired_broker)
                warnings.append("Broker version from the paired sync-subset connection only.")
            elif paired_broker and paired_broker != broker:
                warnings.append("HINT and paired broker reports differ. Check the configured endpoints.")
            # The updater folds case. HINT addresses use the spelling from discovery.
            known = {host.lower() for host in hosts}
            for name in roster["hosts"]:
                if name.lower() not in known:
                    workers[name] = pool.submit(_worker, name, settings, time.monotonic() + 7)
        rows = {host: workers[host].result() for host in sorted(workers, key=str.lower)}
    spellings = Counter(host.lower() for host in rows)
    for host, row in rows.items():
        row["check"] = _check(row, refs)
        if spellings[host.lower()] > 1:
            row["check"] = "ambiguous hostname"
    broker["check"] = _compare(broker.get("version", ""), refs.get("nats-server"))
    current = (not warnings and broker["check"] == "current" and
               all(row["check"] == "current" for row in rows.values()))
    return dict(hosts=rows, broker=broker, references=refs, roster=roster,
                warnings=warnings, current=current)


def report(result, table):
    refs = result["references"]
    rows, versions = [], {}
    for host, row in result["hosts"].items():
        packages = row.get("packages", ["-"] * 4)
        rows.append([host, *(p.partition("@")[0] for p in packages), row["check"]])
        if "packages" in row:
            revisions = tuple(p.partition("@")[2] or "?" for p in packages[:3])
            versions.setdefault(revisions, []).append(host)
    lines = [table(["COMPUTER", "HINT", "MESSENGER", "TRANSPORT", "NATS-PY", "CHECK"], rows)]
    main = tuple(refs.get(key) or "?" for key in GIT)
    for revisions, hosts in versions.items():
        if revisions == main and "?" not in main:
            continue
        label = "Running" if len(versions) == 1 else ", ".join(hosts)
        lines.append(label + "  " + "  ".join(f"{k} {v}" for k, v in zip(GIT, revisions)))
    label = "Running = GitHub main" if list(versions) == [main] and "?" not in main else "GitHub main"
    lines.append(label + "  " + "  ".join(f"{k} {v}" for k, v in zip(GIT, main)))
    lines.append("PyPI  nats-py " + (refs.get("nats-py") or "?"))
    broker = result["broker"]
    lines.append("NATS broker  {}  running {}  latest stable {}  {}".format(
        broker.get("endpoint", "?"), broker.get("version", "?"), refs.get("nats-server") or "?",
        broker["check"]))
    if result["roster"]:
        roster = result["roster"]
        extra = [host for host in result["hosts"] if host.lower() not in roster["hosts"]]
        lines.append("Paired inventory from " + roster["coordinator"] + " + live discovery")
        if extra:
            lines.append("Outside paired inventory  " + ", ".join(extra))
    elif not result["warnings"]:
        lines.append("Live discovery only. Offline computers may be missing.")
    lines.extend(result["warnings"])
    if any(not refs.get(key) for key in SOURCES):
        lines.append("Some upstream checks failed. A question mark means unverified.")
    return "\n".join(lines)
