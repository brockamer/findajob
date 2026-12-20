"""The two buttons that answer a suggested rule, shared by the rules page and Next steps (#1406).

A leaf module: it imports nothing, so ``routes.filter_proposals`` and ``next_steps`` (which the routes
package imports through ``spending``) can both read one copy without an import cycle.
"""

from __future__ import annotations

HIDE_THEM = "Hide them"
SKIP = "No, keep showing them"
