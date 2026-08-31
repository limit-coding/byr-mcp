import io
import json
import re
import zipfile
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

import httpx

from byr_mcp.index import ForumIndex
from byr_mcp.models import SyncReport

ARCHIVE_ZIP_URL = "https://codeload.github.com/chyroc/byr-topten/zip/refs/heads/master"
THREAD_PATH_RE = re.compile(r"^/article/([^/]+)/([0-9]+)$")
DATE_NAME_RE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})\.json$")


def _json_members_from_directory(source: Path) -> Iterable[tuple[str, bytes]]:
    root = source / "json" if (source / "json").is_dir() else source
    for path in sorted(root.glob("*.json")):
        yield path.name, path.read_bytes()


def _json_members_from_zip(content: bytes) -> Iterable[tuple[str, bytes]]:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        for name in sorted(archive.namelist()):
            if "/json/" in name and name.endswith(".json"):
                yield Path(name).name, archive.read(name)


def import_archive_members(
    index: ForumIndex,
    members: Iterable[tuple[str, bytes]],
) -> SyncReport:
    """Import the public historical top-ten catalogue (titles/URLs/counts only)."""
    report = SyncReport(operation="import_history")
    for filename, content in members:
        match = DATE_NAME_RE.search(filename)
        if not match:
            continue
        seen_date = match.group(1)
        try:
            date.fromisoformat(seen_date)
            payload = json.loads(content.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            report.add_failure(f"{filename}: {exc}")
            continue
        if payload is None:
            continue
        if not isinstance(payload, list):
            report.add_failure(f"{filename}: 顶层不是列表")
            continue
        for rank, raw in enumerate(payload, start=1):
            if not isinstance(raw, dict):
                continue
            title = str(raw.get("title") or "").strip()
            url = str(raw.get("url") or "").strip()
            path_match = THREAD_PATH_RE.match(urlparse(url).path)
            if not title or path_match is None:
                continue
            board, raw_thread_id = path_match.groups()
            count = raw.get("count")
            try:
                count = int(count) if count is not None else None
            except (TypeError, ValueError):
                count = None
            index.upsert_thread(
                board=board,
                thread_id=int(raw_thread_id),
                title=title,
                url=url,
                source="byr-topten-history",
                reply_count=count,
                seen_date=seen_date,
                rank=rank,
            )
            report.threads_seen += 1
    index.set_metadata("history_imported_at", date.today().isoformat())
    index.commit()  # Commit the final metadata batch as one durable checkpoint.
    return report


async def import_history(
    index: ForumIndex,
    *,
    source: Path | None = None,
    timeout_seconds: float = 60.0,
) -> SyncReport:
    if source is not None:
        return import_archive_members(index, _json_members_from_directory(source))
    async with httpx.AsyncClient(
        follow_redirects=True,
        timeout=httpx.Timeout(timeout_seconds),
        headers={"User-Agent": "byr-mcp/0.2 historical-index importer"},
    ) as client:
        response = await client.get(ARCHIVE_ZIP_URL)
        response.raise_for_status()
    return import_archive_members(index, _json_members_from_zip(response.content))
