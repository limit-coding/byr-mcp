import json
from pathlib import Path

import httpx
import pytest

from byr_mcp.client import ByrClient
from byr_mcp.index import ForumIndex
from byr_mcp.sync import ForumSyncer


@pytest.mark.anyio
async def test_full_catalog_skips_boards_marked_complete(tmp_path) -> None:
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        assert request.url.path == "/n/b/board/Test.json"
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "name": "Test",
                    "pagination": {"current": 1, "total": 1},
                    "posts": [],
                },
            },
        )

    with ForumIndex(tmp_path / "forum.sqlite3") as index:
        async with ByrClient(transport=httpx.MockTransport(handler)) as client:
            syncer = ForumSyncer(index, client)
            first = await syncer.sync_full_catalog(board_names=["Test"])
            second = await syncer.sync_full_catalog(board_names=["Test"])

        assert first.pages_fetched == 1
        assert second.pages_fetched == 0
        assert index.get_metadata("catalog-complete:Test") == "1"
        assert requests == 1


@pytest.mark.anyio
async def test_limited_catalog_keeps_checkpoint_resumable(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "name": "Test",
                    "pagination": {"current": page, "total": 3},
                    "posts": [],
                },
            },
        )

    with ForumIndex(tmp_path / "forum.sqlite3") as index:
        async with ByrClient(transport=httpx.MockTransport(handler)) as client:
            report = await ForumSyncer(index, client).sync_full_catalog(
                board_names=["Test"], max_pages_per_board=1
            )

        assert report.pages_fetched == 1
        assert index.get_metadata("catalog:Test") == "2"
        assert index.get_metadata("catalog-complete:Test") is None


@pytest.mark.anyio
async def test_recent_sync_refreshes_changed_thread_first_and_last_pages(tmp_path: Path) -> None:
    fixtures = Path(__file__).parent / "fixtures"
    thread_payload = json.loads((fixtures / "thread.json").read_text())

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rss/topten":
            return httpx.Response(200, content=(fixtures / "topten.xml").read_bytes())
        if request.url.path == "/n/b/board/Test.json":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "name": "Test",
                        "pagination": {"current": 1, "total": 1},
                        "posts": [
                            {
                                "gid": 12345,
                                "title": "测试主题",
                                "replyCount": 1,
                                "lastTime": "2026-08-31 12:05",
                            }
                        ],
                    },
                },
            )
        if request.url.path == "/n/b/article/Test/12345.json":
            payload = json.loads(json.dumps(thread_payload))
            page = int(request.url.params["page"])
            payload["data"]["pagination"]["current"] = page
            if page == 2:
                payload["data"]["articles"][0]["id"] = 12346
                payload["data"]["articles"][0]["pos"] = 1
                payload["data"]["articles"][0]["content"] = "最新回复"
            return httpx.Response(200, json=payload)
        raise AssertionError(f"unexpected request: {request.url}")

    with ForumIndex(tmp_path / "forum.sqlite3") as index:
        async with ByrClient(transport=httpx.MockTransport(handler)) as client:
            report = await ForumSyncer(index, client).sync_recent(
                board_names=["Test"], max_threads=10
            )

        assert report.boards_seen == 1
        assert report.pages_fetched == 4
        assert index.search("最新回复").returned == 1
        assert index.get_metadata("recent_sync_at") is not None
