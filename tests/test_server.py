from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from mcp import Client

from byr_mcp.index import ForumIndex
from byr_mcp.models import ThreadPage, TopTenFeed, TopTenItem
from byr_mcp.server import create_server


class FakeByrClient:
    async def get_top10(self, *, limit: int, preview_chars: int) -> TopTenFeed:
        assert limit == 1
        assert preview_chars == 20
        return TopTenFeed(
            source_url="https://bbs.byr.cn/rss/topten",
            fetched_at=datetime(2026, 8, 31, tzinfo=UTC),
            items=[
                TopTenItem(
                    rank=1,
                    title="测试主题",
                    board="Test",
                    thread_id=12345,
                    author="tester",
                    url="https://bbs.byr.cn/article/Test/12345",
                    preview="测试",
                )
            ],
        )

    async def get_thread(
        self,
        board: str,
        thread_id: int,
        *,
        page: int,
        max_chars_per_post: int,
    ) -> ThreadPage:
        return ThreadPage(
            board=board,
            thread_id=thread_id,
            title="测试主题",
            page=page,
            total_pages=1,
            url=f"https://bbs.byr.cn/article/{board}/{thread_id}?p={page}",
            posts=[],
        )


@asynccontextmanager
async def fake_client_factory() -> AsyncIterator[FakeByrClient]:
    yield FakeByrClient()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_server_exposes_read_only_tools_with_structured_output(tmp_path: Path) -> None:
    server = create_server(
        fake_client_factory,
        index_factory=lambda: ForumIndex(tmp_path / "index.sqlite3"),
    )
    async with Client(server, raise_exceptions=True) as client:
        tools = await client.list_tools()
        by_name = {tool.name: tool for tool in tools.tools}
        assert set(by_name) == {
            "get_top10",
            "get_thread",
            "get_board",
            "search_posts",
            "get_index_status",
        }
        assert by_name["get_top10"].annotations is not None
        assert by_name["get_top10"].annotations.read_only_hint is True

        result = await client.call_tool("get_top10", {"limit": 1, "preview_chars": 20})

    assert result.is_error is False
    assert result.structured_content is not None
    assert result.structured_content["items"][0]["thread_id"] == 12345


@pytest.mark.anyio
async def test_server_schema_rejects_invalid_board_name() -> None:
    server = create_server(fake_client_factory)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "get_thread",
            {"board": "../secret", "thread_id": 12345},
        )

    assert result.is_error is True
