#!/usr/bin/env python3
"""Fail when a module that importing uvicorn and the web app loads has no up-to-date compiled file (#1593).

CI runs this inside the built image, as a non-root user. The app cannot write to the
image's code directories, so a module without a compiled file is compiled again at
every start.
"""

from __future__ import annotations

import sys
from importlib.util import MAGIC_NUMBER
from pathlib import Path

sys.dont_write_bytecode = True

import uvicorn.main  # noqa: E402, F401

import findajob.web.app  # noqa: E402, F401


def is_current(source: Path, compiled: Path) -> bool:
    """True when ``compiled`` is the file Python would load for ``source``."""
    try:
        header = compiled.read_bytes()[:16]
        stat = source.stat()
    except OSError:
        return False
    if header[:4] != MAGIC_NUMBER or header[4:8] != bytes(4):
        return False
    recorded = int.from_bytes(header[8:12], "little"), int.from_bytes(header[12:16], "little")
    return recorded == (int(stat.st_mtime) & 0xFFFFFFFF, stat.st_size & 0xFFFFFFFF)


checked, missing = 0, []
for name, module in sorted(sys.modules.items()):
    spec = getattr(module, "__spec__", None)
    if spec is None or not spec.cached or not spec.origin or not spec.origin.endswith(".py"):
        continue
    checked += 1
    if not is_current(Path(spec.origin), Path(spec.cached)):
        missing.append(name)

if missing or not checked:
    print(f"FAIL: {len(missing)} of {checked} loaded modules have no current compiled file: {', '.join(missing[:20])}")
    sys.exit(1)
print(f"OK: all {checked} loaded modules have a current compiled file")
