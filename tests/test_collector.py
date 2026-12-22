from __future__ import annotations

import datetime as dt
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

    def test_parse_sogou_results_current_dom(self):
        rows = collector.parse_sogou_results(
            (FIXTURES / "sogou_results.html").read_text(encoding="utf-8")
        )
        self.assertEqual(len(rows), 2)
        first = rows[0]
        self.assertEqual(first["account"], "芯的未来")
        self.assertEqual(first["title"], "钠离子电池丨硬碳负极的指标地图")
        self.assertEqual(first["publish_time"], "2026-10-08")
        self.assertIn("mp.weixin.qq.com", first["article_url"])
        self.assertEqual(first["source"], collector.SEARCH_SOURCE)
        self.assertEqual(first["views"], "")
        self.assertEqual(first["view_status"], "not_collected")
        self.assertEqual(rows[1]["account"], "电化学与电催化")

    def test_parse_sogou_results_dedupes_signed_url_variants(self):
        rows = collector.parse_sogou_results(
            (FIXTURES / "sogou_results.html").read_text(encoding="utf-8")
        )
        titles = [row["title"] for row in rows]
        self.assertEqual(titles.count("钠离子电池丨硬碳负极的指标地图"), 1)

    def test_detect_sogou_gate(self):
        self.assertIsNotNone(
            collector.detect_sogou_gate("请登录后继续查看内容", "https://www.sogou.com/iweixin")
        )
        self.assertIsNotNone(
            collector.detect_sogou_gate(
                "此验证码用于确认这些请求是您的正常行为",
                "https://www.sogou.com/captcha/?m=1",
            )
        )
        self.assertIsNone(
            collector.detect_sogou_gate("以下内容来自 微信公众号", "https://www.sogou.com/iweixin?query=x")
        )

    def test_whitelist_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.csv"
            path.write_text(
                "account,domain,aliases\n芯的未来,电池,\nDFT茶水间,计算材料,DFT;茶水间\n",
                encoding="utf-8",
            )
            whitelist = collector.load_whitelist(path)
        self.assertTrue(collector.account_allowed("芯的未来", whitelist))
        self.assertTrue(collector.account_allowed(" DFT茶水间 ", whitelist))
        self.assertTrue(collector.account_allowed("茶水间", whitelist))
        self.assertFalse(collector.account_allowed("某图书馆", whitelist))
        self.assertTrue(collector.account_allowed("某图书馆", set()))

    def test_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = {"version": 1, "completed": ["search:电化学"], "seen_keys": ["a|b|"]}
            collector.save_state(path, state)
            self.assertEqual(collector.load_state(path), state)

    def test_parse_album_items_and_date_inference(self):
        rows = collector.parse_album_items(
            (FIXTURES / "album_page.html").read_text(encoding="utf-8"),
            "DFT茶水间",
            today=dt.date(2026, 12, 18),
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["title"], "纳米限域效应和孔结构有什么关系？")
        self.assertEqual(rows[0]["publish_time"], "2026-11-17")
        self.assertEqual(rows[0]["account"], "DFT茶水间")
        self.assertEqual(rows[0]["source"], collector.ALBUM_SOURCE)
        self.assertIn("album_date_raw=11/17", rows[0]["digest"])

    def test_normalize_article_url_preserves_query_parameters(self):
        raw = "http://mp.weixin.qq.com/s?src=11&timestamp=1797587768&ver=7156&signature=abc"
        self.assertEqual(collector.normalize_article_url(raw), raw)
        self.assertEqual(
            collector.normalize_article_url("https://mp.weixin.qq.com/s?a=1&amp;b=2"),
            "https://mp.weixin.qq.com/s?a=1&b=2",
        )

    def test_csv_roundtrip_and_dedupe(self):
        row = collector.make_row(
            account="芯的未来",
            title="硬碳负极",
            article_url="https://mp.weixin.qq.com/s?__biz=B&mid=1&idx=1",
            publish_time="2026-10-08",
            source=collector.SEARCH_SOURCE,
        )
        duplicate = dict(row, article_url=row["article_url"] + "&new=1")
        rows = collector.dedupe_rows([row, duplicate])
        self.assertEqual(len(rows), 1)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.csv"
            collector.write_csv(path, rows)
            loaded = collector.read_csv(path)
        self.assertEqual(loaded[0]["account"], "芯的未来")
        self.assertEqual(loaded[0]["views"], "")


if __name__ == "__main__":
    unittest.main()
