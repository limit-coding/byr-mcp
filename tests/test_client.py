import json
from pathlib import Path

import httpx
import pytest

from byr_mcp.client import ByrAuthenticationRequired, ByrClient, ByrLoginError, ByrProtocolError

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.anyio
async def test_get_thread_returns_minimized_author_data() -> None:
    payload = json.loads((FIXTURES / "thread.json").read_text(encoding="utf-8"))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/n/b/article/Test/12345.json"
        assert request.url.params["page"] == "1"
        return httpx.Response(200, json=payload)

    async with ByrClient(transport=httpx.MockTransport(handler)) as client:
        result = await client.get_thread("Test", 12345)

    assert result.title == "测试主题"
    assert result.total_pages == 2
    assert result.posts[0].author_id == "tester"
    assert result.posts[0].author_name == "测试者"
    assert result.posts[0].attachments == ["https://bbs.byr.cn/att/Test/12345/1"]
    serialized = result.model_dump_json()
    assert "must-not-leak" not in serialized
    assert "127.0.0" not in serialized


@pytest.mark.anyio
async def test_get_thread_reports_authentication_requirement() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    async with ByrClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ByrAuthenticationRequired, match="需要登录"):
            await client.get_thread("Test", 12345)


@pytest.mark.anyio
async def test_get_thread_rejects_malformed_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "data": {}})

    async with ByrClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ByrProtocolError, match="分页信息"):
            await client.get_thread("Test", 12345)


@pytest.mark.anyio
async def test_public_board_discovery_walks_section_tree() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Requested-With"] == "XMLHttpRequest"
        root = request.url.params["root"]
        if root == "list-section":
            content = '[{"t":"<a href=\\"/section/1\\">校园</a>","id":"sec-1"}]'
        elif root == "sec-1":
            content = '[{"t":"<a href=\\"/board/Picture\\" title=\\"贴图秀\\">贴图秀</a>"}]'
        else:
            raise AssertionError(root)
        return httpx.Response(200, content=content.encode("gb18030"))

    async with ByrClient(transport=httpx.MockTransport(handler)) as client:
        boards = await client.get_public_boards()

    assert [board.name for board in boards] == ["Picture"]


@pytest.mark.anyio
async def test_authenticated_board_discovery_flattens_and_deduplicates_tree() -> None:
    payload = {
        "success": True,
        "data": {
            "boards": [
                {
                    "id": 1,
                    "name": "北邮校园",
                    "dir": True,
                    "first_level": True,
                    "children": [
                        {
                            "id": "School",
                            "name": "院系校区",
                            "dir": True,
                            "first_level": False,
                            "children": [
                                {
                                    "id": "BUPTNet",
                                    "name": "校园网",
                                    "dir": False,
                                    "children": [],
                                }
                            ],
                        },
                        {
                            "id": "BUPTNet",
                            "name": "校园网",
                            "dir": False,
                            "children": [],
                        },
                    ],
                }
            ]
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/n/b/section.json"
        return httpx.Response(200, json=payload)

    async with ByrClient(transport=httpx.MockTransport(handler)) as client:
        boards = await client.get_authenticated_boards()

    assert [board.name for board in boards] == ["BUPTNet"]
    assert boards[0].description == "校园网"
    assert boards[0].section == "北邮校园"


@pytest.mark.anyio
async def test_login_returns_only_session_cookie() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/user/ajax_login.json"
        assert request.content == b"id=tester&passwd=secret&CookieDate=2"
        return httpx.Response(
            200,
            content='{"ajax_st":1,"ajax_msg":"成功"}'.encode("gb18030"),
            headers={"Set-Cookie": "nforum_session=opaque; Path=/; HttpOnly; Secure"},
        )

    async with ByrClient(transport=httpx.MockTransport(handler)) as client:
        cookie = await client.login("tester", "secret")

    assert cookie == "nforum_session=opaque"
    assert "secret" not in cookie


@pytest.mark.anyio
async def test_login_rejection_uses_forum_message() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content='{"ajax_st":0,"ajax_msg":"密码错误"}'.encode("gb18030"),
        )

    async with ByrClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ByrLoginError, match="密码错误"):
            await client.login("tester", "wrong")


@pytest.mark.anyio
async def test_get_board_parses_authenticated_mobile_payload() -> None:
    payload = {
        "success": True,
        "data": {
            "name": "Picture",
            "description": "版面-贴图秀(Picture)",
            "pagination": {"current": 2, "total": 7},
            "posts": [
                {
                    "gid": 3347677,
                    "title": "学六宿舍内部图",
                    "poster": "tester",
                    "replyTime": "2023-08-17",
                    "replyCount": 14,
                }
            ],
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/n/b/board/Picture.json"
        assert request.url.params["page"] == "2"
        return httpx.Response(200, json=payload)

    async with ByrClient(transport=httpx.MockTransport(handler)) as client:
        page = await client.get_board("Picture", page=2)

    assert page.page == 2
    assert page.total_pages == 7
    assert page.description == "版面-贴图秀(Picture)"
    assert page.threads[0].thread_id == 3347677
    assert page.threads[0].author == "tester"
    assert page.threads[0].last_posted_at == "2023-08-17"


@pytest.mark.anyio
async def test_get_board_repairs_legacy_bare_backslash_in_title() -> None:
    content = (
        '{"success":true,"data":{"name":"Japanese",'
        '"pagination":{"current":20,"total":20},'
        '"posts":[{"gid":61590,"title":"横浜を乗\\った","poster":"CLAMP"}]}}'
    ).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=content)

    async with ByrClient(transport=httpx.MockTransport(handler)) as client:
        page = await client.get_board("Japanese", page=20)

    assert page.threads[0].title == "横浜を乗\\った"


@pytest.mark.anyio
async def test_session_cookie_jar_adopts_refreshed_values() -> None:
    request_cookies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request_cookies.append(request.headers.get("Cookie", ""))
        if len(request_cookies) == 1:
            return httpx.Response(
                200,
                json={"success": True},
                headers={"Set-Cookie": "nforum[UTMPKEY]=refreshed; Path=/; Secure"},
            )
        return httpx.Response(200, json={"success": True})

    async with ByrClient(
        cookie_header="nforum[UTMPKEY]=old; nforum[PASSWORD]=opaque",
        transport=httpx.MockTransport(handler),
    ) as client:
        await client._get("/first")
        await client._get("/second")
        refreshed = client.session_cookie()

    assert "nforum[UTMPKEY]=old" in request_cookies[0]
    assert "nforum[UTMPKEY]=refreshed" in request_cookies[1]
    assert "nforum[UTMPKEY]=refreshed" in refreshed
