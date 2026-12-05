"""findajob.fetchers.adapters — pluggable JobSourceAdapter framework (#408)."""

from .base import JobSourceAdapter, LiveTestResult, QueryResult
from .registry import (
    REGISTERED_ADAPTERS,
    iter_configured_adapters,
    log_unknown_sources,
    replace_retired_sources,
    skipped_sources,
)

__all__ = (
    "JobSourceAdapter",
    "LiveTestResult",
    "QueryResult",
    "REGISTERED_ADAPTERS",
    "iter_configured_adapters",
    "log_unknown_sources",
    "replace_retired_sources",
    "skipped_sources",
)
