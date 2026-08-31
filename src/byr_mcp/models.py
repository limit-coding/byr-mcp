from datetime import datetime

from pydantic import BaseModel, Field


class TopTenItem(BaseModel):
    """One entry from the BYR BBS daily top-ten feed."""

    rank: int = Field(description="One-based position in the top-ten feed.")
    title: str
    board: str
    thread_id: int
    author: str | None = None
    published_at: datetime | None = None
    url: str
    preview: str = Field(description="A bounded plain-text preview of the first post.")
    preview_truncated: bool = False
    attachments: list[str] = Field(default_factory=list)


class TopTenFeed(BaseModel):
    """Current top-ten entries and feed metadata."""

    source_url: str
    fetched_at: datetime
    last_built_at: datetime | None = None
    items: list[TopTenItem]


class ThreadPost(BaseModel):
    """A privacy-minimized post returned from a BYR thread page."""

    post_id: int
    position: int = Field(description="Floor number; zero is the original post.")
    author_id: str | None = None
    author_name: str | None = None
    posted_at: str | None = None
    content: str
    content_truncated: bool = False
    attachments: list[str] = Field(default_factory=list)
    upvotes: int = 0
    downvotes: int = 0


class ThreadPage(BaseModel):
    """One page of a BYR thread."""

    board: str
    board_description: str | None = None
    thread_id: int
    title: str
    created_at: str | None = None
    page: int
    total_pages: int
    anonymous: bool = False
    url: str
    posts: list[ThreadPost]
    popular_replies: list[ThreadPost] = Field(default_factory=list)


class BoardSummary(BaseModel):
    """A board discovered from a public or authenticated forum section tree."""

    name: str
    description: str | None = None
    section: str | None = None


class BoardThread(BaseModel):
    """One thread reference from a board catalogue page or RSS feed."""

    board: str
    thread_id: int
    title: str
    author: str | None = None
    created_at: str | None = None
    last_posted_at: str | None = None
    reply_count: int | None = None
    url: str


class BoardPage(BaseModel):
    """One authenticated board catalogue page."""

    board: str
    description: str | None = None
    page: int
    total_pages: int
    threads: list[BoardThread]


class SearchHit(BaseModel):
    """One locally indexed post or thread-title match."""

    board: str
    thread_id: int
    post_id: int | None = None
    position: int | None = None
    title: str
    author: str | None = None
    posted_at: str | None = None
    snippet: str
    match_scope: str = Field(description="post、preview 或 title。")
    source: str
    url: str
    content_indexed: bool


class SearchResponse(BaseModel):
    """Search hits plus an explicit statement of local-index coverage."""

    query: str
    board: str | None = None
    returned: int
    offset: int
    hits: list[SearchHit]
    coverage: str


class IndexStatus(BaseModel):
    """Coverage and freshness of the local search index."""

    database_path: str
    boards: int
    threads: int
    threads_with_content: int
    complete_threads: int
    posts: int
    repeatedly_unavailable_threads: int = 0
    oldest_seen_date: str | None = None
    newest_seen_date: str | None = None
    recent_sync_at: str | None = None
    sources: dict[str, int] = Field(default_factory=dict)
    authenticated_session_available: bool = False
    coverage: str


class SyncReport(BaseModel):
    """Machine-readable result of an indexing operation."""

    operation: str
    boards_seen: int = 0
    threads_seen: int = 0
    posts_seen: int = 0
    pages_fetched: int = 0
    failure_count: int = 0
    failures: list[str] = Field(default_factory=list)

    def add_failure(self, message: str, *, sample_limit: int = 100) -> None:
        """Count every failure while keeping command output bounded."""
        self.failure_count += 1
        if len(self.failures) < sample_limit:
            self.failures.append(message)
