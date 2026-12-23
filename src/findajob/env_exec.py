"""Run a command with ``data/.env`` loaded into its environment (#1393).

Usage: ``python -m findajob.env_exec -- <command> [args...]``

The entrypoint starts uvicorn and the scheduler through this module, so Docker
Compose does not need to read ``data/.env`` through ``env_file:``. The file can
then stay 0600, owned by the user the app runs as, and the keys stay out of the
container's environment config (``docker inspect``).

- A variable that is already set, even to an empty string, is left alone, so the
  compose ``environment:`` block wins, as it wins over ``env_file:``.
- Only the settings in :mod:`findajob.env_settings` are set. A line with another name,
  or with a value of the wrong shape, is skipped, and the start-up log names it (the
  name, never the value).
- A missing file is fine: the command runs with the environment it has.
- A file that exists but cannot be read stops here with exit 1 and a message that
  names the path, never its contents, as Compose refuses to start on an unreadable
  ``env_file:``. So does a file that is not UTF-8 or holds a line that cannot be a
  variable (``=value``).
- The command replaces this process (``os.execvp``), so it keeps the PID the
  entrypoint tracks for signals.

A process started with ``docker exec`` gets the container's environment config,
not what this module loaded. Run such a command through this module, or use an
entry point that calls :func:`findajob.paths.load_env`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from findajob.env_settings import accepted
from findajob.paths import BASE, parse_env_file

_USAGE = "usage: python -m findajob.env_exec -- <command> [args...]"


def main(argv: list[str], *, env_path: Path | None = None) -> int:
    args = argv[1:] if argv and argv[0] == "--" else argv
    if not args:
        print(_USAGE, file=sys.stderr)
        return 2
    path = env_path if env_path is not None else Path(BASE) / "data" / ".env"
    try:
        values = parse_env_file(path)
    except FileNotFoundError:
        values = {}
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        print(f"env_exec: cannot read {path}: {reason}", file=sys.stderr)
        return 1
    if "" in values:
        print(f"env_exec: {path} has a line that is not a valid KEY=value", file=sys.stderr)
        return 1
    settings, skipped = accepted(values)
    for note in skipped:
        print(f"env_exec: skipped in {path}: {note}", file=sys.stderr)
    try:
        for key, value in settings.items():
            os.environ.setdefault(key, value)
    except (OSError, ValueError) as exc:
        # A NUL cannot be an environment variable.
        print(f"env_exec: {path} has a line that is not a valid KEY=value: {type(exc).__name__}", file=sys.stderr)
        return 1
    os.execvp(args[0], args)
    return 0  # pragma: no cover - execvp does not return


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
