"""SQLite storage for the collectfire training dataset.

Two tables:
- articles: one row per distinct public article.
- metrics: append-only observations. A new capture is a new row; history
  is never overwritten. Non-captured metrics store NULL, never 0.
"""
from __future__ import annotations

import csv
import sqlite3
from pathlib import Path

from .models import (
    ArticleRecord,
    Availability,
    METRIC_NAMES,
    MetricReading,
    ObservationBatch,
    utc_now_iso,
)

SCHEMA_VERSION = 1

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS articles (
    article_id        TEXT PRIMARY KEY,
    account           TEXT NOT NULL,
    title             TEXT NOT NULL,
    content           TEXT NOT NULL DEFAULT '',
    summary           TEXT NOT NULL DEFAULT '',
    publish_time      TEXT NOT NULL DEFAULT '',
    article_url       TEXT NOT NULL DEFAULT '',
    category          TEXT NOT NULL DEFAULT '',
    word_count        INTEGER NOT NULL DEFAULT 0,
    paragraph_count   INTEGER NOT NULL DEFAULT 0,
    image_count       INTEGER NOT NULL DEFAULT 0,
    content_status    TEXT NOT NULL DEFAULT 'not_found'
                      CHECK (content_status IN ('captured','blocked','failed','not_found')),
    content_source    TEXT NOT NULL DEFAULT '',
    discovered_at     TEXT NOT NULL DEFAULT '',
    content_captured_at TEXT NOT NULL DEFAULT '',
    slot_position     INTEGER,
    slot_type         TEXT NOT NULL DEFAULT '',
    card_class        TEXT NOT NULL DEFAULT '',
    UNIQUE (account, title, publish_time)
);

CREATE TABLE IF NOT EXISTS metrics (
    observation_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    article_id        TEXT NOT NULL REFERENCES articles(article_id) ON DELETE CASCADE,
    captured_at       TEXT NOT NULL,
    elapsed_hours     REAL,
    metric            TEXT NOT NULL
                      CHECK (metric IN ('views','likes','wow','shares','favorites')),
    value             INTEGER,
    display_value     TEXT NOT NULL DEFAULT '',
    source            TEXT NOT NULL,
    availability_status TEXT NOT NULL
                      CHECK (availability_status IN
                        ('captured','censored','not_visible','not_supported',
                         'collection_failed','blocked')),
    match_status      TEXT NOT NULL DEFAULT '',
    note              TEXT NOT NULL DEFAULT '',
    CHECK (
        (availability_status = 'captured' AND value IS NOT NULL)
        OR (availability_status <> 'captured' AND value IS NULL)
    ),
    UNIQUE (article_id, captured_at, metric, source)
);

CREATE INDEX IF NOT EXISTS idx_metrics_article ON metrics(article_id, captured_at);
CREATE INDEX IF NOT EXISTS idx_articles_account ON articles(account);
CREATE INDEX IF NOT EXISTS idx_articles_publish ON articles(publish_time);
"""

ARTICLES_CSV_FIELDS = [
    "article_id", "account", "title", "content", "summary", "publish_time",
    "article_url", "category", "word_count", "paragraph_count", "image_count",
    "content_status", "content_source", "discovered_at", "content_captured_at",
    "slot_position", "slot_type", "card_class",
]

METRICS_CSV_FIELDS = [
    "observation_id", "article_id", "account", "title", "captured_at",
    "elapsed_hours", "metric", "value", "display_value", "source",
    "availability_status", "match_status", "note",
]


def connect(path: str | Path) -> sqlite3.Connection:
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    # Additive upgrade for existing local databases; preserve all current rows.
    article_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(articles)").fetchall()
    }
    for column, declaration in (
        ("slot_position", "INTEGER"),
        ("slot_type", "TEXT NOT NULL DEFAULT ''"),
        ("card_class", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in article_columns:
            conn.execute(f"ALTER TABLE articles ADD COLUMN {column} {declaration}")
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()


def upsert_article(conn: sqlite3.Connection, article: ArticleRecord) -> str:
    conn.execute(
        """
        INSERT INTO articles (
            article_id, account, title, content, summary, publish_time, article_url,
            category, word_count, paragraph_count, image_count, content_status,
            content_source, discovered_at, content_captured_at,
            slot_position, slot_type, card_class
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(article_id) DO UPDATE SET
            content = CASE WHEN excluded.content <> '' THEN excluded.content ELSE articles.content END,
            summary = CASE WHEN excluded.summary <> '' THEN excluded.summary ELSE articles.summary END,
            publish_time = CASE
                WHEN excluded.publish_time <> ''
                 AND (articles.publish_time = ''
                      OR LENGTH(excluded.publish_time) > LENGTH(articles.publish_time))
                THEN excluded.publish_time ELSE articles.publish_time END,
            article_url = CASE WHEN excluded.article_url <> '' THEN excluded.article_url ELSE articles.article_url END,
            category = CASE WHEN excluded.category <> '' THEN excluded.category ELSE articles.category END,
            word_count = CASE WHEN excluded.word_count > 0 THEN excluded.word_count ELSE articles.word_count END,
            paragraph_count = CASE WHEN excluded.paragraph_count > 0 THEN excluded.paragraph_count ELSE articles.paragraph_count END,
            image_count = CASE WHEN excluded.image_count > 0 THEN excluded.image_count ELSE articles.image_count END,
            content_status = CASE WHEN excluded.content_status = 'captured' THEN excluded.content_status ELSE articles.content_status END,
            content_source = CASE WHEN excluded.content_source <> '' THEN excluded.content_source ELSE articles.content_source END,
            content_captured_at = CASE WHEN excluded.content_captured_at <> '' THEN excluded.content_captured_at ELSE articles.content_captured_at END,
            slot_position = COALESCE(excluded.slot_position, articles.slot_position),
            slot_type = COALESCE(NULLIF(excluded.slot_type, ''), articles.slot_type),
            card_class = COALESCE(NULLIF(excluded.card_class, ''), articles.card_class)
        """,
        (
            article.article_id, article.account, article.title, article.content,
            article.summary, article.publish_time, article.article_url,
            article.category, article.word_count, article.paragraph_count,
            article.image_count, article.content_status, article.content_source,
            article.discovered_at or utc_now_iso(), article.content_captured_at,
            article.slot_position, article.slot_type, article.card_class,
        ),
    )
    conn.commit()
    return article.article_id


def record_observation(conn: sqlite3.Connection, batch: ObservationBatch) -> int:
    """Append one capture session. Duplicate (article, time, metric, source) is ignored."""
    inserted = 0
    for reading in batch.readings:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO metrics (
                article_id, captured_at, elapsed_hours, metric, value,
                display_value, source, availability_status, match_status, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch.article_id, batch.captured_at, batch.elapsed_hours,
                reading.metric, reading.value, reading.display_value,
                reading.source, reading.availability.value, batch.match_status,
                reading.note,
            ),
        )
        inserted += cur.rowcount
    conn.commit()
    return inserted


def record_uia_snapshot(
    conn: sqlite3.Connection,
    *,
    article_id: str,
    captured_at: str,
    readings: dict[str, MetricReading],
    elapsed_hours: float | None,
    match_status: str,
) -> int:
    ordered = [readings[m] for m in METRIC_NAMES if m in readings]
    return record_observation(
        conn,
        ObservationBatch(
            article_id=article_id,
            captured_at=captured_at,
            readings=ordered,
            match_status=match_status,
            elapsed_hours=elapsed_hours,
        ),
    )


def export_csv(conn: sqlite3.Connection, out_dir: str | Path) -> tuple[Path, Path]:
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    articles_path = target / "articles.csv"
    metrics_path = target / "metrics.csv"

    rows = conn.execute(f"SELECT {', '.join(ARTICLES_CSV_FIELDS)} FROM articles ORDER BY publish_time, account").fetchall()
    with articles_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=ARTICLES_CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow(dict(row))

    metric_rows = conn.execute(
        """
        SELECT m.observation_id, m.article_id, a.account, a.title, m.captured_at,
               m.elapsed_hours, m.metric, m.value, m.display_value, m.source,
               m.availability_status, m.match_status, m.note
        FROM metrics m JOIN articles a ON a.article_id = m.article_id
        ORDER BY m.captured_at, a.account, m.metric
        """
    ).fetchall()
    with metrics_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=METRICS_CSV_FIELDS)
        writer.writeheader()
        for row in metric_rows:
            writer.writerow(dict(row))
    return articles_path, metrics_path


def summarize(conn: sqlite3.Connection) -> dict:
    articles = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    captured = conn.execute("SELECT COUNT(*) FROM articles WHERE content_status='captured'").fetchone()[0]
    metrics = conn.execute("SELECT COUNT(*) FROM metrics").fetchone()[0]
    numeric = conn.execute("SELECT COUNT(*) FROM metrics WHERE availability_status='captured'").fetchone()[0]
    by_status = {
        row["availability_status"]: row["n"]
        for row in conn.execute(
            "SELECT availability_status, COUNT(*) AS n FROM metrics GROUP BY availability_status"
        )
    }
    by_metric = {
        row["metric"]: row["n"]
        for row in conn.execute(
            "SELECT metric, COUNT(*) AS n FROM metrics WHERE availability_status='captured' GROUP BY metric"
        )
    }
    return {
        "articles": articles,
        "articles_with_content": captured,
        "metric_observations": metrics,
        "numeric_observations": numeric,
        "by_availability": by_status,
        "captured_by_metric": by_metric,
    }


def load_article(conn: sqlite3.Connection, article_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM articles WHERE article_id = ?", (article_id,)).fetchone()


def find_articles_by_account_title(
    conn: sqlite3.Connection, account: str, title: str
) -> list[sqlite3.Row]:
    """Return existing identity matches, preferring records with richer dates."""
    return conn.execute(
        """
        SELECT * FROM articles
        WHERE account = ? AND title = ?
        ORDER BY CASE WHEN publish_time <> '' THEN 1 ELSE 0 END DESC,
                 LENGTH(publish_time) DESC, discovered_at ASC
        """,
        (account, title),
    ).fetchall()


def latest_metrics(conn: sqlite3.Connection, article_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM metrics WHERE article_id = ?
        ORDER BY captured_at DESC, metric
        """,
        (article_id,),
    ).fetchall()


def has_content(conn: sqlite3.Connection, article_id: str, account: str = "", title: str = "") -> bool:
    row = conn.execute(
        "SELECT content_status FROM articles WHERE article_id = ?", (article_id,)
    ).fetchone()
    if row is None and account and title:
        row = conn.execute(
            "SELECT content_status FROM articles WHERE account = ? AND title = ? ORDER BY publish_time DESC LIMIT 1",
            (account, title),
        ).fetchone()
    return bool(row and row["content_status"] == "captured")


def availability_values() -> tuple[str, ...]:
    return tuple(a.value for a in Availability)
