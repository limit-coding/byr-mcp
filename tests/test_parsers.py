import json
from pathlib import Path

from byr_mcp.parsers import forum_html_to_text, parse_section_nodes, parse_topten_rss

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_topten_rss_decodes_gbk_and_strips_origin_metadata() -> None:
    content = (FIXTURES / "topten.xml").read_text(encoding="utf-8").encode("gb18030")

    last_built_at, items = parse_topten_rss(content, preview_chars=200)

    assert last_built_at is not None
    assert last_built_at.isoformat() == "2026-08-31T04:29:01+00:00"
    assert len(items) == 1
    item = items[0]
    assert item.board == "Test"
    assert item.thread_id == 12345
    assert item.preview == "第一行\n第二行附件"
    assert "FROM" not in item.preview
    assert item.attachments == ["https://bbs.byr.cn/att/Test/12345/1"]


def test_forum_html_to_text_keeps_links_but_not_scripts() -> None:
    text, attachments = forum_html_to_text(
        '<script>secret()</script><a href="/article/Test/1">原帖</a><br>'
        '<img src="/att/Test/1/2" alt="图">'
    )

    assert "secret" not in text
    assert "原帖 (https://bbs.byr.cn/article/Test/1)" in text
    assert "图" in text
    assert attachments == ["https://bbs.byr.cn/att/Test/1/2"]


def test_forum_html_to_text_tolerates_malformed_ipv6_link() -> None:
    text, attachments = forum_html_to_text('<a href="http://[bad">保留坏链接文字</a>')

    assert "保留坏链接文字" in text
    assert attachments == []


def test_topten_preview_is_bounded() -> None:
    content = (FIXTURES / "topten.xml").read_text(encoding="utf-8").encode("gb18030")

    _, items = parse_topten_rss(content, preview_chars=3)

    assert items[0].preview == "第一行…"
    assert items[0].preview_truncated is True


def test_parse_section_nodes_extracts_boards_and_children() -> None:
    payload = json.dumps(
        [
            {"t": '<a href="/board/Picture" title="贴图秀">贴图秀</a>'},
            {"t": '<a href="/section/1">北邮校园</a>', "id": "sec-1"},
        ]
    ).encode("gb18030")

    boards, children = parse_section_nodes(payload, section="list-section")

    assert boards[0].name == "Picture"
    assert boards[0].description == "贴图秀"
    assert children == ["sec-1"]
