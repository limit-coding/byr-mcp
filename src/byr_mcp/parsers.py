import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from defusedxml import ElementTree as SafeElementTree

from byr_mcp.models import BoardSummary, BoardThread, TopTenItem

BASE_URL = "https://bbs.byr.cn"
THREAD_URL_RE = re.compile(r"/article/([^/?#]+)/([0-9]+)")


class ByrParseError(ValueError):
    """Raised when an upstream BYR response does not match the expected shape."""


def _absolute_url(value: str) -> str:
    try:
        return urljoin(f"{BASE_URL}/", value)
    except ValueError:
        # Historical posts can contain malformed links such as an unmatched
        # IPv6 bracket. Preserve the text without letting one link stop a crawl.
        return value


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def forum_html_to_text(value: str) -> tuple[str, list[str]]:
    """Convert forum HTML into bounded-friendly plain text and attachment URLs."""
    soup = BeautifulSoup(value or "", "html.parser")
    attachments: list[str] = []

    for tag in soup.find_all(["script", "style"]):
        tag.decompose()

    for link in soup.find_all("a"):
        href = str(link.get("href") or "").strip()
        label = link.get_text(" ", strip=True)
        if not href:
            link.replace_with(label)
            continue

        absolute = _absolute_url(href)
        if href.startswith("/att/"):
            attachments.append(absolute)
            link.replace_with(label or f"附件: {absolute}")
        elif label and label != href:
            link.replace_with(f"{label} ({absolute})")
        else:
            link.replace_with(absolute)

    for image in soup.find_all("img"):
        source = str(image.get("src") or "").strip()
        alt = str(image.get("alt") or "").strip()
        if source.startswith("/att/"):
            absolute = _absolute_url(source)
            attachments.append(absolute)
            image.replace_with(alt or f"附件: {absolute}")
        else:
            image.replace_with(alt)

    for line_break in soup.find_all("br"):
        line_break.replace_with("\n")

    text = soup.get_text()
    text = text.replace("\xa0", " ").replace("\u3000", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)

    # RSS descriptions append origin/IP metadata that the tools do not need to expose.
    text = text.split("※ 来源:", 1)[0]
    text = re.sub(r"\n?--\s*$", "", text.strip())
    return text.strip(), _unique(attachments)


def _rss_body(description_html: str) -> tuple[str, list[str]]:
    text, attachments = forum_html_to_text(description_html)
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("发信站:"):
            text = "\n".join(lines[index + 1 :]).strip()
            break
    return text, attachments


def _parse_feed_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _truncate(value: str, limit: int) -> tuple[str, bool]:
    if limit <= 0:
        return "", bool(value)
    if len(value) <= limit:
        return value, False
    return f"{value[:limit].rstrip()}…", True


def parse_topten_rss(
    content: bytes,
    *,
    preview_chars: int,
) -> tuple[datetime | None, list[TopTenItem]]:
    """Parse the legacy GBK/GB2312 RSS feed into typed, UTF-8-safe data."""
    # Legacy posts occasionally contain a stray byte outside GB18030. Replacing
    # only that byte preserves the rest of the feed instead of dropping a board.
    decoded = content.decode("gb18030", errors="replace")

    decoded = re.sub(r"^\s*<\?xml[^>]*\?>", "", decoded, count=1)
    try:
        root = SafeElementTree.fromstring(decoded)
    except SafeElementTree.ParseError as exc:
        raise ByrParseError("北邮人论坛十大 RSS 不是有效的 XML") from exc

    channel = root.find("channel")
    if channel is None:
        raise ByrParseError("北邮人论坛十大 RSS 缺少 channel")

    last_built_at = _parse_feed_datetime(channel.findtext("lastBuildDate"))
    items: list[TopTenItem] = []
    for rank, node in enumerate(channel.findall("item"), start=1):
        title = (node.findtext("title") or "").strip()
        link = (node.findtext("link") or node.findtext("guid") or "").strip()
        match = THREAD_URL_RE.search(link)
        if not title or match is None:
            continue

        body, attachments = _rss_body(node.findtext("description") or "")
        preview, preview_truncated = _truncate(body, preview_chars)
        items.append(
            TopTenItem(
                rank=rank,
                title=title,
                board=match.group(1),
                thread_id=int(match.group(2)),
                author=(node.findtext("author") or "").strip() or None,
                published_at=_parse_feed_datetime(node.findtext("pubDate")),
                url=link,
                preview=preview,
                preview_truncated=preview_truncated,
                attachments=attachments,
            )
        )

    if not items:
        raise ByrParseError("北邮人论坛十大 RSS 中没有可识别的帖子")
    return last_built_at, items


def parse_board_rss(content: bytes, *, board: str, preview_chars: int = 8_000) -> list[TopTenItem]:
    """Parse a public board RSS feed; unlike top-ten, an empty board is valid."""
    decoded = content.decode("gb18030", errors="replace")
    decoded = re.sub(r"^\s*<\?xml[^>]*\?>", "", decoded, count=1)
    try:
        root = SafeElementTree.fromstring(decoded)
    except SafeElementTree.ParseError as exc:
        raise ByrParseError(f"{board} 版 RSS 不是有效的 XML") from exc
    channel = root.find("channel")
    if channel is None:
        raise ByrParseError(f"{board} 版 RSS 缺少 channel")
    items: list[TopTenItem] = []
    for rank, node in enumerate(channel.findall("item"), start=1):
        title = (node.findtext("title") or "").strip()
        link = (node.findtext("link") or node.findtext("guid") or "").strip()
        match = THREAD_URL_RE.search(link)
        if not title or match is None:
            continue
        body, attachments = _rss_body(node.findtext("description") or "")
        preview, preview_truncated = _truncate(body, preview_chars)
        items.append(
            TopTenItem(
                rank=rank,
                title=title,
                board=match.group(1),
                thread_id=int(match.group(2)),
                author=(node.findtext("author") or "").strip() or None,
                published_at=_parse_feed_datetime(node.findtext("pubDate")),
                url=link,
                preview=preview,
                preview_truncated=preview_truncated,
                attachments=attachments,
            )
        )
    return items


def parse_section_nodes(content: bytes, *, section: str) -> tuple[list[BoardSummary], list[str]]:
    """Parse the public section-tree AJAX response into boards and child sections."""
    import json

    try:
        payload = json.loads(content.decode("gb18030"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ByrParseError(f"版面分区 {section} 返回了无效数据") from exc
    if not isinstance(payload, list):
        raise ByrParseError(f"版面分区 {section} 返回值不是列表")
    boards: list[BoardSummary] = []
    children: list[str] = []
    for raw in payload:
        if not isinstance(raw, dict):
            continue
        soup = BeautifulSoup(str(raw.get("t") or ""), "html.parser")
        link = soup.find("a")
        if link is None:
            continue
        href = str(link.get("href") or "")
        description = str(link.get("title") or link.get_text(" ", strip=True) or "").strip()
        if href.startswith("/board/"):
            name = href.removeprefix("/board/").split("?", 1)[0].strip("/")
            if name:
                boards.append(
                    BoardSummary(name=name, description=description or None, section=section)
                )
        elif href.startswith("/section/"):
            child = str(raw.get("id") or f"sec-{href.removeprefix('/section/')}")
            if child:
                children.append(child)
    return boards, list(dict.fromkeys(children))


def board_threads_from_payload(
    payload: object, *, board: str
) -> tuple[str | None, int, int, list[BoardThread]]:
    """Tolerantly read current/legacy mobile board JSON shapes."""
    if not isinstance(payload, dict) or payload.get("success") is not True:
        message = payload.get("message") if isinstance(payload, dict) else None
        raise ByrParseError(str(message or f"{board} 版目录接口返回失败"))
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ByrParseError(f"{board} 版目录接口缺少 data")
    board_data = data.get("board") if isinstance(data.get("board"), dict) else {}
    pagination = data.get("pagination") if isinstance(data.get("pagination"), dict) else {}
    current = int(pagination.get("current") or pagination.get("page") or 1)
    total = int(pagination.get("total") or pagination.get("totalPage") or 1)
    candidates = (
        data.get("articles") or data.get("threads") or data.get("posts") or data.get("items") or []
    )
    if isinstance(candidates, dict):
        candidates = list(candidates.values())
    threads: list[BoardThread] = []
    if isinstance(candidates, list):
        for raw in candidates:
            if not isinstance(raw, dict):
                continue
            title = str(raw.get("title") or raw.get("subject") or "").strip()
            thread_id = raw.get("gid") or raw.get("id") or raw.get("thread_id")
            try:
                thread_id = int(thread_id)
            except (TypeError, ValueError):
                continue
            if not title:
                continue
            poster_value = raw.get("poster")
            poster = poster_value if isinstance(poster_value, dict) else {}
            author = (
                raw.get("author")
                or (poster_value if isinstance(poster_value, str) else None)
                or poster.get("id")
                or poster.get("user_name")
            )
            threads.append(
                BoardThread(
                    board=board,
                    thread_id=thread_id,
                    title=title,
                    author=str(author).strip() if author else None,
                    created_at=str(raw.get("time") or raw.get("created_at") or "").strip() or None,
                    last_posted_at=str(
                        raw.get("lastTime")
                        or raw.get("replyTime")
                        or raw.get("last_posted_at")
                        or ""
                    ).strip()
                    or None,
                    reply_count=_optional_int(
                        raw.get("replyCount") or raw.get("reply_count") or raw.get("count")
                    ),
                    url=f"{BASE_URL}/article/{board}/{thread_id}",
                )
            )
    description = (
        str(board_data.get("description") or data.get("description") or "").strip() or None
    )
    return description, current, max(total, 1), threads


def authenticated_boards_from_payload(payload: object) -> list[BoardSummary]:
    """Flatten the authenticated mobile section tree into unique leaf boards."""
    if not isinstance(payload, dict) or payload.get("success") is not True:
        message = payload.get("message") if isinstance(payload, dict) else None
        raise ByrParseError(str(message or "登录态版面分区接口返回失败"))
    data = payload.get("data")
    roots = data.get("boards") if isinstance(data, dict) else None
    if not isinstance(roots, list):
        raise ByrParseError("登录态版面分区接口缺少 boards")

    discovered: dict[str, BoardSummary] = {}

    def walk(nodes: object, section: str | None = None) -> None:
        if not isinstance(nodes, list):
            return
        for raw in nodes:
            if not isinstance(raw, dict):
                continue
            node_id = str(raw.get("id") if raw.get("id") is not None else "").strip()
            display_name = str(raw.get("name") or "").strip()
            is_directory = bool(raw.get("dir"))
            next_section = section
            if is_directory and bool(raw.get("first_level")):
                next_section = display_name or node_id or section
            if is_directory:
                walk(raw.get("children"), next_section)
                continue
            if not node_id:
                continue
            key = node_id.casefold()
            discovered.setdefault(
                key,
                BoardSummary(
                    name=node_id,
                    description=display_name or None,
                    section=next_section,
                ),
            )

    walk(roots)
    return sorted(discovered.values(), key=lambda item: item.name.casefold())


def _optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def truncate_text(value: str, limit: int) -> tuple[str, bool]:
    """Public wrapper used by the JSON thread parser."""
    return _truncate(value, limit)
