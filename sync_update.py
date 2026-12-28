"""Apply a delivered HINT checkout to an existing user service without sudo."""
from argparse import ArgumentParser, Namespace
from pathlib import Path
import subprocess
import sys

import hint_ready
from hint_config import sanitize_error

# The distribution service suppresses output. Send only a stable stage number
# in its ordinary receipt. Keep settings, package logs and commands local.
STAGES = {
    "installation": (20, "existing HINT installation and settings"),
    "checkout": (21, "clean source revision"),
    "idle": (22, "running service and active commands"),
    "venv": (23, "Python environment creation"),
    "dependencies": (24, "package installation and pip check"),
    "packages": (25, "messaging package imports"),
    "signals": (26, "saved signal validation"),
    "launcher": (27, "installed command and module imports"),
    "gtk": (28, "desktop GTK dependencies"),
    "metadata": (29, "package version metadata"),
    "wake": (30, "wake helper"),
    "gate": (31, "service update lease"),
    "revalidate": (32, "final settings and checkout check"),
    "switch": (33, "service stop and environment switch"),
    "systemd": (34, "user service reload and restart"),
    "startup": (35, "local service startup"),
    "worker": (36, "worker connection and version check"),
}


def main(argv=None):
    parser = ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--check", action="store_true",
                        help="stage and validate without reserving or restarting HINT")
    args = parser.parse_args(argv)
    stage = "installation"

    def progress(name):
        nonlocal stage
        stage = name

    try:
        source = Path(__file__).resolve().parent
        paths = hint_ready.Paths.current()
        if not paths.config.is_file() or not paths.environment.exists():
            raise hint_ready.ReadyError("Install HINT locally with ./hint --ready first.")
        options = Namespace(enable_wake=False, server=None, local=False)
        status = hint_ready.install(source, options, paths, managed=True,
                                    stage_only=args.check, progress=progress)
    except Exception as error:
        code, description = STAGES[stage]
        detail = (sanitize_error(error) if isinstance(error, (hint_ready.HintError, hint_ready.ReadyError, OSError))
                  else "timed out" if isinstance(error, subprocess.TimeoutExpired) else type(error).__name__)
        print(f"HINT update {code} ({description}) failed: {detail}", file=sys.stderr)
        return code
    if args.check:
        print("Staged", status["staged"], "without switching HINT.")
    elif status.get("network_versions"):
        print(status["network_versions"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
