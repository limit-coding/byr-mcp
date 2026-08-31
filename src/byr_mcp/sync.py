from collections.abc import Callable
from datetime import UTC, datetime

from byr_mcp.client import ByrClient, ByrClientError
from byr_mcp.index import ForumIndex
from byr_mcp.models import BoardSummary, SyncReport

ProgressCallback = Callable[[str], None]


class ForumSyncer:
    """Resumable local indexing workflows; all upstream operations are read-only."""

    def __init__(
        self,
        index: ForumIndex,
        client: ByrClient,
        *,
        progress: ProgressCallback | None = None,
    ) -> None:
        self.index = index
        self.client = client
        self.progress = progress or (lambda _: None)

    async def discover_boards(self) -> list[BoardSummary]:
        boards = await self.client.get_public_boards()
        self.index.upsert_boards((board.name, board.description, board.section) for board in boards)
        return boards

    async def sync_topten(self) -> SyncReport:
        report = SyncReport(operation="sync_topten")
        feed = await self.client.get_top10(limit=10, preview_chars=8_000)
        seen_date = datetime.now(UTC).date().isoformat()
        for item in feed.items:
            self.index.upsert_preview(item, source="topten-rss", seen_date=seen_date)
            report.threads_seen += 1
            report.posts_seen += int(bool(item.preview))
        report.pages_fetched = 1
        return report

    async def sync_current(self, *, board_names: list[str] | None = None) -> SyncReport:
        report = SyncReport(operation="sync_current")
        if board_names:
            boards = [BoardSummary(name=name) for name in board_names]
        else:
            discovered = await self.discover_boards()
            by_name = {board.name.casefold(): board for board in discovered}
            for name in self.index.known_board_names():
                by_name.setdefault(name.casefold(), BoardSummary(name=name))
            boards = sorted(by_name.values(), key=lambda board: board.name.casefold())
        report.boards_seen = len(boards)
        today = datetime.now(UTC).date().isoformat()
        for number, board in enumerate(boards, start=1):
            self.progress(f"[{number}/{len(boards)}] RSS {board.name}")
            try:
                items = await self.client.get_board_rss(board.name)
            except ByrClientError as exc:
                report.add_failure(f"{board.name}: {exc}")
                continue
            for item in items:
                self.index.upsert_preview(item, source="board-rss", seen_date=today)
                report.threads_seen += 1
                report.posts_seen += int(bool(item.preview))
            report.pages_fetched += 1
        self.index.set_metadata("current_sync_at", datetime.now(UTC).isoformat())
        self.index.commit()
        return report

    async def hydrate_thread(
        self,
        board: str,
        thread_id: int,
        *,
        max_pages: int | None = None,
    ) -> SyncReport:
        report = SyncReport(operation="hydrate_thread", threads_seen=1)
        first = await self.client.get_thread(board, thread_id, page=1, max_chars_per_post=1_000_000)
        total = first.total_pages if max_pages is None else min(first.total_pages, max_pages)
        report.posts_seen += self.index.upsert_thread_page(first)
        report.pages_fetched += 1
        for page_number in range(2, total + 1):
            page = await self.client.get_thread(
                board,
                thread_id,
                page=page_number,
                max_chars_per_post=1_000_000,
            )
            report.posts_seen += self.index.upsert_thread_page(page)
            report.pages_fetched += 1
        self.index.clear_thread_failure(board, thread_id)
        return report

    async def refresh_thread(self, board: str, thread_id: int) -> SyncReport:
        """Refresh the first and newest page of an active thread."""
        report = SyncReport(operation="refresh_thread", threads_seen=1)
        first = await self.client.get_thread(board, thread_id, page=1, max_chars_per_post=1_000_000)
        report.posts_seen += self.index.upsert_thread_page(first)
        report.pages_fetched += 1
        if first.total_pages > 1:
            last = await self.client.get_thread(
                board,
                thread_id,
                page=first.total_pages,
                max_chars_per_post=1_000_000,
            )
            report.posts_seen += self.index.upsert_thread_page(last)
            report.pages_fetched += 1
        self.index.clear_thread_failure(board, thread_id)
        return report

    async def sync_recent(
        self,
        *,
        board_names: list[str] | None = None,
        max_threads: int = 500,
    ) -> SyncReport:
        """Discover new/updated page-one topics and index their newest content."""
        report = SyncReport(operation="sync_recent")
        top_report = await self.sync_topten()
        report.pages_fetched += top_report.pages_fetched
        report.threads_seen += top_report.threads_seen
        report.posts_seen += top_report.posts_seen
        report.failure_count += top_report.failure_count
        report.failures.extend(top_report.failures)

        if board_names:
            boards = [BoardSummary(name=name) for name in board_names]
        else:
            boards = await self.client.get_authenticated_boards()
            self.index.upsert_boards(
                (board.name, board.description, board.section) for board in boards
            )
        report.boards_seen = len(boards)
        targets: dict[tuple[str, int], None] = {}
        for number, board in enumerate(boards, start=1):
            if number == 1 or number % 25 == 0:
                self.progress(f"[{number}/{len(boards)}] 增量目录 {board.name}")
            try:
                page = await self.client.get_board(board.name, page=1)
            except ByrClientError as exc:
                report.add_failure(f"{board.name} 增量目录: {exc}")
                continue
            report.pages_fetched += 1
            report.threads_seen += len(page.threads)
            for thread in page.threads:
                if self.index.thread_needs_refresh(
                    thread.board,
                    thread.thread_id,
                    reply_count=thread.reply_count,
                    last_posted_at=thread.last_posted_at,
                ):
                    targets[(thread.board, thread.thread_id)] = None
                self.index.upsert_thread(
                    board=thread.board,
                    thread_id=thread.thread_id,
                    title=thread.title,
                    url=thread.url,
                    source="authenticated-recent",
                    author=thread.author,
                    created_at=thread.created_at,
                    last_posted_at=thread.last_posted_at,
                    reply_count=thread.reply_count,
                )
            self.index.commit()

        selected = list(targets)[:max_threads]
        for number, (board, thread_id) in enumerate(selected, start=1):
            if number == 1 or number % 25 == 0:
                self.progress(f"[{number}/{len(selected)}] 增量正文 {board}/{thread_id}")
            try:
                child = await self.refresh_thread(board, thread_id)
            except ByrClientError as exc:
                self.index.record_thread_failure(board, thread_id, str(exc))
                report.add_failure(f"{board}/{thread_id}: {exc}")
                continue
            report.posts_seen += child.posts_seen
            report.pages_fetched += child.pages_fetched
        self.index.set_metadata("recent_sync_at", datetime.now(UTC).isoformat())
        self.index.commit()
        return report

    async def hydrate_query(
        self,
        query: str,
        *,
        limit: int = 20,
        max_pages_per_thread: int | None = None,
    ) -> SyncReport:
        report = SyncReport(operation="hydrate_query")
        targets = self.index.incomplete_threads_for_query(query, limit=limit)
        for number, (board, thread_id) in enumerate(targets, start=1):
            self.progress(f"[{number}/{len(targets)}] 正文 {board}/{thread_id}")
            try:
                child = await self.hydrate_thread(
                    board,
                    thread_id,
                    max_pages=max_pages_per_thread,
                )
            except ByrClientError as exc:
                self.index.record_thread_failure(board, thread_id, str(exc))
                report.add_failure(f"{board}/{thread_id}: {exc}")
                continue
            report.threads_seen += child.threads_seen
            report.posts_seen += child.posts_seen
            report.pages_fetched += child.pages_fetched
        return report

    async def sync_full_catalog(
        self,
        *,
        board_names: list[str] | None = None,
        max_pages_per_board: int | None = None,
    ) -> SyncReport:
        """Enumerate every topic visible to the saved account, with per-page checkpoints."""
        report = SyncReport(operation="sync_full_catalog")
        if board_names:
            boards = [BoardSummary(name=name) for name in board_names]
        else:
            authenticated = await self.client.get_authenticated_boards()
            by_name = {board.name.casefold(): board for board in authenticated}
            for name in self.index.known_board_names():
                by_name.setdefault(name.casefold(), BoardSummary(name=name))
            boards = sorted(by_name.values(), key=lambda board: board.name.casefold())
            self.index.upsert_boards(
                (board.name, board.description, board.section) for board in authenticated
            )
        report.boards_seen = len(boards)
        for board_number, board in enumerate(boards, start=1):
            checkpoint_key = f"catalog:{board.name}"
            complete_key = f"catalog-complete:{board.name}"
            if self.index.get_metadata(complete_key) == "1":
                continue
            start_page = int(self.index.get_metadata(checkpoint_key) or 1)
            self.progress(f"[{board_number}/{len(boards)}] 目录 {board.name} 从第 {start_page} 页")
            page_number = start_page
            total_pages = start_page
            while page_number <= total_pages:
                if (
                    max_pages_per_board is not None
                    and page_number >= start_page + max_pages_per_board
                ):
                    break
                try:
                    page = await self.client.get_board(board.name, page=page_number)
                except ByrClientError as exc:
                    report.add_failure(f"{board.name} 第 {page_number} 页: {exc}")
                    break
                total_pages = page.total_pages
                if page_number > total_pages:
                    report.pages_fetched += 1
                    page_number = total_pages + 1
                    self.index.set_metadata(checkpoint_key, str(page_number))
                    self.index.commit()
                    break
                for thread in page.threads:
                    self.index.upsert_thread(
                        board=thread.board,
                        thread_id=thread.thread_id,
                        title=thread.title,
                        url=thread.url,
                        source="authenticated-catalog",
                        author=thread.author,
                        created_at=thread.created_at,
                        last_posted_at=thread.last_posted_at,
                        reply_count=thread.reply_count,
                    )
                    report.threads_seen += 1
                report.pages_fetched += 1
                page_number += 1
                self.index.set_metadata(checkpoint_key, str(page_number))
                self.index.commit()
                if (page_number - 1) % 50 == 0 or page_number > total_pages:
                    self.progress(
                        f"[{board_number}/{len(boards)}] 目录 {board.name} "
                        f"已完成 {page_number - 1}/{total_pages} 页"
                    )
            if page_number > total_pages:
                self.index.set_metadata(complete_key, "1")
                self.index.commit()
        return report

    async def sync_full_content(
        self,
        *,
        max_threads: int | None = None,
        max_pages_per_thread: int | None = None,
    ) -> SyncReport:
        report = SyncReport(operation="sync_full_content")
        targets = self.index.incomplete_threads(limit=max_threads)
        for number, (board, thread_id) in enumerate(targets, start=1):
            if number == 1 or number % 25 == 0:
                self.progress(f"[{number}/{len(targets)}] 正文 {board}/{thread_id}")
            try:
                child = await self.hydrate_thread(
                    board,
                    thread_id,
                    max_pages=max_pages_per_thread,
                )
            except ByrClientError as exc:
                self.index.record_thread_failure(board, thread_id, str(exc))
                report.add_failure(f"{board}/{thread_id}: {exc}")
                continue
            report.threads_seen += child.threads_seen
            report.posts_seen += child.posts_seen
            report.pages_fetched += child.pages_fetched
        return report
