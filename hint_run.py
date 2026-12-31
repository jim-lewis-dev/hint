"""Synchronous shell replies for local and paired HINT computers."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import threading
import time

from hint_config import HintError, NAME, check_deadline
import hint_network
import hint_runtime

# A restarted worker must reject even a previously valid unexpired request.
_SESSION = secrets.token_hex(16)
_IMPORT = threading.Lock()
_LEGACY_IMPORTS = {}
_REQUEST = "hint/run/1"
_GRANT = "hint/grant/1"
_REPLY = "hint/result/1"


def _check(condition, message="Invalid HINT command request."):
    if not condition:
        raise HintError(message)


def _archive(home):
    """Keep a constant zipimport origin across the managed link-to-file switch."""
    current = home / ".local/share/sync-subset/runtime/current.pyz"
    original = home / ".local/bin" / current.parents[1].name  # permanent project ID
    active = current.with_name("active.json")
    try:
        # Older installations have only the original, regular file. A broken
        # runtime or a retired launcher must never trigger a fallback.
        installed = os.path.lexists(current)
        archive = current if installed else original
        target = archive
        if installed and current.is_symlink():
            _check(os.readlink(current) == str(original), "Unexpected updater runtime link.")
            target = original
        if target == original:
            _check(not os.path.lexists(active), "Restore the active updater runtime.")
        info = target.lstat()
        _check(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
               and not info.st_mode & 0o022 and archive.resolve(strict=True) == target,
               "Check updater location, ownership and permissions.")
        return archive
    except (OSError, RuntimeError):
        raise HintError("Remote --run requires an installed, paired sync-subset.") from None


def _paired(client=False):
    """Use the installed updater's trust store. Never copy or send private keys."""
    with _IMPORT:
        archive = _archive(Path.home())
        legacy = archive.parent == Path.home() / ".local/bin"
        if not legacy:
            # A running worker can predate creation of the stable link. Reload
            # only imports we made ourselves from the former regular file.
            for name, module in _LEGACY_IMPORTS.items():
                if sys.modules.get(name) is module:
                    del sys.modules[name]
            _LEGACY_IMPORTS.clear()
        sys.path.insert(0, str(archive))
        try:
            import identity
            _check(Path(identity.__file__).parent == archive, "Unexpected sync-subset identity module.")
            if legacy:
                _LEGACY_IMPORTS["identity"] = identity
            # Only the initiating CLI needs the updater's network client.
            if client:
                import exchange
                _check(Path(exchange.__file__).parent == archive, "Unexpected sync-subset client module.")
                if legacy:
                    _LEGACY_IMPORTS["exchange"] = exchange
            node = identity.Installation(Path.home()).load()
            return identity, node
        except Exception:
            raise HintError("Cannot load this computer's sync-subset pairing.") from None
        finally:
            sys.path.remove(str(archive))


async def _coordinator(node):
    from exchange import connection, Unavailable
    for attempt in range(2):
        try:
            async with connection(node) as (_, client):
                info = await client.ask("upgrade-info")
            break
        except (Unavailable, OSError, asyncio.TimeoutError):
            if attempt:
                raise HintError("No verified coordinator reply after two reads. No command sent.") from None
            await asyncio.sleep(0.4)
        except Exception:
            raise HintError("Cannot verify the sync-subset coordinator. No command sent.") from None
    _check(node.name in info["publishers"], "Remote --run requires updater publisher permission.")
    return info["coordinator"]


def _signed(keys, node, body):
    return {"body": body, "signature": keys.sign(node.key, body)}


def _verified(keys, key, envelope, kind):
    try:
        body = envelope["body"]
        _check(body["kind"] == kind)
        keys.verify(key, body, envelope["signature"])
        return body
    except Exception:
        raise HintError("Cannot verify the signed HINT message.") from None


def _fresh(request):
    _check(request["kind"] == _REQUEST and type(request["at"]) is int
           and abs(time.time() - request["at"]) <= 30, "Expired or invalid command.")
    _check(type(request["timeout"]) is int and 1 <= request["timeout"] <= 290)
    for field, size in (("nonce", 32), ("session", 32), ("digest", 64)):
        _check(isinstance(request.get(field), str)
               and re.fullmatch("[0-9a-f]{%d}" % size, request[field]))


def _authorize(keys, node, envelope):
    # Only the coordinator can attest to both keys and current publishing rights.
    # This check needs only a digest of the command.
    _check(node.coordinator, "Expected the paired coordinator.")
    registry = keys.read(node.registry)
    name = envelope["body"]["sender"]
    _check(name in registry.get("updater_publishers", [node.name]), "Publisher permission required.")
    request = _verified(keys, registry["keys"][name], envelope, _REQUEST)
    _fresh(request)
    _check(request["hub"] == node.pub, "Pairing mismatch.")
    target = registry["keys"].get(request["target"])
    _check(target, "Target is not paired with this coordinator.")
    return _signed(keys, node, {"kind": _GRANT, "request": request, "key": target})


def _run(command, timeout, nonce):
    return hint_runtime.request({"op": "run", "command": command, "timeout": timeout,
                                 "nonce": nonce}, timeout=timeout + 4)


def receive(args):
    """Only this restricted wire format may reach the terminal command runner."""
    try:
        check_deadline()
        method, data = args
        payload = json.loads(data)
        if method == "hello":
            return {"session": _SESSION}
        keys, node = _paired()
        if method == "authorize":
            return _authorize(keys, node, payload)
        _check(method == "execute")
        grant = _verified(keys, node.hub, payload["grant"], _GRANT)
        request = grant["request"]
        _fresh(request)
        _check(grant["key"] == node.pub and request["target"] == node.name
               and request["hub"] == node.hub and request["session"] == _SESSION,
               "The receiving computer or its session changed.")
        command = payload["command"]
        _check(hashlib.sha256(command.encode()).hexdigest() == request["digest"])
        result = _run(command, request["timeout"], request["nonce"])
        return _signed(keys, node, {"kind": _REPLY, "nonce": request["nonce"], "result": result})
    except HintError:
        raise
    except Exception:
        raise HintError("Invalid or unavailable paired HINT request.") from None


def _send(settings, host, method, payload, timeout=None):
    _check(isinstance(host, str) and NAME.fullmatch(host), "Invalid HINT host.")
    if timeout is not None:
        settings = dict(settings, request_timeout_seconds=timeout + 7)
    try:
        value = hint_network._run_client(
            "remote", config=settings, recipient=hint_network._recipient(host),
            argv=["_run", method, json.dumps(payload, separators=(",", ":"))])
    except HintError:
        if method == "execute":
            raise
        raise HintError(f"No preparation reply from {host}. Check HINT and NATS. No command sent.") from None
    if not isinstance(value, dict) or "error" in value:
        if method != "execute":
            raise HintError(f"Cannot prepare --run on {host}. Check HINT 0.2.0 and pairing. No command sent.")
        error = value.get("error") if isinstance(value, dict) else None
        raise HintError(str(error or "Invalid HINT reply."))
    return value


def execute(host, command, timeout):
    nonce = secrets.token_hex(16)
    if not host:
        return _run(command, timeout, nonce)
    settings = hint_network._configured()
    keys, node = _paired(client=True)
    coordinator = asyncio.run(_coordinator(node))
    hello = _send(settings, host, "hello", {})
    request = dict(kind=_REQUEST, sender=node.name, hub=node.hub, target=host.lower(),
                   at=int(time.time()), session=hello.get("session"), nonce=nonce,
                   timeout=timeout, digest=hashlib.sha256(command.encode()).hexdigest())
    _fresh(request)
    proof = _send(settings, coordinator, "authorize", _signed(keys, node, request))
    grant = _verified(keys, node.hub, proof, _GRANT)
    _check(grant["request"] == request, "Coordinator reply does not match this request.")
    _fresh(request)
    try:
        reply = _send(settings, host, "execute", {"grant": proof, "command": command}, timeout)
        body = _verified(keys, grant["key"], reply, _REPLY)
        _check(body["nonce"] == nonce, "Mismatched command result.")
        return body["result"]
    except Exception as exc:
        reason = str(exc) if isinstance(exc, HintError) else "Invalid reply."
        raise HintError(f"{reason} No verified result. Check status before repeating the command.") from None


def _write(stream, raw):
    if stream.isatty():
        # A terminal must never act on control sequences from command output.
        text = raw.decode("utf-8", "replace")
        stream.write("".join(c if c.isprintable() or c in "\n\t" else repr(c)[1:-1] for c in text))
    elif hasattr(stream, "buffer"):
        stream.buffer.write(raw)
    else:
        stream.write(raw.decode("utf-8", "replace"))
    stream.flush()


def display(result):
    """Keep successful replies usable in shells, scripts and pipelines."""
    try:
        _check(result["op"] == "run" and type(result["code"]) is int and 0 <= result["code"] <= 255)
        _check(result["reason"] in ("", "timeout", "output limit"))
        stdout, stderr = (base64.b64decode(result[name], validate=True) for name in ("stdout", "stderr"))
    except Exception:
        raise HintError("Invalid command result. Check status before repeating the command.") from None
    _write(sys.stdout, stdout)
    _write(sys.stderr, stderr)
    if result["reason"]:
        print("HINT stopped the command at its " + result["reason"] + ". Output may be incomplete.",
              file=sys.stderr)
    return result["code"]
