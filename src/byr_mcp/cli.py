import argparse
import asyncio
import getpass
import json
import sys
import time
from pathlib import Path
from typing import Any

from byr_mcp.archive import import_history
from byr_mcp.auth import SavedSession, SessionStore
from byr_mcp.client import ByrAuthenticationRequired, ByrClient, ByrClientError
from byr_mcp.index import ForumIndex
from byr_mcp.locking import SyncAlreadyRunning, full_sync_lock
from byr_mcp.paths import database_path
from byr_mcp.sync import ForumSyncer


def _print(value: Any) -> None:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="byr-mcp",
        description="北邮人论坛本地全文索引与只读 MCP Server",
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=database_path(),
        help="SQLite 索引路径（默认位于用户数据目录）",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="启动 STDIO MCP Server")
    sub.add_parser("status", help="显示本地索引覆盖情况")

    search = sub.add_parser("search", help="检索本地论坛索引")
    search.add_argument("query")
    search.add_argument("--board")
    search.add_argument("--start-date")
    search.add_argument("--end-date")
    search.add_argument("--limit", type=int, default=20)
    search.add_argument("--offset", type=int, default=0)

    auth = sub.add_parser("auth", help="管理仅存于系统钥匙串的论坛会话")
    auth_sub = auth.add_subparsers(dest="auth_command", required=True)
    login = auth_sub.add_parser("login", help="交互登录并保存会话 Cookie（不保存密码）")
    login.add_argument("--username")
    auth_sub.add_parser("status", help="验证保存的会话")
    auth_sub.add_parser("logout", help="删除保存的会话")

    sync = sub.add_parser("sync", help="建立或更新本地索引")
    sync_sub = sync.add_subparsers(dest="sync_command", required=True)
    history = sync_sub.add_parser("history", help="导入 2018-2024 历史十大目录")
    history.add_argument("--source", type=Path, help="已有 byr-topten 仓库；省略则从 GitHub 下载")

    public = sync_sub.add_parser("public", help="同步当前十大及所有版面公开 RSS")
    public.add_argument("--board", action="append", dest="boards")
    public.add_argument("--delay", type=float, default=0.8)

    query = sync_sub.add_parser("query", help="按本地命中下载主题正文并建立全文索引")
    query.add_argument("query")
    query.add_argument("--limit", type=int, default=20)
    query.add_argument("--max-pages-per-thread", type=int)
    query.add_argument("--delay", type=float, default=0.8)

    recent = sync_sub.add_parser("recent", help="发现新帖和更新主题并增量索引最新正文")
    recent.add_argument("--board", action="append", dest="boards")
    recent.add_argument("--max-threads", type=int, default=500)
    recent.add_argument("--delay", type=float, default=0.5)

    watch = sync_sub.add_parser("watch", help="持续增量索引新内容并分批补齐历史正文")
    watch.add_argument("--board", action="append", dest="boards")
    watch.add_argument("--max-recent-threads", type=int, default=500)
    watch.add_argument("--max-threads-per-cycle", type=int, default=1_000)
    watch.add_argument("--max-pages-per-thread", type=int)
    watch.add_argument("--interval", type=float, default=900.0)
    watch.add_argument("--delay", type=float, default=0.5)

    full = sync_sub.add_parser("full", help="用已保存会话枚举并同步账号可见的全部论坛")
    full.add_argument("--board", action="append", dest="boards")
    full.add_argument("--catalog-only", action="store_true")
    full.add_argument("--content-only", action="store_true")
    full.add_argument("--max-pages-per-board", type=int)
    full.add_argument("--max-threads", type=int)
    full.add_argument("--max-pages-per-thread", type=int)
    full.add_argument("--delay", type=float, default=1.0)
    return parser


async def _auth_command(args: argparse.Namespace) -> int:
    store = SessionStore()
    if args.auth_command == "logout":
        deleted = store.delete()
        _print({"deleted": deleted})
        return 0
    if args.auth_command == "login":
        username = args.username or input("北邮人论坛用户名: ").strip()
        password = getpass.getpass("北邮人论坛密码（不会保存）: ")
        async with ByrClient(min_interval_seconds=0.5) as client:
            cookie = await client.login(username, password)
            # Validate the exact cookie header that will later be retrieved by the crawler.
        async with ByrClient(cookie_header=cookie) as verifier:
            if not await verifier.validate_session():
                raise ByrAuthenticationRequired("登录响应未形成可用的论坛会话")
            cookie = verifier.session_cookie()
        store.save(SavedSession(username=username, cookie=cookie))
        _print({"authenticated": True, "username": username, "password_saved": False})
        return 0
    session = store.load()
    if session is None:
        _print({"authenticated": False, "reason": "没有保存的会话"})
        return 1
    async with ByrClient(cookie_header=session.cookie) as client:
        valid = await client.validate_session()
        refreshed_cookie = client.session_cookie()
    if valid and refreshed_cookie:
        store.save(SavedSession(username=session.username, cookie=refreshed_cookie))
    _print({"authenticated": valid, "username": session.username})
    return 0 if valid else 1


async def _sync_command_unlocked(args: argparse.Namespace) -> int:
    with ForumIndex(args.database) as index:
        if args.sync_command == "history":
            report = await import_history(index, source=args.source)
            _print(report)
            return int(bool(report.failure_count))

        cookie: str | None = None
        session: SavedSession | None = None
        if args.sync_command in {"full", "recent", "watch"}:
            session = SessionStore().load()
            if session is None:
                raise ByrAuthenticationRequired(
                    "全站同步需要登录；先运行 byr-mcp auth login（密码不会保存）"
                )
            cookie = session.cookie

        async with ByrClient(
            cookie_header=cookie,
            min_interval_seconds=args.delay,
            timeout_seconds=30.0,
        ) as client:
            syncer = ForumSyncer(index, client, progress=_progress)
            if args.sync_command == "public":
                top_report = await syncer.sync_topten()
                current_report = await syncer.sync_current(board_names=args.boards)
                _print(
                    {
                        "topten": top_report.model_dump(mode="json"),
                        "boards": current_report.model_dump(mode="json"),
                        "status": index.status().model_dump(mode="json"),
                    }
                )
                return int(bool(top_report.failure_count or current_report.failure_count))
            if args.sync_command == "query":
                report = await syncer.hydrate_query(
                    args.query,
                    limit=args.limit,
                    max_pages_per_thread=args.max_pages_per_thread,
                )
                _print(report)
                return int(bool(report.failure_count))
            if args.sync_command == "recent":
                report = await syncer.sync_recent(
                    board_names=args.boards,
                    max_threads=args.max_threads,
                )
                refreshed_cookie = client.session_cookie()
                if session is not None and refreshed_cookie:
                    SessionStore().save(
                        SavedSession(username=session.username, cookie=refreshed_cookie)
                    )
                _print(report)
                return int(bool(report.failure_count))
            if args.sync_command == "watch":
                while True:
                    cycle_started = time.monotonic()
                    recent_report = await syncer.sync_recent(
                        board_names=args.boards,
                        max_threads=args.max_recent_threads,
                    )
                    history_report = await syncer.sync_full_content(
                        max_threads=args.max_threads_per_cycle,
                        max_pages_per_thread=args.max_pages_per_thread,
                    )
                    refreshed_cookie = client.session_cookie()
                    if session is not None and refreshed_cookie:
                        SessionStore().save(
                            SavedSession(username=session.username, cookie=refreshed_cookie)
                        )
                    _print(
                        {
                            "recent": recent_report.model_dump(mode="json"),
                            "history": history_report.model_dump(mode="json"),
                            "status": index.status(authenticated_session_available=True).model_dump(
                                mode="json"
                            ),
                        }
                    )
                    elapsed = time.monotonic() - cycle_started
                    wait_seconds = max(0.0, args.interval - elapsed)
                    if wait_seconds:
                        _progress(f"增量周期完成；{wait_seconds:.0f} 秒后检查新内容")
                        await asyncio.sleep(wait_seconds)
            if args.sync_command == "full":
                reports: dict[str, Any] = {}
                if not args.content_only:
                    catalog = await syncer.sync_full_catalog(
                        board_names=args.boards,
                        max_pages_per_board=args.max_pages_per_board,
                    )
                    reports["catalog"] = catalog.model_dump(mode="json")
                if not args.catalog_only:
                    content = await syncer.sync_full_content(
                        max_threads=args.max_threads,
                        max_pages_per_thread=args.max_pages_per_thread,
                    )
                    reports["content"] = content.model_dump(mode="json")
                reports["status"] = index.status(authenticated_session_available=True).model_dump(
                    mode="json"
                )
                refreshed_cookie = client.session_cookie()
                if session is not None and refreshed_cookie:
                    SessionStore().save(
                        SavedSession(username=session.username, cookie=refreshed_cookie)
                    )
                _print(reports)
                failures = sum(
                    int(report.get("failure_count", 0))
                    for report in reports.values()
                    if isinstance(report, dict)
                )
                return int(bool(failures))
    return 2


async def _sync_command(args: argparse.Namespace) -> int:
    if args.sync_command in {"full", "recent", "watch"}:
        with full_sync_lock(args.database):
            return await _sync_command_unlocked(args)
    return await _sync_command_unlocked(args)


async def _run(args: argparse.Namespace) -> int:
    if args.command == "auth":
        return await _auth_command(args)
    if args.command == "sync":
        return await _sync_command(args)
    if args.command == "status":
        with ForumIndex(args.database) as index:
            _print(index.status(authenticated_session_available=SessionStore().available()))
        return 0
    if args.command == "search":
        with ForumIndex(args.database) as index:
            _print(
                index.search(
                    args.query,
                    board=args.board,
                    start_date=args.start_date,
                    end_date=args.end_date,
                    limit=args.limit,
                    offset=args.offset,
                    authenticated_session_available=SessionStore().available(),
                )
            )
        return 0
    return 2


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    if args.command in {None, "serve"}:
        # MCP uses stdout as a protocol channel; never print CLI progress here.
        from byr_mcp.server import main as serve

        serve()
        return
    try:
        raise SystemExit(asyncio.run(_run(args)))
    except (ByrClientError, OSError, SyncAlreadyRunning, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
