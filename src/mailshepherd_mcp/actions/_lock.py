"""The one lock around every change to Mail.

Mail's AppleScript surface can deadlock when two ``move`` / ``delete``
scripts run at once. ``MUTATION_LOCK`` lets one caller through at a time,
in this process (a thread lock) and across processes (``flock`` on
:data:`LOCK_PATH`): Claude Desktop and Claude Code each start their own
server for the same Mail.

It belongs to the **actions layer** and is taken at the real choke-point,
:func:`actions.applescript.run_osascript`, so a new entry point can't bypass
it. The write tools also hold it around their whole read-journal,
AppleScript, write-journal sequence, which is why it must be reentrant.
"""

from __future__ import annotations

import fcntl
import threading
import time
from pathlib import Path
from typing import IO

LOCK_PATH = Path.home() / ".config" / "mailshepherd-mcp" / "mail.lock"
"""Fixed on purpose. There is one Mail per user, so servers with different
snapshot databases must still share the lock."""

WAIT_SECONDS = 10.0
"""How long to wait for another call. Together with the 45 s wall budget
this stays under the usual 60 s client timeout."""


class MailBusyError(RuntimeError):
    """Another call is changing Mail right now. Nothing was changed."""

    def __init__(self) -> None:
        super().__init__(
            "Another mailshepherd-mcp call is changing Mail right now. Nothing was "
            "changed by this call. Wait a minute and call again."
        )


class _MailLock:
    """Reentrant context manager: a thread lock plus an ``flock``."""

    def __init__(self) -> None:
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._file: IO[str] | None = None

    def __enter__(self) -> None:
        deadline = time.monotonic() + WAIT_SECONDS
        if not self._thread_lock.acquire(timeout=WAIT_SECONDS):
            raise MailBusyError
        if self._depth == 0:
            try:
                self._file = _open_locked(deadline)
            except BaseException:
                self._thread_lock.release()
                raise
        self._depth += 1

    def __exit__(self, *_exc: object) -> None:
        self._depth -= 1
        if self._depth == 0 and self._file is not None:
            # Closing drops the flock. The kernel does the same if the
            # process dies, so a crash can't leave Mail locked.
            self._file.close()
            self._file = None
        self._thread_lock.release()


def _open_locked(deadline: float) -> IO[str]:
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    file = LOCK_PATH.open("a")
    try:
        while True:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return file
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise MailBusyError from None
                time.sleep(0.1)
    except BaseException:
        file.close()
        raise


MUTATION_LOCK = _MailLock()
"""Use as ``with MUTATION_LOCK:`` around any change to Mail."""
