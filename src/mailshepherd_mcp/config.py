"""Apple Mail data-directory discovery and version detection.

Apple Mail stores its envelope database and `.emlx` files under
``~/Library/Mail/V{N}/``. The version number bumps with major macOS
releases (currently V10 on Sequoia/Tahoe). We auto-detect the highest
present version so we don't hardcode anything.

Reading these paths requires Full Disk Access, or on macOS 27.3 and later
access to just the Mail folder. Without it the OS returns
``PermissionError`` on stat/open - we surface that as a clear, actionable
error message.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from pathlib import Path

from . import env

MAIL_ROOT = Path.home() / "Library" / "Mail"
"""Top-level Apple Mail data directory."""

_V_PATTERN = re.compile(r"^V(\d+)$")

FDA_HELP = (
    "Apple Mail's data is not readable. Open System Settings > Privacy & "
    "Security > Full Disk Access and add the app that launches this server "
    "(Claude, Terminal, your IDE). On macOS 27.3 or later, if macOS offers "
    "to choose folders, choose only the Mail folder (~/Library/Mail): the "
    "server needs nothing else. Then quit and relaunch that app."
)
"""The one explanation of missing access. Tools, ``ping`` and
:class:`FullDiskAccessError` all show it."""


class FullDiskAccessError(PermissionError):
    """Raised when ``~/Library/Mail`` is unreadable due to TCC.

    The fix is always :data:`FDA_HELP`. The permission belongs to the app
    that runs the MCP server and only takes effect after it is relaunched.
    """


@dataclass(frozen=True)
class MailVersion:
    """Resolved Apple Mail data layout for the current host."""

    version: int
    """Numeric V-version, e.g. ``10`` for ``V10``."""

    root: Path
    """Absolute path to ``~/Library/Mail/V{N}/``."""

    @property
    def maildata(self) -> Path:
        """Path to the MailData directory containing the Envelope Index."""
        return self.root / "MailData"

    @property
    def envelope_index(self) -> Path:
        """Path to the Envelope Index SQLite database."""
        return self.maildata / "Envelope Index"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"V{self.version} at {self.root}"


def find_mail_dir(root: Path | None = None) -> MailVersion:
    """Locate the highest-version ``V*`` directory under ``~/Library/Mail``.

    The production lookup (``root=None``) is memoised for the process
    lifetime - it runs on every read tool call and the answer never
    changes while the server is up. Pass an explicit ``root`` (tests do)
    to bypass the cache and probe a specific directory.

    Caveat: the cache would mask a mid-session macOS upgrade that bumps
    the ``V*`` directory (e.g. V10 → V11). That is rare and a server
    restart clears it; call :func:`clear_mail_dir_cache` if a long-lived
    process must re-detect without restarting.

    Args:
        root: Override ``~/Library/Mail`` for testing. Defaults to the
            real path. When given, the result is NOT cached.

    Returns:
        A ``MailVersion`` describing the detected layout.

    Raises:
        FullDiskAccessError: If ``~/Library/Mail`` cannot be listed due
            to TCC. The exception's message tells the user how to fix
            it.
        FileNotFoundError: If ``~/Library/Mail`` exists but no ``V*``
            subdirectory is present (i.e. Apple Mail has never been
            launched, or the version pattern changed unexpectedly).
    """
    if root is None:
        # lru_cache does not cache exceptions, so a transient FDA failure
        # is retried on the next call rather than poisoning the cache.
        return _find_mail_dir_cached()
    return _resolve_mail_dir(root)


@functools.lru_cache(maxsize=1)
def _find_mail_dir_cached() -> MailVersion:
    """Memoised production resolution. Reads ``MAIL_ROOT`` at call time
    so the env-var override applied at import is honoured."""
    return _resolve_mail_dir(MAIL_ROOT)


def clear_mail_dir_cache() -> None:
    """Drop the memoised production ``find_mail_dir`` result.

    Call after a macOS upgrade bumps the Mail ``V*`` directory in a
    long-lived process that must re-detect without a restart. Tests that
    exercise the cached (``root=None``) path also use this to stay
    isolated.
    """
    _find_mail_dir_cached.cache_clear()


def _resolve_mail_dir(base: Path) -> MailVersion:
    """Uncached core: scan ``base`` for the highest ``V*`` directory."""
    try:
        entries = list(base.iterdir())
    except PermissionError as e:
        raise FullDiskAccessError(f"Cannot read {base}. {FDA_HELP}") from e
    except FileNotFoundError as e:
        raise FileNotFoundError(
            f"{base} does not exist. Open Apple Mail at least once so it "
            f"creates its data directory."
        ) from e

    versions: list[tuple[int, Path]] = []
    for entry in entries:
        if not entry.is_dir():
            continue
        m = _V_PATTERN.match(entry.name)
        if m:
            versions.append((int(m.group(1)), entry))

    if not versions:
        raise FileNotFoundError(
            f"No V{{N}} subdirectory found under {base}. Existing "
            f"entries: {sorted(p.name for p in entries)!r}. Has Apple "
            f"Mail been launched on this machine?"
        )

    versions.sort(key=lambda v: v[0], reverse=True)
    n, path = versions[0]
    return MailVersion(version=n, root=path)


# Allow tests / power users to override the root via env var
# (``MAILSHEPHERD_MCP_ROOT``, legacy ``APPLE_MAIL_MCP_ROOT``).
_MAIL_ROOT_OVERRIDE = env.get("ROOT")
if _MAIL_ROOT_OVERRIDE:
    MAIL_ROOT = Path(_MAIL_ROOT_OVERRIDE).expanduser().resolve()
