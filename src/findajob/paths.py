"""
Central path and base-directory resolver for all pipeline scripts.

Two roots are exported because Fly's single-volume layout puts code and state
in different places:

- ``IMAGE_ROOT`` — directory containing scripts/, src/, docs/. Derived from
  ``__file__``, never from env. Equals ``/app`` in the Docker image, equals
  the repo root in editable installs on the dev VM.
- ``BASE`` — state root: data/, logs/, companies/, candidate_context/,
  config/, .backups/. Defaults to ``IMAGE_ROOT`` so single-substrate deploys
  (Docker, dev VM) keep working unchanged. On Fly, ``JSP_BASE=/app/state``
  overrides ``BASE`` to point at the single mounted volume; scripts/ and
  docs/ stay image-bound at ``/app/`` (= ``IMAGE_ROOT``).

Use ``IMAGE_ROOT`` for code-path resolution (subprocess script paths,
docs-route base, anything bundled in the image). Use ``BASE`` for
state-path resolution (DB, logs, generated artifacts, operator config).
Conflating the two is the root cause of #770 + #771.

The PANDOC binary path is read from ``config/paths.env``. Override the
default via ``config/paths.env`` if your binary lives elsewhere.

Usage::

    from findajob.paths import BASE, IMAGE_ROOT, PANDOC

Use ``sys.executable`` (not a PYTHON constant) for subprocess calls to
other pipeline scripts.

Containerized deploys:
    Docker compose sets ``JSP_BASE=/app`` (matches Dockerfile default), so
    ``BASE == IMAGE_ROOT == /app``. A single-volume deploy (Fly, k8s) sets
    ``JSP_BASE=/app/state`` so ``BASE = /app/state`` while
    ``IMAGE_ROOT = /app``. Docker is the documented path; see
    ``docs/operations/install-docker.md``.
"""

import os
import pathlib
import re
import urllib.parse

from findajob.env_settings import accepted

# Image root: directory containing scripts/, src/, docs/. Computed from
# this file's location BEFORE any env override — load-bearing. Walks
# src/findajob/paths.py → findajob/ → src/ → repo (or /app) root.
IMAGE_ROOT: str = str(pathlib.Path(__file__).parent.parent.parent.resolve())

# State root: defaults to IMAGE_ROOT, override via JSP_BASE for split-substrate
# deploys (Fly's single volume).
BASE: str = IMAGE_ROOT
if "JSP_BASE" in os.environ:
    BASE = str(pathlib.Path(os.environ["JSP_BASE"]).resolve())

# Where the image keeps the tracked config it ships (roles/, model_pricing.yaml, ...).
# ops/entrypoint.sh copies it over $BASE/config/ on every container start
# (``cp -R /opt/findajob/bundled-config/. "$JSP_BASE/config/"``), and an in-app
# restore does the same after swapping the state in (findajob.web.restore). The
# entrypoint and this default must name the same path. The directory does not
# exist outside the image (dev box, tests), where a restore skips the copy.
# JSP_BUNDLED_CONFIG overrides it so a test can point it at a tmpdir.
BUNDLED_CONFIG_DIR: str = os.environ.get("JSP_BUNDLED_CONFIG") or "/opt/findajob/bundled-config"

# Load binary paths from config/paths.env
_cfg: dict = {}
_penv = pathlib.Path(BASE) / "config" / "paths.env"
if _penv.exists():
    for _line in _penv.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _, _v = _line.partition("=")
            _cfg[_k.strip()] = os.path.expanduser(_v.strip().strip('"').strip("'"))

# Binary paths — defaults are Linux-appropriate.
# Override via config/paths.env if your install is non-standard.
PANDOC: str = _cfg.get("PANDOC", "/usr/bin/pandoc")


def load_env(path: str | None = None) -> dict[str, str]:
    """Load findajob's settings from a .env file into os.environ. Returns what was set.

    Only the settings in :mod:`findajob.env_settings` are loaded; any other line is
    skipped. ``findajob.env_exec`` names the skipped ones in the start-up log.
    ``TZ`` is loaded only when it is not set: a time zone picked in Settings is in the
    environment already, and a ``TZ`` line in the file must not undo it (#1134).

    Lives here because path/config resolution is the same domain — both
    derive from BASE and read from disk to populate runtime state.
    Default path is ``data/.env`` under BASE; override via the ``path``
    arg or set ``JSP_BASE`` to redirect. Missing file is a silent no-op
    so tests and partial-init environments don't crash.
    """
    if path is None:
        path = f"{BASE}/data/.env"
    try:
        env = parse_env_file(path)
    except FileNotFoundError:
        return {}
    env, _skipped = accepted(env)
    if "TZ" in os.environ:
        env.pop("TZ", None)
    os.environ.update(env)
    return env


def parse_env_file(path: str | os.PathLike[str]) -> dict[str, str]:
    """The ``KEY=value`` pairs of an env file, parsed the way :func:`load_env` reads them.

    Every pair, including names findajob does not use; :func:`load_env` filters them.

    Blank lines and ``#`` comments are skipped; every leading and trailing ``'`` or
    ``"`` is stripped from a value. Unlike Docker Compose's ``env_file`` parser, there
    is no ``export`` prefix, inline-comment, escape or ``$VAR`` handling. Raises
    ``OSError`` (``FileNotFoundError`` included) when the file cannot be read.
    """
    env: dict[str, str] = {}
    with open(os.path.expanduser(os.fspath(path))) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, val = line.partition("=")
                env[key.strip()] = val.strip().strip("'\"")
    return env


# Addresses the shipped templates carry; a stack still holding one has not set its own.
WEB_URL_PLACEHOLDERS = frozenset({"https://findajob-handle.example.com"})

_UNSAFE_URL_CHARS = re.compile(r"[\s\x00-\x1f\x7f\\]")


def configured_web_url(env_path: str | os.PathLike[str] | None = None) -> str | None:
    """The address this instance is reached at (``FINDAJOB_WEB_URL``), or ``None``.

    Reads ``data/.env`` first and the process environment second, without touching
    ``os.environ``. The result has no trailing ``/`` and keeps any path prefix. It is
    ``None`` when the value is unset, a shipped placeholder, or not a plain http(s)
    address with a host, no user info, no query and no fragment: callers then derive
    the address some other way.
    """
    try:
        env = parse_env_file(env_path or f"{BASE}/data/.env")
    except OSError:
        env = {}
    raw = (env.get("FINDAJOB_WEB_URL") or os.environ.get("FINDAJOB_WEB_URL") or "").strip()
    value = raw.rstrip("/")
    if not value or value in WEB_URL_PLACEHOLDERS or _UNSAFE_URL_CHARS.search(value):
        return None
    try:
        parts = urllib.parse.urlsplit(value)
        parts.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if "@" in parts.netloc or parts.query or parts.fragment or "?" in value or "#" in value:
        return None
    return value


# The ``_{YYYY-MM-DD}_{HHMMSS}`` suffix prep gives every job folder
# (``findajob.prep.orchestrator``); stage and hidden directories never carry it.
_JOB_FOLDER_SUFFIX = re.compile(r"_\d{4}-\d{2}-\d{2}_\d{6}$")


def resolve_prep_folder(
    stored: str | None,
    companies_root: str | os.PathLike[str] | None = None,
) -> str | None:
    """Return where a stored ``jobs.prep_folder_path`` lives now.

    The column holds an absolute path. A backup restored into a different
    layout (for example from ``JSP_BASE=/app/state`` into ``/app``) keeps the
    old prefix while the folders sit under the current ``companies/``, so
    opening the stored value fails. This maps such a path onto
    ``companies_root`` (default ``BASE/companies``) by the part after its last
    ``companies`` component, and returns it only when that directory exists.

    A stored path that exists, one with no ``companies`` component, and one
    whose remapped folder is missing all come back unchanged, so a folder that
    is really gone still reads as missing. Pure: no database access, no writes.
    Callers pass ``BASE/companies`` or the app's ``companies_root``; the two
    agree unless ``COMPANIES_ROOT`` is overridden away from ``BASE/companies``.
    """
    if not stored or os.path.isdir(stored):
        return stored
    parts = stored.split("/")
    idx = max((i for i, p in enumerate(parts) if p == "companies"), default=-1)
    if idx < 0:
        return stored
    rest = [p for p in parts[idx + 1 :] if p and p != "."]
    if not rest or ".." in rest:
        return stored
    # Callers move and delete the folder this returns, so a remap must name one
    # job's folder: never the root itself, never a stage or hidden directory
    # (``_applied``, ``_rejected``, ... at any depth), and never a path that
    # passes through a symlink below the root. A job folder always ends in its
    # prep timestamp, so a company name that starts with a symbol ("_Home_...")
    # still resolves while ``_applied`` or ``.stale`` does not.
    last = rest[-1]
    if last.startswith(("_", ".")) and not _JOB_FOLDER_SUFFIX.search(last):
        return stored
    root = os.fspath(companies_root) if companies_root is not None else os.path.join(BASE, "companies")
    candidate = os.path.join(root, *rest)
    try:
        real_root = os.path.realpath(root)
        real_candidate = os.path.realpath(candidate)
    except ValueError:  # e.g. a NUL byte in a hand-edited row
        return stored
    if real_candidate != os.path.join(real_root, *rest):
        return stored
    return candidate if os.path.isdir(candidate) else stored
