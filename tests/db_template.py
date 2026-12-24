"""One migrated database for each test process (#1207).

In its own module because pytest loads ``conftest.py`` twice, as ``conftest`` and as ``tests.conftest``.
"""

from __future__ import annotations

import atexit
import functools
import shutil
import sqlite3
import tempfile
from pathlib import Path


def migrate(db_path: Path) -> None:
    from findajob.db.migrate import apply_pending

    conn = sqlite3.connect(db_path)
    try:
        apply_pending(conn)
    finally:
        conn.close()


@functools.cache
def db_template() -> Path:
    folder = Path(tempfile.mkdtemp(prefix="findajob-test-db-"))
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    path = folder / "pipeline.db"
    migrate(path)
    return path
