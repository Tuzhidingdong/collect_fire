from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collectfire import db  # noqa: E402
from collectfire.content import ContentResult, detect_block, parse_publish_time  # noqa: E402
from collectfire.models import Availability  # noqa: E402
from collectfire.pipeline import ingest_rows, write_uia_targets  # noqa: E402
from collectfire.uia import UiaSnapshot, parse_visible_counters  # noqa: E402


class FakeFetcher:
    def __init__(self, results):
        self.results = list(results)
        self.calls = 0

    def fetch(self, url):
        self.calls += 1
        return self.results.pop(0) if self.results else ContentResult(url=url, status="failed", error="no fixture")


def captured(url, title, account="A"):
    return ContentResult(
        url=url, final_url=url, status="captured", title=title, account=account,
        publish_time="2026-12-01 10:00:00", content="正文内容", summary="摘要",
        words=4, paragraphs=1, images=2, open_ms=100, read_ms=50,
    )


class ContentParsingTests(unittest.TestCase):
    def test_parse_publish_time_from_epoch(self):
        self.assertTrue(parse_publish_time('var ct = "1764596400";').startswith("20"))

    def test_parse_publish_time_from_visible_text(self):
        self.assertEqual(parse_publish_time("", "发布于 2026年12月1日"), "2026-12-01")

    def test_detect_block(self):
        self.assertIn("captcha", detect_block("https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?x=1", ""))
        self.assertIn("环境异常", detect_block("https://mp.weixin.qq.com/s", "环境异常"))
        self.assertEqual(detect_block("https://mp.weixin.qq.com/s", "正常文章"), "")


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "p.sqlite3")
        db.init_schema(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_ingest_records_articles_and_resumes(self):
        rows = [
            {"account": "A", "title": "T1", "publish_time": "2026-12-01", "article_url": "u1"},
            {"account": "A", "title": "T2", "publish_time": "2026-12-02", "article_url": "u2"},
        ]
        fetcher = FakeFetcher([captured("u1", "T1"), captured("u2", "T2")])
        stats = ingest_rows(self.conn, rows, fetcher=fetcher)
        self.assertEqual(stats.content_captured, 2)
        self.assertEqual(fetcher.calls, 2)
        stats2 = ingest_rows(self.conn, rows, fetcher=fetcher)
        self.assertEqual(stats2.skipped_resume, 2)
        self.assertEqual(fetcher.calls, 2)

    def test_blocked_content_is_stored_without_metrics(self):
        rows = [{"account": "A", "title": "T1", "publish_time": "2026-12-01", "article_url": "u1"}]
        fetcher = FakeFetcher([ContentResult(url="u1", status="blocked", error="blocked_text:环境异常")])
        stats = ingest_rows(self.conn, rows, fetcher=fetcher)
        self.assertEqual(stats.content_blocked, 1)
        row = self.conn.execute("SELECT content_status FROM articles").fetchone()
        self.assertEqual(row["content_status"], "blocked")

    def test_uia_snapshot_stored_as_observation(self):
        rows = [{"account": "A", "title": "T1", "publish_time": "2026-12-01", "article_url": "u1"}]
        snapshot = UiaSnapshot(
            hwnd=1, captured_at="2026-12-02T00:00:00+08:00", visible_title="T1",
            match_status="exact", stable=True,
            readings=parse_visible_counters("阅读 123 赞 4"),
        )
        stats = ingest_rows(self.conn, rows, uia_snapshot=snapshot, fetch_content=False)
        self.assertEqual(stats.uia_observed, 5)
        rows_db = self.conn.execute("SELECT metric, value, availability_status FROM metrics ORDER BY metric").fetchall()
        by_metric = {r["metric"]: (r["value"], r["availability_status"]) for r in rows_db}
        self.assertEqual(by_metric["views"], (123, Availability.CAPTURED.value))
        self.assertEqual(by_metric["likes"], (4, Availability.CAPTURED.value))
        self.assertIsNone(by_metric["wow"][0])
        self.assertEqual(by_metric["wow"][1], Availability.NOT_VISIBLE.value)

    def test_write_uia_targets(self):
        rows = [{"account": "A", "title": "T1", "publish_time": "2026-12-01", "article_url": "u1"}]
        ingest_rows(self.conn, rows, fetcher=FakeFetcher([captured("u1", "T1")]))
        out = Path(self.tmp.name) / "targets.csv"
        self.assertEqual(write_uia_targets(self.conn, out), 1)
        self.assertIn("T1", out.read_text(encoding="utf-8-sig"))


if __name__ == "__main__":
    unittest.main()
