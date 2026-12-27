"""Apply a delivered HINT checkout to an existing user service without sudo."""
from argparse import Namespace
from pathlib import Path
import sys

import hint_ready


def main():
    source = Path(__file__).resolve().parent
    paths = hint_ready.Paths.current()
    if not paths.config.is_file() or not paths.environment.exists():
        sys.exit("Install HINT locally with ./hint --ready first.")
    options = Namespace(enable_wake=False, server=None, local=False)
    try:
        status = hint_ready.install(source, options, paths, managed=True)
    except (hint_ready.HintError, hint_ready.ReadyError, OSError, ValueError) as error:
        from hint_config import sanitize_error
        sys.exit(sanitize_error(error))
    if status.get("network_versions"):
        print(status["network_versions"])


if __name__ == "__main__":
    main()
