"""Podcast format prompts, read from ``config/roles/podcast_formats/<format>.md``.

One plain-Markdown file per entry in :data:`findajob.llm.tts.PODCAST_FORMATS`.
They live in a subdirectory, not beside the role prompts, because a direct
``config/roles/*.md`` file is a role: it gets a model, a row on
``/settings/models/`` and a ``/config/`` editor entry. These files are neither.

The file is read on every call, so an edit applies to the next podcast. The text
the loader returns is the file's content minus exactly one trailing newline.
"""

from __future__ import annotations

from pathlib import Path

from findajob.llm.model_resolver import default_config_dir
from findajob.llm.tts import PODCAST_FORMATS

FORMATS_SUBDIR = Path("roles") / "podcast_formats"


class PodcastFormatUnavailable(ValueError):
    """A known format's file is missing, unreadable or empty."""


def load_format_instructions(fmt: str, *, config_dir: Path | None = None) -> str:
    """Return the format instructions for ``fmt``.

    Raises ``ValueError`` for a name not in ``PODCAST_FORMATS``, and
    ``PodcastFormatUnavailable`` (a ``ValueError``) for a missing, unreadable or empty file. The message names the file.
    """
    if fmt not in PODCAST_FORMATS:
        raise ValueError(f"Unknown podcast format: {fmt}")
    cfg = config_dir if config_dir is not None else default_config_dir()
    path = cfg / FORMATS_SUBDIR / f"{fmt}.md"
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise PodcastFormatUnavailable(f"Podcast format file for {fmt!r} is unreadable at {path}: {e}") from e
    text = text.removesuffix("\n")
    if not text.strip():
        raise PodcastFormatUnavailable(f"Podcast format file for {fmt!r} is empty: {path}")
    return text
