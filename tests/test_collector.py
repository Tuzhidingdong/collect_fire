from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".agents/skills/collect-fire/scripts/wechat_title_views_collector.py"
FIXTURES = ROOT / "tests/fixtures"

spec = importlib.util.spec_from_file_location("collect_fire_collector", SCRIPT)
collector = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(collector)


class CollectorTests(unittest.TestCase):
    def test_article_key_from_url(self):
        key = collector.article_key_from_url(
            "https://mp.weixin.qq.com/s?__biz=MzFakeBiz123&mid=123456789&idx=2&sn=fake"
        )
        self.assertEqual(key, ("MzFakeBiz123", "123456789", "2"))

    def test_extract_metrics_from_fixture_har(self):
        metrics = collector.extract_metrics_from_har(FIXTURES / "sample_capture.har")
        self.assertEqual(metrics[("MzFakeBiz123", "123456789", "1")]["views"], "4321")
        self.assertEqual(
            metrics[("MzFakeBiz123", "123456789", "1")]["view_status"],
            "captured_getappmsgext",
        )

    def test_merge_har_matches_only_same_article(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.csv"
            collector.merge_har(
                FIXTURES / "sample_articles.csv",
                FIXTURES / "sample_capture.har",
                out,
            )
            rows = collector.read_csv(out)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["views"], "4321")
        self.assertEqual(rows[0]["view_status"], "captured_getappmsgext")
        self.assertEqual(rows[1]["views"], "")
        self.assertEqual(rows[1]["view_status"], "not_collected")

    def test_decode_js_string_preserves_chinese(self):
        self.assertEqual(collector.decode_js_string("'材料科学'"), "材料科学")


if __name__ == "__main__":
    unittest.main()
