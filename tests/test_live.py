import os

import pytest
from mcp import Client

from byr_mcp.server import mcp

pytestmark = pytest.mark.integration


@pytest.mark.anyio
async def test_live_topten_then_thread_round_trip() -> None:
    if os.getenv("BYR_RUN_LIVE_TESTS") != "1":
        pytest.skip("set BYR_RUN_LIVE_TESTS=1 to run the low-frequency live smoke test")

    async with Client(mcp, raise_exceptions=True) as client:
        top_result = await client.call_tool(
            "get_top10",
            {"limit": 1, "preview_chars": 80},
        )
        assert top_result.is_error is False
        assert top_result.structured_content is not None
        item = top_result.structured_content["items"][0]

        thread_result = await client.call_tool(
            "get_thread",
            {
                "board": item["board"],
                "thread_id": item["thread_id"],
                "page": 1,
                "max_chars_per_post": 500,
            },
        )

    assert thread_result.is_error is False
    assert thread_result.structured_content is not None
    assert thread_result.structured_content["thread_id"] == item["thread_id"]
    assert thread_result.structured_content["posts"]
