"""Tests for ``mailshepherd_mcp.config``."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from mailshepherd_mcp.config import (
    FullDiskAccessError,
    MailVersion,
    find_mail_dir,
)


def test_find_mail_dir_picks_highest_version(tmp_path: Path) -> None:
    """V11 wins over V10 wins over V8."""
    for v in ("V8", "V10", "V11", "NotAVersion"):
        (tmp_path / v).mkdir()
    result = find_mail_dir(root=tmp_path)
    assert isinstance(result, MailVersion)
    assert result.version == 11
    assert result.root == tmp_path / "V11"
    assert result.maildata == tmp_path / "V11" / "MailData"
    assert result.envelope_index == tmp_path / "V11" / "MailData" / "Envelope Index"


def test_find_mail_dir_missing_root(tmp_path: Path) -> None:
    """Nonexistent root raises FileNotFoundError with actionable hint."""
    missing = tmp_path / "nope"
    with pytest.raises(FileNotFoundError, match="does not exist"):
        find_mail_dir(root=missing)


def test_find_mail_dir_no_versions(tmp_path: Path) -> None:
    """Empty root → FileNotFoundError mentioning the missing V dir."""
    (tmp_path / "Misc").mkdir()
    with pytest.raises(FileNotFoundError, match="No V"):
        find_mail_dir(root=tmp_path)


@pytest.mark.skipif(not hasattr(stat, "S_IMODE"), reason="POSIX-only")
def test_find_mail_dir_permission_denied_becomes_fda_error(
    tmp_path: Path,
) -> None:
    """A PermissionError on iterdir() must surface as FullDiskAccessError."""
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o000)
    try:
        with pytest.raises(FullDiskAccessError, match="Full Disk Access"):
            find_mail_dir(root=locked)
    finally:
        locked.chmod(0o700)  # let pytest clean up


def test_find_mail_dir_caches_production_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``find_mail_dir()`` (no args) memoises the result; the cache masks
    a later V* bump until ``clear_mail_dir_cache`` is called. Explicit
    ``root=`` always bypasses the cache."""
    import mailshepherd_mcp.config as config

    (tmp_path / "V10").mkdir()
    monkeypatch.setattr(config, "MAIL_ROOT", tmp_path)
    config.clear_mail_dir_cache()  # start from a clean cache
    try:
        assert config.find_mail_dir().version == 10

        # A new version appears mid-session - the cache still returns V10.
        (tmp_path / "V11").mkdir()
        assert config.find_mail_dir().version == 10
        # ...but an explicit root bypasses the cache and sees V11.
        assert config.find_mail_dir(root=tmp_path).version == 11

        # Explicit clear re-detects V11 on the cached path too.
        config.clear_mail_dir_cache()
        assert config.find_mail_dir().version == 11
    finally:
        config.clear_mail_dir_cache()  # don't leak cache into other tests
