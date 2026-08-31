import os
import re
import sqlite3
from collections.abc import Iterable
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from byr_mcp.models import IndexStatus, SearchHit, SearchResponse, ThreadPage, TopTenItem

SCHEMA_VERSION = "3"
_QUERY_WORD_RE = re.compile(r"[\w\u3400-\u9fff]+", re.UNICODE)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _clean_date(value: str | None) -> str | None:
    if not value:
        return None
    return value[:10] if len(value) >= 10 else value


class ForumIndex(AbstractContextManager["ForumIndex"]):
    """SQLite-backed local catalogue and trigram full-text index."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path.parent, 0o700)
        self._db = sqlite3.connect(self.path)
        os.chmod(self.path, 0o600)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA journal_mode = WAL")
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.path}{suffix}")
            if sidecar.exists():
                os.chmod(sidecar, 0o600)
        self._db.execute("PRAGMA synchronous = NORMAL")
        self._init_schema()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    def commit(self) -> None:
        self._db.commit()

    def _init_schema(self) -> None:
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS boards (
                name TEXT PRIMARY KEY,
                description TEXT,
                section TEXT,
                discovered_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS threads (
                board TEXT NOT NULL,
                thread_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                author TEXT,
                created_at TEXT,
                last_posted_at TEXT,
                reply_count INTEGER,
                total_pages INTEGER NOT NULL DEFAULT 1,
                indexed_pages INTEGER NOT NULL DEFAULT 0,
                content_complete INTEGER NOT NULL DEFAULT 0,
                url TEXT NOT NULL,
                source TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY (board, thread_id)
            );
            CREATE TABLE IF NOT EXISTS posts (
                board TEXT NOT NULL,
                thread_id INTEGER NOT NULL,
                post_id INTEGER NOT NULL,
                position INTEGER,
                author TEXT,
                posted_at TEXT,
                content TEXT NOT NULL,
                url TEXT NOT NULL,
                PRIMARY KEY (board, thread_id, post_id),
                FOREIGN KEY (board, thread_id) REFERENCES threads(board, thread_id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS thread_pages (
                board TEXT NOT NULL,
                thread_id INTEGER NOT NULL,
                page INTEGER NOT NULL,
                fetched_at TEXT NOT NULL,
                content_truncated INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (board, thread_id, page),
                FOREIGN KEY (board, thread_id) REFERENCES threads(board, thread_id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS thread_fetch_failures (
                board TEXT NOT NULL,
                thread_id INTEGER NOT NULL,
                failure_count INTEGER NOT NULL DEFAULT 1,
                last_error TEXT NOT NULL,
                last_attempt_at TEXT NOT NULL,
                PRIMARY KEY (board, thread_id),
                FOREIGN KEY (board, thread_id) REFERENCES threads(board, thread_id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS sightings (
                board TEXT NOT NULL,
                thread_id INTEGER NOT NULL,
                seen_date TEXT NOT NULL,
                rank INTEGER,
                reply_count INTEGER,
                source TEXT NOT NULL,
                PRIMARY KEY (board, thread_id, seen_date, source),
                FOREIGN KEY (board, thread_id) REFERENCES threads(board, thread_id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                board TEXT NOT NULL,
                thread_id INTEGER NOT NULL,
                post_id INTEGER NOT NULL,
                position INTEGER,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                author TEXT,
                posted_at TEXT,
                url TEXT NOT NULL,
                source TEXT NOT NULL,
                UNIQUE(kind, board, thread_id, post_id)
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
                title, content, board, author,
                content='documents', content_rowid='id', tokenize='trigram'
            );
            CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
                INSERT INTO documents_fts(rowid, title, content, board, author)
                VALUES (new.id, new.title, new.content, new.board, coalesce(new.author, ''));
            END;
            CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
                INSERT INTO documents_fts(documents_fts, rowid, title, content, board, author)
                VALUES (
                    'delete', old.id, old.title, old.content, old.board, coalesce(old.author, '')
                );
            END;
            CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE ON documents BEGIN
                INSERT INTO documents_fts(documents_fts, rowid, title, content, board, author)
                VALUES (
                    'delete', old.id, old.title, old.content, old.board, coalesce(old.author, '')
                );
                INSERT INTO documents_fts(rowid, title, content, board, author)
                VALUES (new.id, new.title, new.content, new.board, coalesce(new.author, ''));
            END;
            CREATE INDEX IF NOT EXISTS posts_thread ON posts(board, thread_id, position);
            CREATE INDEX IF NOT EXISTS threads_source ON threads(source);
            CREATE INDEX IF NOT EXISTS docs_thread ON documents(board, thread_id);
            CREATE INDEX IF NOT EXISTS docs_date ON documents(posted_at);
            """
        )
        columns = {
            str(row[1]) for row in self._db.execute("PRAGMA table_info(thread_pages)").fetchall()
        }
        if "content_truncated" not in columns:
            self._db.execute(
                "ALTER TABLE thread_pages ADD COLUMN content_truncated INTEGER NOT NULL DEFAULT 0"
            )
        self.set_metadata("schema_version", SCHEMA_VERSION)
        self._db.commit()

    def set_metadata(self, key: str, value: str) -> None:
        self._db.execute(
            "INSERT INTO metadata(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def get_metadata(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row else None

    def upsert_boards(self, boards: Iterable[tuple[str, str | None, str | None]]) -> int:
        now = _now()
        rows = list(boards)
        self._db.executemany(
            """
            INSERT INTO boards(name, description, section, discovered_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                description=coalesce(excluded.description, boards.description),
                section=coalesce(excluded.section, boards.section),
                discovered_at=excluded.discovered_at
            """,
            [(name, description, section, now) for name, description, section in rows],
        )
        self._db.commit()
        return len(rows)

    def known_board_names(self) -> list[str]:
        rows = self._db.execute(
            "SELECT name FROM boards UNION SELECT DISTINCT board AS name FROM threads ORDER BY name"
        )
        return [str(row[0]) for row in rows]

    def thread_needs_refresh(
        self,
        board: str,
        thread_id: int,
        *,
        reply_count: int | None,
        last_posted_at: str | None,
    ) -> bool:
        """Return whether a newly observed catalogue entry is new or has changed."""
        row = self._db.execute(
            "SELECT reply_count, last_posted_at FROM threads WHERE board=? AND thread_id=?",
            (board, thread_id),
        ).fetchone()
        if row is None:
            return True
        if reply_count is not None and reply_count != row["reply_count"]:
            return True
        return bool(last_posted_at and last_posted_at != row["last_posted_at"])

    def upsert_thread(
        self,
        *,
        board: str,
        thread_id: int,
        title: str,
        url: str,
        source: str,
        author: str | None = None,
        created_at: str | None = None,
        last_posted_at: str | None = None,
        reply_count: int | None = None,
        total_pages: int = 1,
        seen_date: str | None = None,
        rank: int | None = None,
    ) -> None:
        now = _now()
        self._db.execute(
            """
            INSERT INTO threads(
                board, thread_id, title, author, created_at, last_posted_at,
                reply_count, total_pages, url, source, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(board, thread_id) DO UPDATE SET
                title=excluded.title,
                author=coalesce(excluded.author, threads.author),
                created_at=coalesce(excluded.created_at, threads.created_at),
                last_posted_at=coalesce(excluded.last_posted_at, threads.last_posted_at),
                reply_count=coalesce(excluded.reply_count, threads.reply_count),
                total_pages=max(threads.total_pages, excluded.total_pages),
                url=excluded.url,
                last_seen_at=excluded.last_seen_at
            """,
            (
                board,
                thread_id,
                title,
                author,
                created_at,
                last_posted_at,
                reply_count,
                max(total_pages, 1),
                url,
                source,
                now,
                now,
            ),
        )
        posted_at = created_at or seen_date
        self._upsert_document(
            kind="title",
            board=board,
            thread_id=thread_id,
            post_id=-1,
            position=None,
            title=title,
            content="",
            author=author,
            posted_at=posted_at,
            url=url,
            source=source,
        )
        if seen_date:
            self._db.execute(
                """
                INSERT INTO sightings(board, thread_id, seen_date, rank, reply_count, source)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(board, thread_id, seen_date, source) DO UPDATE SET
                    rank=excluded.rank, reply_count=excluded.reply_count
                """,
                (board, thread_id, seen_date, rank, reply_count, source),
            )

    def upsert_preview(self, item: TopTenItem, *, source: str, seen_date: str) -> None:
        self.upsert_thread(
            board=item.board,
            thread_id=item.thread_id,
            title=item.title,
            url=item.url,
            source=source,
            author=item.author,
            created_at=item.published_at.isoformat() if item.published_at else None,
            seen_date=seen_date,
            rank=item.rank,
        )
        if item.preview:
            self._upsert_document(
                kind="preview",
                board=item.board,
                thread_id=item.thread_id,
                post_id=-2,
                position=0,
                title=item.title,
                content=item.preview,
                author=item.author,
                posted_at=item.published_at.isoformat() if item.published_at else seen_date,
                url=item.url,
                source=source,
            )
        self._db.commit()

    def upsert_thread_page(self, page: ThreadPage, *, source: str = "forum") -> int:
        self.upsert_thread(
            board=page.board,
            thread_id=page.thread_id,
            title=page.title,
            url=page.url.split("?", 1)[0],
            source=source,
            created_at=page.created_at,
            total_pages=page.total_pages,
        )
        count = 0
        for post in page.posts:
            post_url = f"{page.url.split('?', 1)[0]}?p={page.page}#{post.position}"
            author = post.author_name or post.author_id
            self._db.execute(
                """
                INSERT INTO posts(
                    board, thread_id, post_id, position, author, posted_at, content, url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(board, thread_id, post_id) DO UPDATE SET
                    position=excluded.position, author=excluded.author,
                    posted_at=excluded.posted_at, content=excluded.content, url=excluded.url
                """,
                (
                    page.board,
                    page.thread_id,
                    post.post_id,
                    post.position,
                    author,
                    post.posted_at,
                    post.content,
                    post_url,
                ),
            )
            self._upsert_document(
                kind="post",
                board=page.board,
                thread_id=page.thread_id,
                post_id=post.post_id,
                position=post.position,
                title=page.title,
                content=post.content,
                author=author,
                posted_at=post.posted_at,
                url=post_url,
                source=source,
            )
            count += 1
        self._db.execute(
            """
            INSERT INTO thread_pages(
                board, thread_id, page, fetched_at, content_truncated
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(board, thread_id, page) DO UPDATE SET
                fetched_at=excluded.fetched_at,
                content_truncated=excluded.content_truncated
            """,
            (
                page.board,
                page.thread_id,
                page.page,
                _now(),
                int(any(post.content_truncated for post in page.posts)),
            ),
        )
        page_state = self._db.execute(
            """
            SELECT count(*), coalesce(sum(content_truncated), 0)
            FROM thread_pages WHERE board=? AND thread_id=?
            """,
            (page.board, page.thread_id),
        ).fetchone()
        indexed_pages = int(page_state[0])
        truncated_pages = int(page_state[1])
        self._db.execute(
            """
            UPDATE threads SET indexed_pages=?, content_complete=?, total_pages=max(total_pages, ?),
                last_seen_at=? WHERE board=? AND thread_id=?
            """,
            (
                indexed_pages,
                int(indexed_pages >= page.total_pages and truncated_pages == 0),
                page.total_pages,
                _now(),
                page.board,
                page.thread_id,
            ),
        )
        self._db.commit()
        return count

    def _upsert_document(
        self,
        *,
        kind: str,
        board: str,
        thread_id: int,
        post_id: int,
        position: int | None,
        title: str,
        content: str,
        author: str | None,
        posted_at: str | None,
        url: str,
        source: str,
    ) -> None:
        self._db.execute(
            """
            INSERT INTO documents(
                kind, board, thread_id, post_id, position, title, content,
                author, posted_at, url, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(kind, board, thread_id, post_id) DO UPDATE SET
                position=excluded.position, title=excluded.title, content=excluded.content,
                author=coalesce(excluded.author, documents.author),
                posted_at=coalesce(excluded.posted_at, documents.posted_at),
                url=excluded.url, source=excluded.source
            """,
            (
                kind,
                board,
                thread_id,
                post_id,
                position,
                title,
                content,
                author,
                posted_at,
                url,
                source,
            ),
        )

    @staticmethod
    def _fts_query(query: str) -> str | None:
        words = _QUERY_WORD_RE.findall(query.strip())
        searchable = [word for word in words if len(word) >= 3]
        if not searchable:
            return None
        return " AND ".join(f'"{word.replace(chr(34), chr(34) * 2)}"' for word in searchable)

    def search(
        self,
        query: str,
        *,
        board: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int = 20,
        offset: int = 0,
        authenticated_session_available: bool = False,
    ) -> SearchResponse:
        query = query.strip()
        if not query:
            raise ValueError("检索词不能为空")
        limit = max(1, min(limit, 100))
        offset = max(offset, 0)
        clauses: list[str] = []
        args: list[object] = []
        if board:
            clauses.append("d.board = ? COLLATE NOCASE")
            args.append(board)
        if start_date:
            clauses.append("substr(coalesce(d.posted_at, ''), 1, 10) >= ?")
            args.append(start_date)
        if end_date:
            clauses.append("substr(coalesce(d.posted_at, ''), 1, 10) <= ?")
            args.append(end_date)
        where = (" AND " + " AND ".join(clauses)) if clauses else ""
        fetch_limit = min((limit + offset) * 8, 1000)
        query_words = _QUERY_WORD_RE.findall(query) or [query]
        short_words = [word for word in query_words if len(word) < 3]
        short_where = "".join(
            " AND (instr(d.title, ?) > 0 OR instr(d.content, ?) > 0)" for _ in short_words
        )
        short_args: list[object] = []
        for word in short_words:
            short_args.extend([word, word])
        fts_query = self._fts_query(query)
        if fts_query:
            rows = self._db.execute(
                f"""
                SELECT d.*, bm25(documents_fts, 8.0, 1.0, 0.2, 0.2) AS score,
                    CASE WHEN instr(lower(d.content), lower(?)) > 0 THEN 0 ELSE 1 END
                        AS content_rank,
                    snippet(documents_fts, 1, '【', '】', '…', 36) AS marked
                FROM documents_fts
                JOIN documents d ON d.id=documents_fts.rowid
                WHERE documents_fts MATCH ? {short_where} {where}
                ORDER BY content_rank, score, coalesce(d.position, 2147483647), d.posted_at DESC
                LIMIT ?
                """,
                [query, fts_query, *short_args, *args, fetch_limit],
            ).fetchall()
        else:
            rows = []

        # Trigram FTS cannot answer one- or two-character searches; LIKE is also a
        # useful forgiving fallback when a user includes punctuation or spacing.
        if not rows:
            words = query_words
            like_clauses = ["(d.title LIKE ? OR d.content LIKE ?)"] * len(words)
            like_args: list[object] = []
            for word in words:
                escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                like_args.extend([f"%{escaped}%", f"%{escaped}%"])
            rows = self._db.execute(
                f"""
                SELECT d.*, 0.0 AS score, 0 AS content_rank, '' AS marked FROM documents d
                WHERE {" AND ".join(like_clauses)} {where}
                ORDER BY d.posted_at DESC
                LIMIT ?
                """,
                [*like_args, *args, fetch_limit],
            ).fetchall()

        # Prefer the actual post/preview over the duplicate title document and keep
        # one strongest excerpt per thread so an agent gets breadth by default.
        priority = {"post": 0, "preview": 1, "title": 2}
        best: dict[tuple[str, int], sqlite3.Row] = {}
        for row in rows:
            key = (str(row["board"]), int(row["thread_id"]))
            current = best.get(key)
            better_kind = (
                current is not None and priority[str(row["kind"])] < priority[str(current["kind"])]
            )
            same_kind_earlier_post = (
                current is not None
                and row["kind"] == current["kind"] == "post"
                and int(row["position"] or 0) < int(current["position"] or 0)
            )
            if current is None or better_kind or same_kind_earlier_post:
                best[key] = row
        selected = list(best.values())[offset : offset + limit]
        hits = [self._row_to_hit(row, query) for row in selected]
        status = self.status(authenticated_session_available=authenticated_session_available)
        return SearchResponse(
            query=query,
            board=board,
            returned=len(hits),
            offset=offset,
            hits=hits,
            coverage=status.coverage,
        )

    def _row_to_hit(self, row: sqlite3.Row, query: str) -> SearchHit:
        kind = str(row["kind"])
        marked = str(row["marked"] or "").strip()
        content = str(row["content"] or "")
        if kind == "title" or not content:
            snippet = str(row["title"])
        elif marked:
            snippet = marked
        else:
            lower = content.casefold()
            position = lower.find(query.casefold())
            start = max(0, position - 100) if position >= 0 else 0
            snippet = content[start : start + 360]
            if start:
                snippet = f"…{snippet}"
            if start + 360 < len(content):
                snippet = f"{snippet}…"
        post_id = int(row["post_id"])
        return SearchHit(
            board=str(row["board"]),
            thread_id=int(row["thread_id"]),
            post_id=post_id if post_id >= 0 else None,
            position=int(row["position"]) if row["position"] is not None else None,
            title=str(row["title"]),
            author=str(row["author"]) if row["author"] else None,
            posted_at=str(row["posted_at"]) if row["posted_at"] else None,
            snippet=snippet,
            match_scope=kind,
            source=str(row["source"]),
            url=str(row["url"]),
            content_indexed=kind == "post",
        )

    def incomplete_threads_for_query(self, query: str, *, limit: int) -> list[tuple[str, int]]:
        response = self.search(query, limit=limit)
        result: list[tuple[str, int]] = []
        for hit in response.hits:
            row = self._db.execute(
                "SELECT content_complete FROM threads WHERE board=? AND thread_id=?",
                (hit.board, hit.thread_id),
            ).fetchone()
            if row and not bool(row[0]):
                result.append((hit.board, hit.thread_id))
        return result

    def incomplete_threads(self, *, limit: int | None = None) -> list[tuple[str, int]]:
        sql = (
            "SELECT t.board, t.thread_id FROM threads t "
            "LEFT JOIN thread_fetch_failures f "
            "ON f.board=t.board AND f.thread_id=t.thread_id "
            "WHERE t.content_complete=0 AND coalesce(f.failure_count, 0) < 3 "
            "ORDER BY t.last_seen_at DESC"
        )
        params: tuple[object, ...] = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (limit,)
        return [(str(r[0]), int(r[1])) for r in self._db.execute(sql, params)]

    def record_thread_failure(self, board: str, thread_id: int, error: str) -> None:
        self._db.execute(
            """
            INSERT INTO thread_fetch_failures(
                board, thread_id, failure_count, last_error, last_attempt_at
            ) VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(board, thread_id) DO UPDATE SET
                failure_count=thread_fetch_failures.failure_count + 1,
                last_error=excluded.last_error,
                last_attempt_at=excluded.last_attempt_at
            """,
            (board, thread_id, error[:1_000], _now()),
        )
        self._db.commit()

    def clear_thread_failure(self, board: str, thread_id: int) -> None:
        self._db.execute(
            "DELETE FROM thread_fetch_failures WHERE board=? AND thread_id=?",
            (board, thread_id),
        )
        self._db.commit()

    def status(self, *, authenticated_session_available: bool = False) -> IndexStatus:
        scalar = lambda sql: int(self._db.execute(sql).fetchone()[0])  # noqa: E731
        date_row = self._db.execute(
            "SELECT min(seen_date), max(seen_date) FROM sightings"
        ).fetchone()
        sources = {
            str(row[0]): int(row[1])
            for row in self._db.execute(
                "SELECT source, count(*) FROM threads GROUP BY source ORDER BY source"
            )
        }
        threads = scalar("SELECT count(*) FROM threads")
        with_content = scalar("SELECT count(DISTINCT board || char(0) || thread_id) FROM posts")
        complete = scalar("SELECT count(*) FROM threads WHERE content_complete=1")
        unavailable = scalar("SELECT count(*) FROM thread_fetch_failures WHERE failure_count >= 3")
        unavailable_note = (
            f"；另有 {unavailable} 个主题连续读取失败（通常是删帖或权限限制）"
            if unavailable
            else ""
        )
        if complete == threads and threads:
            coverage = "本地索引中的主题正文已完整抓取；范围仍以登录账号可见版面为准。"
        elif authenticated_session_available:
            coverage = (
                f"本地有 {threads} 个主题目录，其中 {with_content} 个已有正文；"
                f"已检测到登录会话，可继续运行全站同步补齐{unavailable_note}。"
            )
        else:
            coverage = (
                f"本地有 {threads} 个主题目录，其中 {with_content} 个已有正文。"
                "当前主要覆盖历史十大和公开 RSS，不等同于论坛全量；"
                f"配置本机会话并运行 full sync 后可扩展到账号可见全站{unavailable_note}。"
            )
        return IndexStatus(
            database_path=str(self.path.resolve()),
            boards=scalar("SELECT count(*) FROM boards"),
            threads=threads,
            threads_with_content=with_content,
            complete_threads=complete,
            posts=scalar("SELECT count(*) FROM posts"),
            repeatedly_unavailable_threads=unavailable,
            oldest_seen_date=_clean_date(str(date_row[0])) if date_row[0] else None,
            newest_seen_date=_clean_date(str(date_row[1])) if date_row[1] else None,
            recent_sync_at=self.get_metadata("recent_sync_at"),
            sources=sources,
            authenticated_session_available=authenticated_session_available,
            coverage=coverage,
        )
