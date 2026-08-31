from pathlib import Path

import pytest

from byr_mcp.locking import SyncAlreadyRunning, full_sync_lock


def test_full_sync_lock_rejects_a_second_owner(tmp_path: Path) -> None:
    database = tmp_path / "forum.sqlite3"

    with (
        full_sync_lock(database),
        pytest.raises(SyncAlreadyRunning, match="已有全站同步任务正在运行"),
        full_sync_lock(database),
    ):
        raise AssertionError("unreachable")

    with full_sync_lock(database):
        assert (tmp_path / "full-sync.lock").read_text().isdigit()
