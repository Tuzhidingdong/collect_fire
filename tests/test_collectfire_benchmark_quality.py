from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collectfire.benchmark import ArticleTiming, percentile, summarize_timings  # noqa: E402
from collectfire.quality import (  # noqa: E402
    assert_no_leakage,
    elapsed_bucket,
    group_split,
    stratified_sample,
    views_bucket,
)


class BenchmarkStatsTests(unittest.TestCase):
    def test_percentile_nearest_rank(self):
        values = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
        self.assertEqual(percentile(values, 50), 5.0)
        self.assertEqual(percentile(values, 90), 9.0)
        self.assertIsNone(percentile([], 90))

    def test_summary_success_rate_and_stage_split(self):
        timings = [
            ArticleTiming(1, "A", "T1", "u1", total_s=10.0, discovery_s=1.0,
                          content_open_s=2.0, content_read_s=3.0, content_status="captured",
                          views_status="captured", views_s=4.0),
            ArticleTiming(2, "A", "T2", "u2", total_s=20.0, discovery_s=1.0,
                          content_open_s=2.0, content_read_s=3.0, content_status="captured",
                          views_status="blocked_no_wechat_article_window"),
            ArticleTiming(3, "A", "T3", "u3", total_s=30.0, discovery_s=1.0,
                          content_open_s=2.0, content_read_s=3.0, content_status="blocked",
                          views_status="blocked_no_wechat_article_window"),
        ]
        summary = summarize_timings(timings)
        self.assertAlmostEqual(summary["success_rate_content"], 0.6667)
        self.assertEqual(summary["views_captured"], 1)
        self.assertEqual(summary["views_blocked"], 2)
        self.assertAlmostEqual(summary["total_s"]["mean"], 20.0)
        self.assertEqual(summary["total_s"]["median"], 20.0)
        self.assertEqual(summary["stages"]["views_s"]["n"], 1)
        self.assertIsNotNone(summary["measured_stages_without_views_s"]["projection_100"])


class QualityTests(unittest.TestCase):
    def test_views_bucket_never_coerces_unknown_to_zero(self):
        self.assertEqual(views_bucket(None), "unknown")
        self.assertEqual(views_bucket(0), "low")
        self.assertEqual(views_bucket(500), "low")
        self.assertEqual(views_bucket(5000), "medium")
        self.assertEqual(views_bucket(50000), "high")

    def test_elapsed_bucket(self):
        self.assertEqual(elapsed_bucket(0), "0-24h")
        self.assertEqual(elapsed_bucket(25), "24-48h")
        self.assertEqual(elapsed_bucket(None), "unknown")

    def test_stratified_sample_covers_each_stratum(self):
        records = []
        for account in ("A", "B"):
            for category in ("x", "y"):
                for bucket in ("low", "high"):
                    records.append({"article_id": f"{account}{category}{bucket}",
                                    "account": account, "category": category,
                                    "views_bucket": bucket})
        sampled = stratified_sample(records, per_stratum=1, seed=7)
        self.assertEqual(len(sampled), 8)
        self.assertEqual(len({r["article_id"] for r in sampled}), 8)

    def test_group_split_has_no_account_or_article_leakage(self):
        account_of = {f"a{i}": ("A" if i < 5 else "B") for i in range(10)}
        split = group_split(account_of, test_ratio=0.5, seed=1)
        assert_no_leakage(split["train"], split["test"], account_of)

    def test_assert_no_leakage_detects_shared_account(self):
        with self.assertRaises(ValueError):
            assert_no_leakage({"a1"}, {"a2"}, {"a1": "A", "a2": "A"})


if __name__ == "__main__":
    unittest.main()
