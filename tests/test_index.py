from pathlib import Path

from byr_mcp.index import ForumIndex
from byr_mcp.models import ThreadPage, ThreadPost


def _page() -> ThreadPage:
    return ThreadPage(
        board="Picture",
        thread_id=3347677,
        title="求问uu们有无学六宿舍内部图",
        created_at="2023-08-17",
        page=1,
        total_pages=1,
        url="https://bbs.byr.cn/article/Picture/3347677?p=1",
        posts=[
            ThreadPost(
                post_id=3347677,
                position=0,
                author_id="tester",
                posted_at="2023-08-17 12:00",
                content="学六是西土城校区的宿舍楼，这里讨论房间布局。",
            ),
            ThreadPost(
                post_id=3347678,
                position=1,
                author_id="reply",
                posted_at="2023-08-17 12:01",
                content="补充：宿舍附近生活方便。",
            ),
        ],
    )


def test_chinese_trigram_search_and_thread_deduplication(tmp_path: Path) -> None:
    with ForumIndex(tmp_path / "index.sqlite3") as index:
        index.upsert_thread_page(_page())

        result = index.search("学六宿舍", limit=10)

    assert result.returned == 1
    assert result.hits[0].thread_id == 3347677
    assert result.hits[0].content_indexed is True
    assert result.hits[0].position == 0


def test_two_character_search_falls_back_to_like(tmp_path: Path) -> None:
    with ForumIndex(tmp_path / "index.sqlite3") as index:
        index.upsert_thread_page(_page())

        result = index.search("学六")
        status = index.status()

    assert result.returned == 1
    assert status.complete_threads == 1
    assert status.posts == 2


def test_short_word_is_kept_when_mixed_with_trigram_term(tmp_path: Path) -> None:
    with ForumIndex(tmp_path / "index.sqlite3") as index:
        index.upsert_thread_page(_page())

        assert index.search("学六 宿舍楼").returned == 1
        assert index.search("学五 宿舍楼").returned == 0


def test_date_and_board_filters(tmp_path: Path) -> None:
    with ForumIndex(tmp_path / "index.sqlite3") as index:
        index.upsert_thread_page(_page())
        assert index.search("宿舍", board="Job").returned == 0
        assert index.search("宿舍", start_date="2024-01-01").returned == 0
        assert index.search("宿舍", end_date="2023-12-31").returned == 1


def test_truncated_page_is_not_marked_content_complete(tmp_path: Path) -> None:
    page = _page()
    page.posts[0].content_truncated = True
    with ForumIndex(tmp_path / "index.sqlite3") as index:
        index.upsert_thread_page(page)

        status = index.status()

    assert status.threads_with_content == 1
    assert status.complete_threads == 0


def test_repeated_thread_failures_are_bounded_and_recoverable(tmp_path: Path) -> None:
    with ForumIndex(tmp_path / "index.sqlite3") as index:
        index.upsert_thread(
            board="Picture",
            thread_id=3347677,
            title="已删除的学六主题",
            url="https://bbs.byr.cn/article/Picture/3347677",
            source="test",
        )
        for _ in range(3):
            index.record_thread_failure("Picture", 3347677, "sys exception")

        assert index.incomplete_threads() == []
        status = index.status(authenticated_session_available=True)
        assert status.repeatedly_unavailable_threads == 1
        assert "连续读取失败" in status.coverage

        index.clear_thread_failure("Picture", 3347677)
        assert index.incomplete_threads() == [("Picture", 3347677)]


def test_thread_refresh_detection_uses_catalogue_activity(tmp_path: Path) -> None:
    with ForumIndex(tmp_path / "index.sqlite3") as index:
        assert index.thread_needs_refresh(
            "Talking", 1, reply_count=0, last_posted_at="2026-08-31 10:00"
        )
        index.upsert_thread(
            board="Talking",
            thread_id=1,
            title="新主题",
            url="https://bbs.byr.cn/article/Talking/1",
            source="test",
            reply_count=0,
            last_posted_at="2026-08-31 10:00",
        )
        assert not index.thread_needs_refresh(
            "Talking", 1, reply_count=0, last_posted_at="2026-08-31 10:00"
        )
        assert index.thread_needs_refresh(
            "Talking", 1, reply_count=1, last_posted_at="2026-08-31 10:05"
        )
