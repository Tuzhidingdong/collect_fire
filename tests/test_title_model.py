from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import math
import sys
import tempfile
import types
from unittest.mock import patch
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
from collectfire import title_model as title_model_module  # noqa: E402
from collectfire.title_model import (  # noqa: E402
    _account_pairwise_accuracies,
    _char_ngrams,
    _eligible_pair_indices,
    _fit_pairwise,
    _fit_vectorizer,
    _load_embedding_encoder,
    _pairwise_differences,
    _select_ridge_alpha,
    _transform_titles,
    build_training_dataset,
    evaluate_predictions,
    group_kfold_splits,
    score_titles,
    structural_features,
    train_title_model,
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
        self.assertIn("Pairwise", trained["cv"]["models"])
        self.assertTrue(trained["dataset"]["slot_aware"])
        metrics_payload = json.loads((self.model_dir / "metrics.json").read_text(encoding="utf-8"))
        self.assertIn("ready_for_integration", metrics_payload)
        pairwise_metrics = metrics_payload["cross_validation"]["models"]["Pairwise"]
        self.assertEqual(
            pairwise_metrics["within_account_pairwise_accuracy_ci_95"]["iterations"],
            1000,
        )
        self.assertIn("lower", pairwise_metrics["within_account_pairwise_accuracy_ci_95"])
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
        self.assertEqual(scored["scoring_scope"], "global_fallback")
        self.assertEqual(scored["slot"], "slot1")
        self.assertEqual(scored["slot_scoring_policy"], "views_lift")
        self.assertEqual(len(scored["candidates"]), 2)
        self.assertIn("slot_adjusted_score", scored["candidates"][0])
        self.assertIn("predicted_like_rate", scored["candidates"][0])
        self.assertGreaterEqual(
            scored["candidates"][0]["slot_adjusted_score"],
            scored["candidates"][1]["slot_adjusted_score"],
        )
        self.assertIn("explanations", scored["candidates"][0])

        exit_code, secondary = self._run_json([
            "score-titles",
            "--model-dir", str(self.model_dir),
            "--slot", "slot2",
            "--candidate", "电池材料的关键催化机制",
        ])
        self.assertEqual(exit_code, 0, secondary)
        self.assertEqual(secondary["slot_scoring_policy"], "views_lift")
        self.assertEqual(
            secondary["candidates"][0]["slot_adjusted_score"],
            secondary["candidates"][0]["predicted_relative_lift"],
        )
        self.assertIn("slot_adjusted_score", secondary["candidates"][0])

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



class SlotAwareTitleDatasetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "slot-training.sqlite3")
        db.init_schema(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _add_sample(self, article_id, account, slot_type, views):
        db.upsert_article(self.conn, ArticleRecord(
            article_id=article_id,
            account=account,
            title=f"{slot_type} 槽位催化标题 {article_id}",
            category="催化",
            slot_type=slot_type,
        ))
        db.record_observation(self.conn, ObservationBatch(
            article_id=article_id,
            captured_at="2026-12-20T12:00:00+08:00",
            elapsed_hours=72.0,
            readings=[
                MetricReading("views", Availability.CAPTURED, value=views, source="uia"),
            ],
        ))

    def test_slot_baseline_preferred_and_sparse_slot_falls_back_to_account(self):
        for index, views in enumerate((100, 200, 400), start=1):
            self._add_sample(f"headline-{index}", "Account A", "headline", views)
        for index, views in enumerate((800, 1000), start=1):
            self._add_sample(f"secondary-{index}", "Account A", "secondary", views)
        for index, views in enumerate((50, 80), start=1):
            self._add_sample(f"sparse-{index}", "Sparse Account", "single", views)

        result = build_training_dataset(self.conn)
        records = {row["article_id"]: row for row in result["records"]}

        self.assertEqual(set(records), {
            "headline-1", "headline-2", "headline-3", "secondary-1", "secondary-2",
        })
        self.assertAlmostEqual(records["headline-2"]["median_log_views"], math.log1p(200))
        self.assertEqual(records["headline-2"]["baseline_scope"], "account_slot")
        self.assertAlmostEqual(records["secondary-1"]["median_log_views"], math.log1p(400))
        self.assertEqual(records["secondary-1"]["baseline_scope"], "account")
        self.assertIsInstance(records["secondary-1"]["slot_type"], str)
        self.assertTrue(math.isfinite(records["secondary-1"]["z_score"]))
        self.assertEqual(result["stats"]["slot_baseline_groups"], 1)
        self.assertEqual(result["stats"]["account_fallback_groups"], 1)
        self.assertEqual(result["stats"]["excluded_accounts_below_minimum"], 2)

    def test_disabling_slot_aware_uses_account_baseline_for_each_slot(self):
        for index, views in enumerate((100, 200, 400), start=1):
            self._add_sample(f"headline-{index}", "Account A", "headline", views)
        for index, views in enumerate((800, 1000), start=1):
            self._add_sample(f"secondary-{index}", "Account A", "secondary", views)

        result = build_training_dataset(self.conn, slot_aware=False)
        records = {row["article_id"]: row for row in result["records"]}
        self.assertAlmostEqual(records["headline-2"]["median_log_views"], math.log1p(400))
        self.assertEqual(records["headline-2"]["baseline_scope"], "account")
        self.assertEqual(result["stats"]["slot_aware"], False)

    def test_structural_vector_is_fixed_and_short_ascii_ngrams_are_removed(self):
        features = structural_features("Nature：催化提升2倍？")
        self.assertEqual(len(features), 14)
        ngrams = _char_ngrams("Nature 2x 催化")
        self.assertNotIn("ngram:2:na", ngrams)
        self.assertNotIn("ngram:2:2x", ngrams)
        self.assertTrue(any("催化" in token for token in ngrams))


class TitleModelCliOptionTests(unittest.TestCase):
    def test_train_parser_defaults_to_slot_aware_and_accepts_local_embedding_model(self):
        default_args = CLI.build_parser().parse_args(["train-title-model"])
        self.assertTrue(default_args.slot_aware)
        self.assertIsNone(default_args.embedding_model)

        configured = CLI.build_parser().parse_args([
            "train-title-model",
            "--no-slot-aware",
            "--embedding-model",
            "BAAI/bge-small-zh-v1.5",
        ])
        self.assertFalse(configured.slot_aware)
        self.assertEqual(configured.embedding_model, "BAAI/bge-small-zh-v1.5")



class SameSlotPairwiseIsolationTests(unittest.TestCase):
    def test_pairs_never_cross_slot_and_unknown_slots_are_excluded(self):
        records = [
            {"account": "A", "slot_type": "headline", "views": 100},
            {"account": "A", "slot_type": "headline", "views": 200},
            {"account": "A", "slot_type": "secondary", "views": 400},
            {"account": "A", "slot_type": "secondary", "views": 800},
            {"account": "B", "slot_type": "", "views": 100},
            {"account": "B", "slot_type": "unknown", "views": 300},
            {"account": "C", "slot_type": "single", "views": 100},
            {"account": "C", "slot_type": "headline", "views": 500},
        ]
        matrix = [{index: 1.0} for index in range(len(records))]
        self.assertEqual(len(_pairwise_differences(matrix, records, slot_aware=True)), 2)
        accuracy, total = _account_pairwise_accuracies(
            records, [0.0, 1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 1.0],
            slot_aware=True,
        )
        self.assertEqual(total, 2)
        self.assertEqual(accuracy, {"A": 1.0})

    def test_metrics_split_same_slot_pairs_by_slot_type(self):
        records = [
            {"account": "A", "slot_type": "headline", "views": 100, "relative_lift": -1.0},
            {"account": "A", "slot_type": "headline", "views": 200, "relative_lift": 1.0},
            {"account": "A", "slot_type": "secondary", "views": 100, "relative_lift": -1.0},
            {"account": "A", "slot_type": "secondary", "views": 150, "relative_lift": 1.0},
            {"account": "B", "slot_type": "single", "views": 100, "relative_lift": -1.0},
            {"account": "B", "slot_type": "single", "views": 200, "relative_lift": 1.0},
            {"account": "B", "slot_type": "unknown", "views": 50, "relative_lift": -1.0},
            {"account": "B", "slot_type": "", "views": 500, "relative_lift": 1.0},
        ]
        metrics = evaluate_predictions(
            records, [0.0, 1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 10.0],
            bootstrap_iterations=20,
        )
        self.assertEqual(metrics["same_slot_pairwise_comparisons"], 3)
        self.assertEqual(metrics["slot_pairwise_accuracy"]["headline"]["comparisons"], 1)
        self.assertEqual(metrics["slot_pairwise_accuracy"]["secondary"]["comparisons"], 1)
        self.assertEqual(metrics["slot_pairwise_accuracy"]["single"]["comparisons"], 1)
        self.assertEqual(metrics["within_account_pairwise_accuracy"], 1.0)

    def test_slot_aware_false_keeps_legacy_account_pairing(self):
        records = [
            {"account": "A", "slot_type": "headline", "views": 100},
            {"account": "A", "slot_type": "secondary", "views": 300},
        ]
        pairs = _pairwise_differences([{0: 1.0}, {0: 3.0}], records, slot_aware=False)
        self.assertEqual(len(pairs), 1)


class EmbeddingRepresentationTests(unittest.TestCase):
    def test_embedding_uses_14_structural_and_unit_normalized_semantic_dimensions(self):
        titles = ["电池材料催化机制", "高效储能结构设计"]
        embeddings = [[3.0, 4.0] + [0.0] * 510, [0.0, 1.0] + [0.0] * 510]
        vectorizer = _fit_vectorizer(titles, embedding_dimensions=512, include_ngrams=False)
        self.assertEqual(len(vectorizer["feature_names"]), 14 + 512)
        self.assertFalse(any(name.startswith("ngram:") for name in vectorizer["feature_names"]))
        matrix = _transform_titles(titles, vectorizer, embeddings)
        self.assertAlmostEqual(matrix[0][14], 0.6)
        self.assertAlmostEqual(matrix[0][15], 0.8)
        self.assertAlmostEqual(
            math.sqrt(sum(matrix[0][index] ** 2 for index in range(14, 526))),
            1.0,
        )

    def test_ridge_alpha_is_selected_from_regularization_candidates(self):
        records = [
            {"account": account, "slot_type": "headline"}
            for account in ("A", "B", "C", "D")
            for _ in range(2)
        ]
        matrix = [{0: float(i), 1: float(i % 3)} for i in range(len(records))]
        targets = [float(i % 5) for i in range(len(records))]
        self.assertIn(_select_ridge_alpha(matrix, targets, records), (10.0, 100.0, 1000.0, 10000.0))

    def test_missing_modules_json_builds_explicit_cls_pooling(self):
        class FakeTransformer:
            def __init__(self, model_path):
                self.model_path = model_path
            def get_word_embedding_dimension(self):
                return 768

        class FakePooling:
            def __init__(self, dimension, **kwargs):
                self.dimension = dimension
                self.kwargs = kwargs

        fake_package = types.ModuleType("sentence_transformers")
        fake_package.models = types.SimpleNamespace(
            Transformer=FakeTransformer,
            Pooling=FakePooling,
        )
        fake_package.SentenceTransformer = lambda modules=None: types.SimpleNamespace(modules=modules)

        with tempfile.TemporaryDirectory() as model_dir:
            with patch.dict(sys.modules, {"sentence_transformers": fake_package}):
                encoder, model_name, error = _load_embedding_encoder(model_dir)
        self.assertIsNone(error)
        self.assertEqual(model_name, model_dir)
        self.assertEqual(len(encoder.modules), 2)
        self.assertTrue(encoder.modules[1].kwargs["pooling_mode_cls_token"])
        self.assertFalse(encoder.modules[1].kwargs["pooling_mode_mean_tokens"])





class VectorizedPairwiseTrainingTests(unittest.TestCase):
    def _samples(self):
        records = [
            {"account": "A", "slot_type": "headline", "views": 100},
            {"account": "A", "slot_type": "headline", "views": 250},
            {"account": "A", "slot_type": "headline", "views": 700},
            {"account": "B", "slot_type": "secondary", "views": 80},
            {"account": "B", "slot_type": "secondary", "views": 240},
            {"account": "B", "slot_type": "secondary", "views": 600},
        ]
        matrix = [
            {0: float(index) / 3.0, 1: float(index % 2), 2: float(index * index) / 10.0}
            for index in range(len(records))
        ]
        return matrix, records

    def test_numpy_vectorized_and_python_pairwise_solvers_match(self):
        if title_model_module._np is None:
            self.skipTest("NumPy is not installed")
        numpy_module = title_model_module._np
        matrix, records = self._samples()
        with patch.object(title_model_module, "_np", None):
            python_model = _fit_pairwise(
                matrix, records, iterations=35, max_pairs_per_group=None,
            )
        with patch.object(title_model_module, "_np", numpy_module):
            numpy_model = _fit_pairwise(
                matrix, records, iterations=35, max_pairs_per_group=None,
            )
        self.assertEqual(numpy_model["solver"], "numpy_vectorized")
        self.assertEqual(python_model["training_pairs"], numpy_model["training_pairs"])
        for expected, actual in zip(
            python_model["coefficients"], numpy_model["coefficients"],
        ):
            self.assertAlmostEqual(expected, actual, places=8)

    def test_pair_cap_is_per_group_and_sampling_is_deterministic(self):
        records = [
            {"account": "large", "slot_type": "single", "views": 2 ** index}
            for index in range(9)
        ]
        sampled_a = list(_eligible_pair_indices(
            records, max_pairs_per_group=7, seed=123,
        ))
        sampled_b = list(_eligible_pair_indices(
            records, max_pairs_per_group=7, seed=123,
        ))
        all_pairs = list(_eligible_pair_indices(records, max_pairs_per_group=None))
        self.assertEqual(sampled_a, sampled_b)
        self.assertEqual(len(sampled_a), 7)
        self.assertEqual(len(all_pairs), 36)
        self.assertEqual(
            _fit_pairwise(
                [{0: float(index)} for index in range(9)],
                records,
                iterations=2,
                max_pairs_per_group=7,
                seed=123,
            )["training_pairs"],
            7,
        )


class SecondaryRetentionDatasetTests(unittest.TestCase):
    def test_publish_date_retention_target_and_feature_non_leakage(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            conn = db.connect(Path(temp_dir) / "retention.sqlite3")
            db.init_schema(conn)
            try:
                for account_index in range(5):
                    account = f"retention-account-{account_index}"
                    articles = (
                        ("headline", "headline", "2026-12-20", 1000 + account_index * 100),
                        ("same-day-secondary", "secondary", "2026-12-20", 200 + account_index * 20),
                        ("cross-day-secondary", "secondary", "2026-12-21", 300 + account_index * 30),
                    )
                    for article_id, slot, publish_day, views in articles:
                        db.upsert_article(conn, ArticleRecord(
                            article_id=f"{account}-{article_id}",
                            account=account,
                            title=f"{slot} 标题样本 {account_index} {article_id}",
                            category="催化",
                            publish_time=publish_day,
                            slot_type=slot,
                        ))
                        db.record_observation(conn, ObservationBatch(
                            article_id=f"{account}-{article_id}",
                            captured_at="2026-12-25T12:00:00+08:00",
                            elapsed_hours=96.0,
                            readings=[
                                MetricReading(
                                    "views", Availability.CAPTURED,
                                    value=views, source="uia",
                                ),
                            ],
                        ))

                records = build_training_dataset(conn)["records"]
                by_id = {row["article_id"]: row for row in records}
                same_day = by_id["retention-account-0-same-day-secondary"]
                cross_day = by_id["retention-account-0-cross-day-secondary"]
                self.assertEqual(same_day["publish_time"], "2026-12-20")
                self.assertAlmostEqual(
                    same_day["secondary_retention_lift"],
                    math.log1p(200) - math.log1p(1000),
                )
                self.assertEqual(same_day["secondary_day_group"], "same_day")
                self.assertIsNone(cross_day["secondary_retention_lift"])
                self.assertEqual(cross_day["secondary_day_group"], "cross_day")

                vectorizer = _fit_vectorizer([row["title"] for row in records])
                self.assertFalse(any(
                    "retention" in name or "publish_time" in name
                    for name in vectorizer["feature_names"]
                ))
                transformed = _transform_titles([same_day["title"]], vectorizer)
                self.assertTrue(transformed)
                self.assertNotIn("secondary_retention_lift", vectorizer["feature_names"])
            finally:
                conn.close()


class PerSlotModelRoutingTests(unittest.TestCase):
    def test_per_slot_models_are_saved_and_slot_aliases_route_independently(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            db_path = root / "per-slot.sqlite3"
            model_dir = root / "models"
            conn = db.connect(db_path)
            db.init_schema(conn)
            try:
                for account_index in range(5):
                    account = f"slot-account-{account_index}"
                    samples = (
                        ("headline-day1", "headline", "2026-12-10", 100 * (account_index + 1)),
                        ("secondary-day1", "secondary", "2026-12-10", 40 * (account_index + 1)),
                        ("headline-day2", "headline", "2026-12-11", 250 * (account_index + 1)),
                        ("secondary-day2", "secondary", "2026-12-11", 90 * (account_index + 1)),
                        ("single-day1", "single", "2026-12-12", 30 * (account_index + 1)),
                        ("single-day2", "single", "2026-12-13", 110 * (account_index + 1)),
                    )
                    for suffix, slot, publish_day, views in samples:
                        article_id = f"{account}-{suffix}"
                        db.upsert_article(conn, ArticleRecord(
                            article_id=article_id,
                            account=account,
                            title=f"{slot} 催化标题设计 {account_index} {suffix}",
                            category="催化",
                            publish_time=publish_day,
                            slot_type=slot,
                        ))
                        db.record_observation(conn, ObservationBatch(
                            article_id=article_id,
                            captured_at="2026-12-25T12:00:00+08:00",
                            elapsed_hours=120.0,
                            readings=[
                                MetricReading(
                                    "views", Availability.CAPTURED,
                                    value=views, source="uia",
                                ),
                                MetricReading(
                                    "likes", Availability.CAPTURED,
                                    value=max(1, views // 20), source="uia",
                                ),
                            ],
                        ))

                trained = train_title_model(conn, model_dir)
                self.assertEqual(trained["status"], "completed")
            finally:
                conn.close()

            model_payload = json.loads(
                (model_dir / "title_model.json").read_text(encoding="utf-8")
            )
            metrics_payload = json.loads(
                (model_dir / "metrics.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                set(model_payload["per_slot_models"]),
                {"headline", "secondary", "single"},
            )
            self.assertEqual(
                set(metrics_payload["per_slot_cv"]),
                {"headline", "secondary", "single"},
            )
            self.assertEqual(
                model_payload["per_slot_models"]["secondary"]["training_target"],
                "secondary_retention_lift",
            )
            for slot in ("headline", "secondary", "single"):
                slot_metrics = metrics_payload["per_slot_cv"][slot]
                self.assertIn("same_slot_pairwise_mean", slot_metrics)
                self.assertIn("same_slot_pairwise_ci_95", slot_metrics)
                self.assertIn("same_account_spearman_rho", slot_metrics)
                self.assertIn("ready_for_integration", slot_metrics)

            routed = score_titles(
                model_dir,
                ["催化剂结构设计：关键机制"],
                slot="slot2",
            )
            self.assertEqual(routed["scoring_scope"], "per_slot:secondary")
            headline = score_titles(
                model_dir, ["催化剂结构设计：关键机制"], slot="headline",
            )
            self.assertEqual(headline["scoring_scope"], "per_slot:headline")
            single = score_titles(
                model_dir, ["催化剂结构设计：关键机制"], slot="single",
            )
            self.assertEqual(single["scoring_scope"], "per_slot:single")
            fallback = score_titles(
                model_dir, ["催化剂结构设计：关键机制"], slot="slot9",
            )
            self.assertEqual(fallback["scoring_scope"], "global_fallback")


if __name__ == "__main__":
    unittest.main()
