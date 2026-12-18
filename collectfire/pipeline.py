"""Collection orchestration: discovery rows -> articles/metrics tables."""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

from . import db
from .content import ContentFetcher, ContentResult
from .models import (
    ArticleRecord,
    Availability,
    METRIC_NAMES,
    MetricReading,
    ObservationBatch,
    elapsed_hours,
    stable_article_id,
    utc_now_iso,
)
from .uia import UiaSnapshot


def load_accounts_meta(path: str | Path | None) -> dict[str, dict]:
    if not path or not Path(path).exists():
        return {}
    with Path(path).open("r", encoding="utf-8-sig", newline="") as fh:
        return {row.get("account", "").strip(): row for row in csv.DictReader(fh) if row.get("account")}


def category_for_account(account: str, meta: dict[str, dict]) -> str:
    return (meta.get(account) or {}).get("domain", "").strip() or "uncategorized"


def article_from_content(row: dict, result: ContentResult, category: str) -> ArticleRecord:
    account = result.account or row.get("account", "")
    title = result.title or row.get("title", "")
    publish_time = result.publish_time or row.get("publish_time", "")
    return ArticleRecord(
        article_id=stable_article_id(account, title, publish_time),
        account=account,
        title=title,
        content=result.content,
        summary=result.summary,
        publish_time=publish_time,
        article_url=result.final_url or row.get("article_url", ""),
        category=category,
        word_count=result.words,
        paragraph_count=result.paragraphs,
        image_count=result.images,
        content_status=result.status,
        content_source="wechat_public_article_edge" if result.captured else "",
        discovered_at=utc_now_iso(),
        content_captured_at=utc_now_iso() if result.captured else "",
    )


def article_from_row(row: dict, category: str) -> ArticleRecord:
    return ArticleRecord(
        article_id=stable_article_id(row.get("account", ""), row.get("title", ""), row.get("publish_time", "")),
        account=row.get("account", ""),
        title=row.get("title", ""),
        summary=row.get("digest", ""),
        publish_time=row.get("publish_time", ""),
        article_url=row.get("article_url", ""),
        category=category,
        content_status="not_found",
        discovered_at=utc_now_iso(),
    )


@dataclass
class IngestStats:
    processed: int = 0
    content_captured: int = 0
    content_blocked: int = 0
    content_failed: int = 0
    skipped_resume: int = 0
    uia_observed: int = 0
    per_article: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "processed": self.processed,
            "content_captured": self.content_captured,
            "content_blocked": self.content_blocked,
            "content_failed": self.content_failed,
            "skipped_resume": self.skipped_resume,
            "uia_observed": self.uia_observed,
        }


def ingest_rows(
    conn,
    rows: list[dict],
    *,
    fetcher: ContentFetcher | None = None,
    accounts_meta: dict[str, dict] | None = None,
    limit: int | None = None,
    fetch_content: bool = True,
    uia_snapshot: UiaSnapshot | None = None,
) -> IngestStats:
    stats = IngestStats()
    meta = accounts_meta or {}
    targets = rows[:limit] if limit else rows
    for row in targets:
        account = row.get("account", "")
        title = row.get("title", "")
        publish_time = row.get("publish_time", "")
        article_id = stable_article_id(account, title, publish_time)
        if db.has_content(conn, article_id, account, title):
            stats.skipped_resume += 1
            continue
        stats.processed += 1
        category = category_for_account(account, meta)
        record = article_from_row(row, category)
        entry = {"article_id": article_id, "account": account, "title": title, "status": "pending"}
        if fetch_content and fetcher is not None:
            result = fetcher.fetch(row.get("article_url", ""))
            record = article_from_content(row, result, category)
            entry.update({"status": result.status, "open_ms": result.open_ms,
                          "read_ms": result.read_ms, "error": result.error})
            if result.captured:
                stats.content_captured += 1
            elif result.status == "blocked":
                stats.content_blocked += 1
            else:
                stats.content_failed += 1
        db.upsert_article(conn, record)
        if uia_snapshot is not None and uia_snapshot.match_status == "exact":
            if uia_snapshot.visible_title and title and uia_snapshot.visible_title != title:
                entry["uia_note"] = "visible title differs from discovered title; observation not stored"
            else:
                stored = record_uia_for_article(conn, record.article_id, uia_snapshot, record.publish_time)
                stats.uia_observed += stored
                entry["uia_stored"] = stored
        stats.per_article.append(entry)
    return stats


def record_uia_for_article(
    conn,
    article_id: str,
    snapshot: UiaSnapshot,
    publish_time: str,
) -> int:
    readings = {name: snapshot.readings[name] for name in METRIC_NAMES if name in snapshot.readings}
    return db.record_uia_snapshot(
        conn,
        article_id=article_id,
        captured_at=snapshot.captured_at,
        readings=readings,
        elapsed_hours=elapsed_hours(publish_time, snapshot.captured_at),
        match_status=snapshot.match_status,
    )


def write_uia_targets(conn, out_csv: str | Path, *, limit: int = 20, require_content: bool = True) -> int:
    """Write pending articles for the manual-open UIA collector (local only)."""
    where = "WHERE content_status = 'captured'" if require_content else ""
    rows = conn.execute(
        f"SELECT article_id, account, title, publish_time, article_url FROM articles {where} "
        "ORDER BY publish_time DESC, account LIMIT ?",
        (limit,),
    ).fetchall()
    path = Path(out_csv)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["article_id", "account", "title", "publish_time", "article_url", "manual_wait_s"])
        for row in rows:
            writer.writerow([row["article_id"], row["account"], row["title"], row["publish_time"], row["article_url"], ""])
    return len(rows)
