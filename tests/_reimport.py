"""Re-import a module for an import-safety test, then put the original back.

The ``*_import_safety`` tests force a fresh import so module-level code runs
under their spies. A bare ``sys.modules.pop`` + ``import_module`` leaves the
fresh copy in ``sys.modules`` and on the parent package. Later tests then
patch the copy while the code under test, which bound names from the
original at import, keeps running unpatched (#1311, and #1310 for ntfy).

Both changes here go through ``monkeypatch``, so the original module is back
in ``sys.modules`` and on its parent package when the test ends.
"""

from __future__ import annotations

import importlib
import sys
from types import ModuleType

import pytest


def reimport(monkeypatch: pytest.MonkeyPatch, name: str) -> ModuleType:
    """Import ``name`` fresh; ``monkeypatch`` restores the original on teardown."""
    parent, _, child = name.rpartition(".")
    if parent and parent in sys.modules and hasattr(sys.modules[parent], child):
        monkeypatch.setattr(sys.modules[parent], child, getattr(sys.modules[parent], child))
    monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module(name)
