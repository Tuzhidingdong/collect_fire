from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectfire import db  # noqa: E402
from collectfire.models import (  # noqa: E402
    ArticleRecord,
    Availability,
    MetricReading,
    ObservationBatch,
)
from collectfire.title_model import (  # noqa: E402
    build_training_dataset,
    group_kfold_splits,
)


CLI_PATH = ROOT / ".agents" / "skills" / "collect-fire" / "scripts" / "collectfire_cli.py"
SPEC = importlib.util.spec_from_file_location("collectfire_title_model_cli", CLI_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"cannot load CLI module from {CLI_PATH}")
CLI = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLI)


class TitleDatasetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "training.sqlite3")
        db.init_schema(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _article(self, article_id, account, title, *, category="催化"):
        db.upsert_article(self.conn, ArticleRecord(
            article_id=article_id,
            account=account,
            title=title,
            category=category,
        ))

    def _capture(self, article_id, captured_at, elapsed, views=None, *, availability="captured", likes=None):
        readings = []
        if availability == "censored":
            readings.append(MetricReading(
                "views", Availability.CENSORED, display_value="10万+", source="uia",
            ))
        elif views is not None:
            readings.append(MetricReading(
                "views", Availability.CAPTURED, value=views, source="uia",
            ))
        if likes is not None:
            readings.append(MetricReading(
                "likes", Availability.CAPTURED, value=likes, source="uia",
            ))
        db.record_observation(self.conn, ObservationBatch(
            article_id=article_id,
            captured_at=captured_at,
            readings=readings,
            elapsed_hours=elapsed,
        ))

    def test_latest_capture_cleaning_account_median_and_like_rate(self):
        # A's three stable rows form an account baseline. The latest capture
        # replaces an older view count for a1; likes are taken from that batch.
        for article_id, title in (
            ("a1", "Nature：催化新进展"),
            ("a2", "高效催化的关键机制"),
            ("a3", "催化剂设计指南"),
        ):
            self._article(article_id, "Account A", title)
        self._capture("a1", "2026-12-01T00:00:00+08:00", 72, 999, likes=1)
        self._capture("a1", "2026-12-02T00:00:00+08:00", 96, 100, likes=10)
        self._capture("a2", "2026-12-02T00:00:00+08:00", 96, 200, likes=20)
        self._capture("a3", "2026-12-02T00:00:00+08:00", 96, 400)

        # These must not enter regression: too young, censored, or missing views.
        self._article("young", "Account A", "尚未稳定")
        self._capture("young", "2026-12-02T00:00:00+08:00", 23, 9999)
        self._article("censored", "Account A", "十万加文章")
        self._capture("censored", "2026-12-02T00:00:00+08:00", 96, availability="censored")
        self._article("missing", "Account A", "阅读数不可见")
        self._capture("missing", "2026-12-02T00:00:00+08:00", 96, likes=3)

        # An account with fewer than three stable rows has no reliable median baseline.
        for index, views in enumerate((80, 160), start=1):
            article_id = f"sparse{index}"
            self._article(article_id, "Sparse account", f"稀疏账号标题{index}")
            self._capture(article_id, "2026-12-02T00:00:00+08:00", 96, views)

        result = build_training_dataset(self.conn)
        records = {row["article_id"]: row for row in result["records"]}
        stats = result["stats"]

        self.assertEqual(set(records), {"a1", "a2", "a3"})
        self.assertEqual(records["a1"]["views"], 100)
        self.assertAlmostEqual(records["a1"]["like_rate"], 0.10)
        self.assertIsNone(records["a3"]["like_rate"])
        expected_median = math.log1p(200)
        self.assertAlmostEqual(records["a2"]["median_log_views"], expected_median)
        self.assertAlmostEqual(records["a2"]["relative_lift"], 0.0)
        self.assertEqual(stats["censored_views"], 1)
        self.assertEqual(stats["excluded_unstable_age"], 1)
        self.assertEqual(stats["excluded_missing_views"], 1)
        self.assertEqual(stats["excluded_accounts_below_minimum"], 2)
        self.assertEqual(stats["training_samples"], 3)


class GroupKFoldLeakageTests(unittest.TestCase):
    def test_five_folds_keep_each_account_entirely_in_one_fold(self):
        records = [
            {"article_id": f"{account}-{index}", "account": account}
            for account in ("A", "B", "C", "D", "E", "F")
            for index in range(3)
        ]
        folds = list(group_kfold_splits(records, n_splits=5))
        self.assertEqual(len(folds), 5)
        for train_indices, test_indices in folds:
            train_accounts = {records[index]["account"] for index in train_indices}
            test_accounts = {records[index]["account"] for index in test_indices}
            self.assertTrue(train_indices)
            self.assertTrue(test_indices)
            self.assertFalse(train_accounts.intersection(test_accounts))

    def test_requires_at_least_five_independent_accounts(self):
        records = [
            {"account": account, "article_id": str(index)}
            for index, account in enumerate(("A", "B", "C", "D"))
        ]
        with self.assertRaisesRegex(ValueError, "at least 5 accounts"):
            list(group_kfold_splits(records, n_splits=5))


class TitleModelCliJsonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db_path = root / "collectfire.sqlite3"
        self.model_dir = root / "models" / "title_v1"
        self.conn = db.connect(self.db_path)
        db.init_schema(self.conn)

        samples = {
            "催化账号A": [100, 210, 360],
            "催化账号B": [160, 300, 700],
            "催化账号C": [70, 120, 500],
            "催化账号D": [280, 450, 1000],
            "催化账号E": [90, 250, 820],
        }
        title_parts = (
            "Nature催化机制：关键发现",
            "如何优化催化剂？三步指南",
            "催化反应效率提升2倍！",
        )
        article_no = 0
        for account_index, (account, views_list) in enumerate(samples.items()):
            for index, views in enumerate(views_list):
                article_no += 1
                article_id = f"cli-{article_no}"
                title = f"{title_parts[index]}（案例{account_index + 1}-{index + 1}）"
                db.upsert_article(self.conn, ArticleRecord(
                    article_id=article_id,
                    account=account,
                    title=title,
                    category="催化",
                ))
                db.record_observation(self.conn, ObservationBatch(
                    article_id=article_id,
                    captured_at=f"2026-12-{10 + index:02d}T12:00:00+08:00",
                    elapsed_hours=72.0 + index * 24,
                    readings=[
                        MetricReading("views", Availability.CAPTURED, value=views, source="uia"),
                        MetricReading("likes", Availability.CAPTURED, value=max(1, views // 20), source="uia"),
                    ],
                ))
        self.conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _run_json(self, argv):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            exit_code = CLI.main(argv)
        raw = stdout.getvalue().strip()
        self.assertTrue(raw, "CLI command must emit one JSON payload")
        return exit_code, json.loads(raw)

    def test_train_score_and_retrieve_commands_emit_json_contracts(self):
        exit_code, trained = self._run_json([
            "train-title-model",
            "--db", str(self.db_path),
            "--out-dir", str(self.model_dir),
        ])
        self.assertEqual(exit_code, 0, trained)
        self.assertEqual(trained["status"], "completed")
        self.assertEqual(trained["cv"]["strategy"], "GroupKFold")
        self.assertEqual(trained["cv"]["n_splits"], 5)
        self.assertIn("Ridge", trained["cv"]["models"])
        for filename in ("title_model.json", "metrics.json", "examples.json"):
            self.assertTrue((self.model_dir / filename).is_file())

        exit_code, scored = self._run_json([
            "score-titles",
            "--model-dir", str(self.model_dir),
            "--slot", "slot1",
            "--category", "催化",
            "--candidate", "催化剂设计：Nature最新研究",
            "--candidate", "如何提升催化活性？实操指南",
        ])
        self.assertEqual(exit_code, 0, scored)
        self.assertEqual(scored["status"], "completed")
        self.assertEqual(scored["slot"], "slot1")
        self.assertEqual(len(scored["candidates"]), 2)
        self.assertGreaterEqual(
            scored["candidates"][0]["predicted_relative_lift"],
            scored["candidates"][1]["predicted_relative_lift"],
        )
        self.assertIn("explanations", scored["candidates"][0])

        exit_code, examples = self._run_json([
            "retrieve-examples",
            "--model-dir", str(self.model_dir),
            "--category", "催化",
            "--top-k", "2",
        ])
        self.assertEqual(exit_code, 0, examples)
        self.assertEqual(examples["status"], "completed")
        self.assertEqual(examples["category"], "催化")
        self.assertEqual(examples["count"], 2)
        self.assertTrue(all("title" in row and "relative_lift" in row for row in examples["examples"]))
        self.assertTrue(all("account" not in row and "article_id" not in row for row in examples["examples"]))


if __name__ == "__main__":
    unittest.main()
