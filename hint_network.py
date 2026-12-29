"""Bound HINT's live NATS operations without changing its transport protocol."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import queue
import re
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

from hint_config import DEFAULTS, HintError, NAME, command_deadline, sanitize_error


SERVER_START_TIMEOUT = 10.0
SERVER_WATCHDOG_SECONDS = 3.0
SERVER_RETRY_SECONDS = 1.0
SERVER_PING_SECONDS = 5
SERVER_COMMAND_BACKLOG = 16
CLIENT_REPLY_SECONDS = 0.05
_OUTPUT_LOCK = threading.Lock()


def _hint():
    import hint
    return hint


def _error(message: str):
    return HintError(message)


def _safe(error: object) -> str:
    return sanitize_error(error)


def _configured() -> dict:
    config = _hint().config()
    if config.get("nats_server") is None:
        raise _error("Remote commands are disabled. Configure a NATS server first.")
    return config


def hostname() -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", socket.gethostname()) or "computer"


def server_name() -> str:
    return f"hint_server_{hostname()}"


def _recipient(host: str) -> str:
    if not _hint().NAME.fullmatch(host or ""):
        raise _error("invalid remote name")
    return f"hint_server_{host}"


def _timeout_message(arguments: dict) -> str:
    host = arguments.get("recipient", "remote computer")
    host = host[len("hint_server_"):] if host.startswith("hint_server_") else host
    argv = arguments.get("argv", [])
    operation = argv[0].partition("=")[0] if argv else ""
    if operation in {"--get", "--list", "--status"}:
        return f"No reply from '{host}'. Check HINT on that computer."
    return (f"No reply from '{host}'. The request may have taken effect or could still run. "
            "It was not retried. Check status before repeating it.")


def _client_name() -> str:
    return f"hint_client_{uuid.uuid4().hex}"


def _decode_worker(output: str, arguments: dict):
    try:
        envelope = json.loads(output)
    except (ValueError, TypeError, RecursionError):
        envelope = None
    if (not isinstance(envelope, dict) or not isinstance(envelope.get("ok"), bool)
            or (envelope["ok"] and "value" not in envelope)
            or (not envelope["ok"] and not isinstance(envelope.get("error"), str))):
        warning = " " + _timeout_message(arguments) if "recipient" in arguments else ""
        raise _error("Invalid response from the HINT network worker." + warning)
    if not envelope["ok"]:
        raise _error(_safe(envelope["error"]))
    return envelope["value"]


def _run_client(kind: str, *, timeout: float | None = None, config: dict | None = None,
                deadline: float | None = None, **arguments):
    if config is None:
        config = _configured()
    if kind == "remote":
        allowance = float(config.get("request_timeout_seconds", 10))
    else:
        allowance = max(1.0, float(config.get("discovery_timeout_seconds", DEFAULTS["discovery_timeout_seconds"])) + 0.7)
    if timeout is not None:
        if not timeout > 0:
            raise _error("HINT network operation timed out. Nothing was sent.")
        allowance = min(allowance, timeout)
    if kind == "discover" and timeout is not None:
        config = {**config, "discovery_timeout_seconds": min(
            float(config.get("discovery_timeout_seconds", DEFAULTS["discovery_timeout_seconds"])),
            max(0.05, allowance - 0.5)
        )}
    if deadline is None:
        deadline = time.monotonic() + allowance
    else:
        allowance = min(allowance, deadline - time.monotonic())
        if allowance <= 0:
            raise _error("The remote check timed out. No changes were sent.")
    body = {"kind": kind, "config": config, "deadline": deadline, **arguments}
    try:
        result = subprocess.run(
            # Use this installation even when invoked from an old source checkout.
            [sys.executable, os.path.abspath(__file__), "--client-worker"],
            input=json.dumps(body), capture_output=True, text=True, timeout=allowance,
        )
    except subprocess.TimeoutExpired as error:
        # A complete reply remains useful if transport cleanup stalls
        # after the worker printed it. subprocess.run has already killed/reaped it.
        output = error.stdout or ""
        if isinstance(output, bytes):
            output = output.decode(errors="replace")
        if output.strip():
            return _decode_worker(output, arguments)
        if kind == "remote":
            raise _error(_timeout_message(arguments)) from None
        raise _error("HINT discovery timed out; check the configured NATS server") from None
    if not result.stdout.strip():
        if kind == "remote":
            raise _error(_timeout_message(arguments))
        raise _error("HINT network operation failed; check the configured NATS server")
    return _decode_worker(result.stdout, arguments)


def remote(recipient: str, argv: list[str], *, timeout: float | None = None) -> dict:
    """Execute one request, with no retry, and return its existing JSON reply."""
    target = _recipient(recipient)
    operation = argv[0].partition("=")[0] if argv else ""
    settings = {}
    if operation == "--set":
        # An older peer accepts --set --action but replaces omitted settings.
        # Verify partial-update support before sending any mutation.
        # Use the same broker even if the settings file changes mid-command.
        config = _configured()
        allowance = float(config.get("request_timeout_seconds", 10))
        if timeout is not None:
            allowance = min(allowance, timeout)
        deadline = time.monotonic() + allowance
        settings = {"config": config, "deadline": deadline}
        status = _run_client("remote", recipient=target, argv=["--status"], timeout=allowance, **settings)
        if isinstance(status, dict) and isinstance(status.get("error"), str):
            reason = _safe(status["error"])
            if "unrecognized argument" not in reason.lower():
                return {"error": f"Could not check '{recipient}'. {reason} No changes were sent."}
        if (not isinstance(status, dict) or status.get("op") != "status"
                or not isinstance(status.get("capabilities"), list)
                or "partial-set" not in status["capabilities"]):
            host = recipient
            return {"error": f"'{host}' does not support partial updates. Run hint --ready on that computer."}
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            raise _error("The remote check timed out. No changes were sent.")
    value = _run_client("remote", recipient=target, argv=argv, timeout=timeout, **settings)
    if not isinstance(value, dict):
        raise _error("invalid response from the remote HINT server")
    if isinstance(value.get("error"), str):
        message = _safe(value["error"])
        unsupported = ("unrecognized arguments" in message.lower()
                       or "unrecognized argument" in message.lower()
                       or (operation == "--set" and "--set requires --action" in message)
                       or (operation == "--fire" and "--fire" in message and "expected one argument" in message))
        if unsupported:
            operation = (operation[2:] if operation.startswith("--") else operation) or "this operation"
            host = recipient
            message = f"'{host}' does not support {operation}. Run hint --ready on that computer."
        value = {**value, "error": message}
    return value


def discovery(settings, *, inventory=False):
    """Retry only read-only discovery, on the same endpoint. Keep completion fast."""
    options = {"inventory": True} if inventory else {}
    try:
        answer = _run_client("discover", config=settings, timeout=3 if inventory else None, **options)
        if (answer.get("hosts") if inventory and isinstance(answer, dict) else answer):
            return answer
    except HintError:
        pass
    extended = dict(settings, discovery_timeout_seconds=5.0)
    return _run_client("discover", config=extended, timeout=6, **options)


def discover(*, timeout: float | None = None) -> list[str]:
    """Collect responding HINT names within a bounded worker process."""
    if timeout is not None:
        return _peer_names(_run_client("discover", timeout=timeout))
    return _peer_names(discovery(_configured()))


def _peer_names(value):
    if not isinstance(value, list) or any(
        not isinstance(name, str) or not name.startswith("hint_server_")
        or not _hint().NAME.fullmatch(name[len("hint_server_"):]) for name in value
    ):
        raise _error("invalid HINT discovery response")
    return sorted({name[len("hint_server_"):] for name in value})


def _listing(value: object) -> dict:
    """Isolate one bad peer without interpreting its schedule in our timezone."""
    if isinstance(value, dict) and isinstance(value.get("error"), str):
        return {"error": _safe(value["error"])}
    if not isinstance(value, dict) or any(
        not isinstance(name, str) or not _hint().NAME.fullmatch(name)
        or not isinstance(entry, dict)
        or ("action" in entry) == ("popup" in entry)
        or not isinstance(entry.get("popup", entry.get("action")), str)
        or ("time" in entry and not isinstance(entry["time"], str))
        for name, entry in value.items()
    ):
        return {"error": "Invalid saved-action list from the HINT computer."}
    return {"definitions": value}


def list_all() -> dict:
    """List locally and on discovered peers; no command is broadcast or retried."""
    local = hostname()
    result = {"local_host": local, "hosts": {}}
    try:
        result["hosts"][local] = _listing(_hint().list_signals())
    except Exception as error:
        result["hosts"][local] = {"error": _safe(error)}
    try:
        configuration = _configured()
        peers = sorted(set(discover()) - {local})
    except Exception as error:
        result["discovery_error"] = _safe(error)
        return result
    if not peers:
        return result
    deadline = time.monotonic() + float(configuration.get("request_timeout_seconds", 10))

    def read_peer(host):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return host, {"error": "The shared listing deadline expired before this computer could be queried."}
        try:
            return host, _listing(remote(host, ["--list"], timeout=remaining))
        except Exception as error:
            return host, {"error": _safe(error)}

    with ThreadPoolExecutor(max_workers=min(8, len(peers))) as executor:
        result["hosts"].update(executor.map(read_peer, peers))
    return result


def _emit(value: dict) -> None:
    with _OUTPUT_LOCK:
        sys.stdout.write(json.dumps(value) + "\n")
        sys.stdout.flush()


def _client_worker(body: dict) -> int:
    import shlex

    try:
        from agent_messenger import AgentMessenger, MessageTooLarge, RequestTimeout
        from nats_transport import NatsTransport
    except ImportError:
        _emit({"ok": False, "error": "HINT networking is missing or outdated. Run hint --ready. Nothing was sent."})
        return 1

    messenger = None
    status = 1
    sent = False
    connected = False
    try:
        config = body["config"]
        remaining = body["deadline"] - time.monotonic()
        if remaining <= 0:
            raise _error("HINT network operation timed out")
        transport = NatsTransport(
            config["nats_server"], connect_timeout=min(3.0, remaining),
            operation_timeout=min(3.0, remaining), close_timeout=min(1.0, remaining),
        )
        messenger = AgentMessenger(_client_name(), transport)
        connected = True
        if body["kind"] == "discover":
            # Discovery waits out its whole window. Leave time to deliver the
            # collected names before the parent process enforces its deadline.
            remaining = body["deadline"] - time.monotonic()
            window = min(float(config.get("discovery_timeout_seconds", DEFAULTS["discovery_timeout_seconds"])),
                         remaining - CLIENT_REPLY_SECONDS)
            if window <= 0:
                raise _error("HINT discovery timed out before it could collect replies")
            value = sorted(name for name in messenger.discover(timeout=window)
                           if name.startswith("hint_server_") and NAME.fullmatch(name))
            if body.get("inventory"):
                from hint_versions import broker_info
                value = {"hosts": value, "broker": broker_info(transport)}
        else:
            command = shlex.join(["hint", *body["argv"]])
            now = time.time()
            remaining = body["deadline"] - time.monotonic() - CLIENT_REPLY_SECONDS
            if remaining <= 0:
                raise _error("HINT network operation timed out. Nothing was sent.")
            sent = True
            reply = messenger.request(body["recipient"], command, timeout=remaining,
                                      expires_at=now + remaining)
            value = json.loads(reply)
            if not isinstance(value, dict):
                raise _error("invalid response from the remote HINT server")
        _emit({"ok": True, "value": value})
        status = 0
    except Exception as error:
        if not connected:
            message = f"Could not connect to the NATS server: {_safe(error)}. Nothing was sent."
        elif isinstance(error, MessageTooLarge):
            message = f"HINT request too large. {_safe(error)}. Nothing was sent."
        elif sent and isinstance(error, (RequestTimeout, TimeoutError)):
            message = _timeout_message(body)
        elif sent:
            # A failed publish or undecodable response is not proof of non-execution.
            message = f"{_timeout_message(body)} {_safe(error)}"
        else:
            message = _safe(error)
        _emit({"ok": False, "error": message})
    finally:
        if messenger is not None:
            try:
                messenger.close()
            except Exception:
                pass
    return status


def _native_connection_closed(transport) -> bool:
    return transport.is_closed


def _stack_versions() -> str:
    """Log installed versions and actual VCS revisions without repository URLs."""
    from importlib import metadata
    from pathlib import Path

    labels = []
    for name in ("human-interrupt", "agent-messenger", "nats-transport-wrapper", "nats-py"):
        version = "unknown"
        try:
            package = metadata.distribution(name)
            if re.fullmatch(r"[A-Za-z0-9._+!-]{1,80}", package.version or ""):
                version = package.version
            marker = Path(sys.prefix) / ".hint-revision"
            if name == "human-interrupt" and marker.is_file():
                commit = marker.read_text().strip()
            else:
                source = json.loads(package.read_text("direct_url.json") or "{}")
                commit = source.get("vcs_info", {}).get("commit_id")
            if isinstance(commit, str) and re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", commit):
                version += "@" + commit[:12]
        except Exception:
            # Missing or malformed package metadata must not prevent startup.
            pass
        labels.append(f"{name}={version}")
    return " ".join(labels)


def _server_worker(config: dict) -> int:
    import hint_playback
    try:
        from agent_messenger import AgentMessenger, MessageTooLarge
        from nats_transport import NatsTransport
    except ImportError:
        _emit({"event": "error", "error": "HINT networking is missing or outdated. Run hint --ready."})
        return 1

    hint_playback.SERVICE_MODE = True
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    messenger = None
    try:
        allowance = float(config.get("request_timeout_seconds", 10))
        transport = NatsTransport(config["nats_server"],
                                  connect_timeout=min(3.0, allowance),
                                  operation_timeout=min(3.0, allowance),
                                  close_timeout=min(1.0, allowance),
                                  ping_interval=SERVER_PING_SECONDS, max_outstanding_pings=2)
        # Register before subscribing. The first request can arrive before
        # the Messenger constructor returns, so start command dispatch later.
        commands = queue.Queue(maxsize=SERVER_COMMAND_BACKLOG)

        def respond(event, reply):
            try:
                try:
                    messenger.respond(event["request_id"], reply)
                except MessageTooLarge:
                    # No bytes were published. Return a short error without running the command again.
                    messenger.respond(event["request_id"], json.dumps({
                        "error": "HINT response too large for this broker. Check the result on the receiving computer."
                    }))
            except Exception as error:
                print(f"HINT response: {_safe(error)}", file=sys.stderr, flush=True)

        def receive(event):
            if event.get("type") != "in_request" or stop.is_set():
                return
            try:
                commands.put_nowait(event)
            except queue.Full:
                if messenger is not None:
                    respond(event, json.dumps({"error": "HINT is busy. This command was not run."}))
                else:
                    print("HINT busy during startup. Command discarded.", file=sys.stderr, flush=True)

        # A command can wait for a child. Reserve service capacity for alarms,
        # status and stop, and keep the regular dispatcher responsive.
        slots = threading.BoundedSemaphore(4)

        def handle(event):
            try:
                with command_deadline(event["deadline"]):
                    reply = _hint().command_text(event["payload"])
            except Exception as error:
                reply = json.dumps({"error": _safe(error)})
            respond(event, reply)

        def wait_for_run(event):
            try:
                handle(event)
            finally:
                slots.release()

        def dispatch():
            # Preserve command order while Messenger answers discovery. Never
            # start a command that expired while waiting behind another one.
            while not stop.is_set():
                try:
                    event = commands.get(timeout=0.2)
                except queue.Empty:
                    continue
                if stop.is_set() or time.monotonic() >= event["deadline"]:
                    continue
                if str(event.get("payload", "")).startswith("hint _run "):
                    if slots.acquire(blocking=False):
                        threading.Thread(target=wait_for_run, args=(event,), daemon=True).start()
                    else:
                        respond(event, json.dumps({"error": "HINT is busy. Request declined."}))
                else:
                    handle(event)

        messenger = AgentMessenger(server_name(), transport, on_event=receive)
        dispatcher = threading.Thread(target=dispatch, name="hint-commands", daemon=True)
        dispatcher.start()
        _emit({"event": "ready", "name": server_name(), "versions": _stack_versions()})
        while not stop.wait(0.4):
            if not dispatcher.is_alive():
                raise _error("HINT command worker stopped; reconnecting")
            if _native_connection_closed(transport):
                raise _error("NATS connection closed; reconnecting")
            _emit({"event": "heartbeat", "connected": transport.is_connected})
        return 0
    except Exception as error:
        _emit({"event": "error", "error": _safe(error)})
        return 1
    finally:
        stop.set()
        if messenger is not None:
            try:
                messenger.close()
            except Exception:
                pass


def _stop_process(process) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1)
    if process.stdout is not None:
        process.stdout.close()


def _supervise(process, stop: threading.Event, state_callback=None, versions_callback=None) -> str:
    ready = False
    connected = False
    deadline = time.monotonic() + SERVER_START_TIMEOUT
    buffer = b""
    while not stop.is_set():
        if time.monotonic() >= deadline:
            return "NATS worker timed out; reconnecting"
        readable, _, _ = select.select([process.stdout], [], [], 0.1)
        if not readable:
            # An exited worker can still have a final diagnostic in its pipe.
            if process.poll() is not None and not select.select([process.stdout], [], [], 0)[0]:
                return "NATS worker stopped; reconnecting"
            continue
        chunk = os.read(process.stdout.fileno(), 65536)
        if not chunk:
            return "NATS worker stopped; reconnecting"
        buffer += chunk
        if len(buffer) > 1024 * 1024:
            return "invalid NATS worker output; reconnecting"
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            text = line.decode(errors="replace")
            try:
                event = json.loads(text)
            except ValueError:
                print(f"HINT NATS: {_safe(text)}", file=sys.stderr, flush=True)
                continue
            if not isinstance(event, dict):
                continue
            if event.get("event") == "ready":
                ready = True
                connected = True
                deadline = time.monotonic() + SERVER_WATCHDOG_SECONDS
                versions = event.get("versions") or ""
                if versions_callback is not None:
                    versions_callback(versions)
                print(f"HINT listening on {hostname()} {versions}".rstrip(), flush=True)
                if state_callback is not None:
                    state_callback("connected")
            elif event.get("event") == "heartbeat" and ready:
                deadline = time.monotonic() + SERVER_WATCHDOG_SECONDS
                current = event.get("connected") is True
                if current != connected:
                    connected = current
                    if state_callback is not None:
                        state_callback("connected" if connected else "unavailable")
                    print("HINT NATS: connection restored." if connected else
                          "HINT NATS: connection lost; reconnecting.", flush=True)
            elif event.get("event") == "error":
                return _safe(event.get("error", "NATS worker failed"))
    return ""


def serve(stop: threading.Event, state_callback=None, versions_callback=None) -> None:
    """Supervise the installed server; child requests call hint.command_text."""
    while not stop.is_set():
        process = None
        local_only = False
        try:
            config = _hint().config()
            local_only = config.get("nats_server") is None
            if local_only:
                if state_callback is not None:
                    state_callback("local-only")
                return
            if state_callback is not None:
                state_callback("connecting")
            process = subprocess.Popen(
                [sys.executable, "-u", "-m", "hint_network", "--server-worker"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            )
            process.stdin.write((json.dumps(config) + "\n").encode())
            process.stdin.close()
            reason = _supervise(process, stop, state_callback, versions_callback)
            if reason and not stop.is_set():
                print(f"HINT NATS: {_safe(reason)}", file=sys.stderr, flush=True)
        except Exception as error:
            if not stop.is_set():
                print(f"HINT NATS: {_safe(error)}", file=sys.stderr, flush=True)
        finally:
            if versions_callback is not None:
                versions_callback("")
            if state_callback is not None and not local_only:
                state_callback("unavailable")
            if process is not None:
                _stop_process(process)
        stop.wait(SERVER_RETRY_SECONDS)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--client-worker"]:
        return _client_worker(json.load(sys.stdin))
    if argv == ["--server-worker"]:
        return _server_worker(json.load(sys.stdin))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
