"""Environment-variable lookup with legacy-name fallback.

Every setting is read as ``MAILSHEPHERD_MCP_<NAME>`` first. The pre-rename
``APPLE_MAIL_MCP_<NAME>`` spelling is still honoured so existing client
configs keep working after the package rename.
"""

from __future__ import annotations

import os

PREFIX = "MAILSHEPHERD_MCP_"
LEGACY_PREFIX = "APPLE_MAIL_MCP_"


def get(name: str, default: str = "") -> str:
    """Return ``MAILSHEPHERD_MCP_<name>``, else ``APPLE_MAIL_MCP_<name>``, else
    ``default``. Empty values count as unset."""
    for key in (PREFIX + name, LEGACY_PREFIX + name):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return default
