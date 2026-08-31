import asyncio
import json
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote

import httpx

from byr_mcp.models import BoardPage, BoardSummary, ThreadPage, ThreadPost, TopTenFeed
from byr_mcp.parsers import (
    ByrParseError,
    authenticated_boards_from_payload,
    board_threads_from_payload,
    forum_html_to_text,
    parse_board_rss,
    parse_section_nodes,
    parse_topten_rss,
    truncate_text,
)

DEFAULT_BASE_URL = "https://bbs.byr.cn"
DEFAULT_USER_AGENT = "byr-mcp/0.2 (local read-only search client; contact via project README)"
LOGIN_THROTTLE_RESPONSES = {
    "请勿频繁登录".encode(),
    "请勿频繁登录".encode("gb18030"),
}
INVALID_JSON_ESCAPE_RE = re.compile(r'\\(?!["\\/bfnrtu])')


class ByrClientError(RuntimeError):
    """Base class for expected BYR client failures."""


class ByrNetworkError(ByrClientError):
    """Network or timeout failure."""


class ByrAuthenticationRequired(ByrClientError):
    """The requested forum endpoint requires a logged-in session."""


class ByrNotFound(ByrClientError):
    """The requested board or thread does not exist."""


class ByrProtocolError(ByrClientError):
    """The upstream response is malformed or reports an error."""


class ByrLoginError(ByrClientError):
    """Login was rejected or did not yield a usable session."""


def _integer(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _response_json(response: httpx.Response) -> Any:
    """Parse JSON, repairing the legacy forum's occasional bare backslash in text."""
    try:
        return response.json()
    except ValueError as original_error:
        try:
            decoded = response.content.decode("utf-8")
            repaired = INVALID_JSON_ESCAPE_RE.sub(r"\\\\", decoded)
            return json.loads(repaired)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise original_error from None


class ByrClient:
    """Async client for BYR's read-only public and session-authenticated endpoints."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
        cookie_header: str | None = None,
        min_interval_seconds: float = 0.0,
        max_retries: int = 2,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        cookies: dict[str, str] = {}
        if cookie_header:
            for part in cookie_header.split(";"):
                name, separator, value = part.strip().partition("=")
                if separator and name:
                    cookies[name] = value
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            follow_redirects=True,
            timeout=httpx.Timeout(timeout_seconds),
            transport=transport,
            headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "*/*"},
            cookies=cookies,
        )
        self._min_interval_seconds = max(min_interval_seconds, 0.0)
        self._max_retries = max(max_retries, 0)
        self._request_lock = asyncio.Lock()
        self._last_request_at = 0.0

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        response: httpx.Response | None = None
        last_error: httpx.RequestError | None = None
        for attempt in range(self._max_retries + 1):
            await self._throttle()
            try:
                response = await self._http.get(path, params=params, headers=headers)
            except httpx.RequestError as exc:
                last_error = exc
                if attempt >= self._max_retries:
                    break
                await asyncio.sleep(0.5 * (2**attempt))
                continue
            if (response.status_code == 429 or response.status_code >= 500) and attempt < (
                self._max_retries
            ):
                await asyncio.sleep(0.5 * (2**attempt))
                continue
            if response.content in LOGIN_THROTTLE_RESPONSES and attempt < self._max_retries:
                await asyncio.sleep(3.0 * (attempt + 1))
                continue
            break
        if response is None:
            if isinstance(last_error, httpx.TimeoutException):
                raise ByrNetworkError("访问北邮人论坛超时，请稍后重试") from last_error
            raise ByrNetworkError("无法连接北邮人论坛，请检查网络后重试") from last_error
        if response.content in LOGIN_THROTTLE_RESPONSES:
            raise ByrNetworkError("论坛正在限制频繁的会话刷新，请稍后重试")

        if response.status_code == 401:
            raise ByrAuthenticationRequired(
                "该北邮人论坛数据需要登录；请先在终端运行 byr-mcp auth login"
            )
        if response.status_code == 404:
            raise ByrNotFound("北邮人论坛中没有找到这个帖子或版面")
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ByrNetworkError(f"北邮人论坛返回 HTTP {response.status_code}") from exc
        return response

    async def _throttle(self) -> None:
        if not self._min_interval_seconds:
            return
        async with self._request_lock:
            elapsed = time.monotonic() - self._last_request_at
            if elapsed < self._min_interval_seconds:
                await asyncio.sleep(self._min_interval_seconds - elapsed)
            self._last_request_at = time.monotonic()

    async def login(self, username: str, password: str) -> str:
        """Create a web session and return only its Cookie header, never the password."""
        await self._throttle()
        try:
            response = await self._http.post(
                "/user/ajax_login.json",
                data={"id": username, "passwd": password, "CookieDate": "2"},
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
        except httpx.RequestError as exc:
            raise ByrNetworkError("登录北邮人论坛时网络连接失败") from exc
        try:
            payload = json.loads(response.content.decode("gb18030"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ByrLoginError("北邮人论坛登录接口返回了无法识别的数据") from exc
        if not isinstance(payload, Mapping) or int(payload.get("ajax_st") or 0) != 1:
            message = str(payload.get("ajax_msg") or "用户名、密码或验证码不正确")
            raise ByrLoginError(message)
        cookie = self.session_cookie()
        if not cookie:
            raise ByrLoginError("登录成功响应没有包含会话 Cookie")
        return cookie

    def session_cookie(self) -> str:
        values: dict[str, str] = {}
        for item in self._http.cookies.jar:
            values[item.name] = item.value
        return "; ".join(f"{name}={value}" for name, value in values.items())

    async def validate_session(self) -> bool:
        try:
            response = await self._get("/n/b/section.json")
            payload = _response_json(response)
        except (ByrAuthenticationRequired, ValueError):
            return False
        return isinstance(payload, Mapping) and payload.get("success") is True

    async def get_public_boards(self, *, max_sections: int = 500) -> list[BoardSummary]:
        """Enumerate publicly advertised boards without requesting user profiles."""
        pending = ["list-section"]
        visited: set[str] = set()
        by_name: dict[str, BoardSummary] = {}
        while pending and len(visited) < max_sections:
            section = pending.pop(0)
            if section in visited:
                continue
            visited.add(section)
            response = await self._get(
                "/section/ajax_list.json",
                params={"root": section},
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            try:
                boards, children = parse_section_nodes(response.content, section=section)
            except ByrParseError as exc:
                raise ByrProtocolError(str(exc)) from exc
            for board in boards:
                by_name[board.name.casefold()] = board
            pending.extend(child for child in children if child not in visited)
        return sorted(by_name.values(), key=lambda item: item.name.casefold())

    async def get_authenticated_boards(self) -> list[BoardSummary]:
        """Enumerate every leaf board visible in the saved account's mobile section tree."""
        response = await self._get("/n/b/section.json")
        try:
            return authenticated_boards_from_payload(_response_json(response))
        except (ValueError, ByrParseError) as exc:
            raise ByrProtocolError(str(exc)) from exc

    async def get_board_rss(self, board: str, *, preview_chars: int = 8_000) -> list[Any]:
        safe_board = quote(board, safe="")
        response = await self._get(f"/rss/board-{safe_board}")
        if not response.content:
            return []
        try:
            return parse_board_rss(response.content, board=board, preview_chars=preview_chars)
        except ByrParseError as exc:
            raise ByrProtocolError(str(exc)) from exc

    async def get_board(self, board: str, *, page: int = 1) -> BoardPage:
        """Read an authenticated board catalogue page from the mobile JSON API."""
        safe_board = quote(board, safe="")
        response = await self._get(f"/n/b/board/{safe_board}.json", params={"page": page})
        try:
            payload = _response_json(response)
            description, current, total, threads = board_threads_from_payload(payload, board=board)
        except (ValueError, ByrParseError) as exc:
            raise ByrProtocolError(str(exc)) from exc
        return BoardPage(
            board=board,
            description=description,
            page=current,
            total_pages=total,
            threads=threads,
        )

    async def get_top10(self, *, limit: int = 10, preview_chars: int = 600) -> TopTenFeed:
        response = await self._get("/rss/topten")
        try:
            last_built_at, items = parse_topten_rss(
                response.content,
                preview_chars=preview_chars,
            )
        except ByrParseError as exc:
            raise ByrProtocolError(str(exc)) from exc
        return TopTenFeed(
            source_url=f"{self.base_url}/rss/topten",
            fetched_at=datetime.now(UTC),
            last_built_at=last_built_at,
            items=items[:limit],
        )

    async def get_thread(
        self,
        board: str,
        thread_id: int,
        *,
        page: int = 1,
        max_chars_per_post: int = 8_000,
    ) -> ThreadPage:
        safe_board = quote(board, safe="")
        response = await self._get(
            f"/n/b/article/{safe_board}/{thread_id}.json",
            params={"page": page},
        )
        try:
            payload = _response_json(response)
        except ValueError as exc:
            raise ByrProtocolError("北邮人论坛主题接口没有返回有效 JSON") from exc

        if not isinstance(payload, Mapping) or payload.get("success") is not True:
            message = payload.get("message") if isinstance(payload, Mapping) else None
            raise ByrProtocolError(_optional_text(message) or "北邮人论坛主题接口返回失败")
        data = payload.get("data")
        if not isinstance(data, Mapping):
            raise ByrProtocolError("北邮人论坛主题接口缺少 data")

        board_data = data.get("board")
        pagination = data.get("pagination")
        if not isinstance(board_data, Mapping) or not isinstance(pagination, Mapping):
            raise ByrProtocolError("北邮人论坛主题接口缺少版面或分页信息")

        posts = self._parse_posts(data.get("articles"), max_chars_per_post=max_chars_per_post)
        popular_replies = self._parse_posts(
            data.get("popularReplies"),
            max_chars_per_post=max_chars_per_post,
        )
        title = _optional_text(data.get("title"))
        if title is None:
            raise ByrProtocolError("北邮人论坛主题接口缺少标题")

        current_page = _integer(pagination.get("current"), page)
        return ThreadPage(
            board=_optional_text(board_data.get("name")) or board,
            board_description=_optional_text(board_data.get("description")),
            thread_id=_integer(data.get("gid"), thread_id),
            title=title,
            created_at=_optional_text(data.get("time")),
            page=current_page,
            total_pages=max(_integer(pagination.get("total"), 1), 1),
            anonymous=bool(data.get("anony", False)),
            url=f"{self.base_url}/article/{safe_board}/{thread_id}?p={current_page}",
            posts=posts,
            popular_replies=popular_replies,
        )

    @staticmethod
    def _parse_posts(value: Any, *, max_chars_per_post: int) -> list[ThreadPost]:
        if not isinstance(value, list):
            return []

        posts: list[ThreadPost] = []
        for raw in value:
            if not isinstance(raw, Mapping):
                continue
            poster = raw.get("poster")
            if not isinstance(poster, Mapping):
                poster = {}
            content, attachments = forum_html_to_text(str(raw.get("content") or ""))
            content, content_truncated = truncate_text(content, max_chars_per_post)
            posts.append(
                ThreadPost(
                    post_id=_integer(raw.get("id")),
                    position=_integer(raw.get("pos")),
                    author_id=_optional_text(poster.get("id")),
                    author_name=_optional_text(poster.get("user_name")),
                    posted_at=_optional_text(raw.get("time")),
                    content=content,
                    content_truncated=content_truncated,
                    attachments=attachments,
                    upvotes=_integer(raw.get("voteup_count")),
                    downvotes=_integer(raw.get("votedown_count")),
                )
            )
        return posts
