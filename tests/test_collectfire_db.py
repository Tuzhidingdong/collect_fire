from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collectfire import db  # noqa: E402
from collectfire.models import (  # noqa: E402
    ArticleRecord,
    Availability,
    MetricReading,
    ObservationBatch,
    elapsed_hours,
    stable_article_id,
)
from collectfire.textstats import (  # noqa: E402
    image_count,
    paragraph_count,
    summarize_text,
    word_count,
)


class ArticleIdentityTests(unittest.TestCase):
    def test_article_id_is_stable_and_url_independent(self):
        a = stable_article_id("芯的未来", "硬碳负极", "2026-10-08")
        b = stable_article_id("芯的未来 ", "硬碳 负极", "2026-10-08T12:00:00")
        self.assertEqual(a, b)
        self.assertTrue(a.startswith("art_"))

    def test_article_id_changes_with_publish_day(self):
        a = stable_article_id("A", "T", "2026-10-08")
        b = stable_article_id("A", "T", "2026-10-09")
        self.assertNotEqual(a, b)

    def test_elapsed_hours(self):
        self.assertEqual(elapsed_hours("2026-12-18T00:00:00+08:00", "2026-12-19T00:00:00+08:00"), 24.0)
        self.assertIsNone(elapsed_hours("", "2026-12-19T00:00:00+08:00"))
        self.assertIsNone(elapsed_hours("2026-12-19T00:00:00+08:00", "2026-12-18T00:00:00+08:00"))


class MetricReadingTests(unittest.TestCase):
    def test_not_visible_cannot_carry_zero(self):
        with self.assertRaises(ValueError):
            MetricReading("views", Availability.NOT_VISIBLE, value=0)

    def test_captured_requires_value(self):
        with self.assertRaises(ValueError):
            MetricReading("views", Availability.CAPTURED, value=None)

    def test_real_zero_is_allowed_when_captured(self):
        reading = MetricReading("likes", Availability.CAPTURED, value=0)
        self.assertEqual(reading.value, 0)


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "test.sqlite3")
        db.init_schema(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_article_upsert_and_metric_append_only(self):
        article = ArticleRecord(
            article_id="art_1", account="A", title="T", publish_time="2026-12-01",
            content="body", word_count=10, paragraph_count=2, image_count=1,
            content_status="captured",
        )
        db.upsert_article(self.conn, article)
        db.upsert_article(self.conn, article)

        batch1 = ObservationBatch(
            article_id="art_1", captured_at="2026-12-02T00:00:00+08:00",
            readings=[MetricReading("views", Availability.CAPTURED, value=100, source="uia")],
            elapsed_hours=24.0,
        )
        batch2 = ObservationBatch(
            article_id="art_1", captured_at="2026-12-03T00:00:00+08:00",
            readings=[MetricReading("views", Availability.CAPTURED, value=150, source="uia")],
            elapsed_hours=48.0,
        )
        db.record_observation(self.conn, batch1)
        db.record_observation(self.conn, batch2)
        rows = self.conn.execute("SELECT value, elapsed_hours FROM metrics ORDER BY captured_at").fetchall()
        self.assertEqual([r["value"] for r in rows], [100, 150])
        self.assertEqual([r["elapsed_hours"] for r in rows], [24.0, 48.0])

    def test_duplicate_capture_is_ignored(self):
        db.upsert_article(self.conn, ArticleRecord("art_2", "A", "T2"))
        batch = ObservationBatch(
            article_id="art_2", captured_at="2026-12-02T00:00:00+08:00",
            readings=[MetricReading("views", Availability.CAPTURED, value=5, source="uia")],
        )
        self.assertEqual(db.record_observation(self.conn, batch), 1)
        self.assertEqual(db.record_observation(self.conn, batch), 0)


    def test_legacy_articles_table_migrates_idempotently_and_refetch_backfills_slots(self):
        path = Path(self.tmp.name) / "legacy.sqlite3"
        conn = db.connect(path)
        try:
            conn.execute(
                """
                CREATE TABLE articles (
                    article_id TEXT PRIMARY KEY,
                    account TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    publish_time TEXT NOT NULL DEFAULT '',
                    article_url TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '',
                    word_count INTEGER NOT NULL DEFAULT 0,
                    paragraph_count INTEGER NOT NULL DEFAULT 0,
                    image_count INTEGER NOT NULL DEFAULT 0,
                    content_status TEXT NOT NULL DEFAULT 'not_found'
                        CHECK (content_status IN ('captured','blocked','failed','not_found')),
                    content_source TEXT NOT NULL DEFAULT '',
                    discovered_at TEXT NOT NULL DEFAULT '',
                    content_captured_at TEXT NOT NULL DEFAULT '',
                    UNIQUE (account, title, publish_time)
                )
                """
            )
            conn.execute(
                "INSERT INTO articles(article_id, account, title, content) VALUES (?, ?, ?, ?)",
                ("legacy-1", "Legacy Account", "Existing title", "keep this content"),
            )
            conn.commit()

            db.init_schema(conn)
            db.init_schema(conn)
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(articles)").fetchall()
            }
            self.assertTrue({"slot_position", "slot_type", "card_class"}.issubset(columns))
            existing = db.load_article(conn, "legacy-1")
            self.assertEqual(existing["content"], "keep this content")
            self.assertIsNone(existing["slot_position"])
            self.assertEqual(existing["slot_type"], "")
            self.assertEqual(existing["card_class"], "")

            db.upsert_article(conn, ArticleRecord(
                article_id="legacy-1", account="Legacy Account", title="Existing title",
                slot_position=1, slot_type="headline", card_class="first_item",
            ))
            # Partial re-captures must not erase metadata already known.
            db.upsert_article(conn, ArticleRecord(
                article_id="legacy-1", account="Legacy Account", title="Existing title",
            ))
            updated = db.load_article(conn, "legacy-1")
            self.assertEqual(updated["slot_position"], 1)
            self.assertEqual(updated["slot_type"], "headline")
            self.assertEqual(updated["card_class"], "first_item")
        finally:
            conn.close()

    def test_non_visible_metric_is_null_not_zero(self):
        db.upsert_article(self.conn, ArticleRecord("art_3", "A", "T3"))
        db.record_observation(self.conn, ObservationBatch(
            article_id="art_3", captured_at="2026-12-02T00:00:00+08:00",
            readings=[MetricReading("shares", Availability.NOT_VISIBLE)],
        ))
        row = self.conn.execute("SELECT value, availability_status FROM metrics").fetchone()
        self.assertIsNone(row["value"])
        self.assertEqual(row["availability_status"], "not_visible")

    def test_schema_check_rejects_zero_for_not_visible(self):
        db.upsert_article(self.conn, ArticleRecord("art_4", "A", "T4"))
        with self.assertRaises(Exception):
            self.conn.execute(
                "INSERT INTO metrics(article_id,captured_at,metric,value,source,availability_status) "
                "VALUES ('art_4','2026-12-02','views',0,'uia','not_visible')"
            )

    def test_export_csv_and_summary(self):
        db.upsert_article(self.conn, ArticleRecord(
            "art_5", "A", "T5", content_status="captured", content="x",
            slot_position=2, slot_type="secondary", card_class="other_item"))
        db.record_observation(self.conn, ObservationBatch(
            article_id="art_5", captured_at="2026-12-02T00:00:00+08:00",
            readings=[
                MetricReading("views", Availability.CAPTURED, value=10, source="uia"),
                MetricReading("likes", Availability.NOT_VISIBLE),
            ],
        ))
        out = Path(self.tmp.name) / "export"
        articles_csv, metrics_csv = db.export_csv(self.conn, out)
        with articles_csv.open(encoding="utf-8-sig") as fh:
            article_rows = list(csv.DictReader(fh))
        self.assertEqual(len(article_rows), 1)
        self.assertEqual(article_rows[0]["slot_position"], "2")
        self.assertEqual(article_rows[0]["slot_type"], "secondary")
        self.assertEqual(article_rows[0]["card_class"], "other_item")
        with metrics_csv.open(encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), 2)
        summary = db.summarize(self.conn)
        self.assertEqual(summary["articles"], 1)
        self.assertEqual(summary["captured_by_metric"], {"views": 1})


class TextStatsTests(unittest.TestCase):
    def test_word_count_mixes_cjk_and_latin(self):
        self.assertEqual(word_count("你好 world 2026"), 2 + 2)

    def test_paragraph_and_image_counts(self):
        html = "<p>one</p><p> </p><p>two</p><img src='a.png'><img src='b.png'>"
        self.assertEqual(paragraph_count(html), 2)
        self.assertEqual(image_count(html), 2)

    def test_summary_truncates(self):
        self.assertTrue(summarize_text("材" * 200, limit=10).endswith("…"))


if __name__ == "__main__":
    unittest.main()
