import json
from pathlib import Path

from byr_mcp.archive import import_archive_members
from byr_mcp.index import ForumIndex


def test_history_import_deduplicates_repeated_topten_entries(tmp_path: Path) -> None:
    item = {
        "title": "求问uu们有无学六宿舍内部图",
        "url": "https://bbs.byr.cn/article/Picture/3347677",
        "count": 14,
    }
    members = [
        ("2023-08-17.json", json.dumps([item]).encode()),
        ("2023-08-18.json", json.dumps([item]).encode()),
        ("2021-05-23.json", b"null"),
    ]
    with ForumIndex(tmp_path / "index.sqlite3") as index:
        report = import_archive_members(index, members)
        status = index.status()
        result = index.search("学六宿舍")

    assert report.failures == []
    assert report.threads_seen == 2
    assert status.threads == 1
    assert status.oldest_seen_date == "2023-08-17"
    assert status.newest_seen_date == "2023-08-18"
    assert result.hits[0].content_indexed is False
