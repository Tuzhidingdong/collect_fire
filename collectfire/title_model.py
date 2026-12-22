"""Interpretable, account-relative title scoring with a dependency-light Ridge baseline.

The model deliberately uses only title text at inference time. Account identity,
article URLs, article IDs, publication outcomes, and metric counters are never
features. Optional LightGBM / scikit-learn estimators are used only for offline
comparison; scoring remains a portable JSON-serialized Ridge model.
"""
from __future__ import annotations

import json
import math
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

MODEL_VERSION = 1
DEFAULT_FOLDS = 5
MIN_ACCOUNT_SAMPLES = 3
MIN_ELAPSED_HOURS = 24.0
MAX_NGRAM_FEATURES = 600
RIDGE_ALPHA = 2.0
RIDGE_ITERATIONS = 45

STRUCTURAL_LABELS = {
    "shape:title_length": "标题长度",
    "shape:colon_count": "冒号数量",
    "shape:separator_count": "竖线/分隔符数量",
    "shape:question_count": "问号数量",
    "shape:exclamation_count": "感叹号数量",
    "shape:book_title_marks": "书名号数量",
    "shape:bracket_count": "括号数量",
    "shape:digit_count": "数字数量",
    "shape:has_percent": "包含百分比",
    "shape:has_multiplier": "包含倍数表达",
    "shape:journal_endorsement": "顶刊背书词",
    "shape:pain_point_words": "痛点词",
    "shape:tutorial_words": "教程/方法词",
    "shape:practical_words": "干货/清单词",
}

_JOURNAL_RE = re.compile(
    r"(?i)(?<![a-z])(?:nature|science|am|jacs|angew|pnas|es\s*&\s*t)(?![a-z])"
    r"|advanced materials|angewandte chemie|environmental science\s*&\s*technology"
)
_MULTIPLIER_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:倍|x|×)", re.IGNORECASE)
_PERCENT_RE = re.compile(r"\d+(?:\.\d+)?\s*[%％]")
_PAIN_WORDS = ("痛点", "瓶颈", "难点", "困境", "误区", "失败", "挑战", "问题", "避坑")
_TUTORIAL_WORDS = ("教程", "指南", "入门", "如何", "怎么", "步骤", "解析", "攻略", "实操", "原理")
_PRACTICAL_WORDS = ("干货", "总结", "合集", "清单", "速查", "必看", "收藏", "经验", "盘点")


def _timestamp_key(value: str | None) -> tuple[int, float | str]:
    text = str(value or "").strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return (0, parsed.timestamp())
    except (TypeError, ValueError, OverflowError):
        return (1, text)


def _char_ngrams(title: str) -> Counter[str]:
    text = re.sub(r"\s+", "", str(title or "").casefold())
    counts: Counter[str] = Counter()
    for width in (2, 3, 4):
        if len(text) < width:
            continue
        for index in range(len(text) - width + 1):
            counts[f"ngram:{width}:{text[index:index + width]}"] += 1
    return counts


def structural_features(title: str) -> dict[str, float]:
    """Return bounded, human-readable structural features for one title."""
    value = str(title or "").strip()
    return {
        "shape:title_length": min(len(value), 200) / 100.0,
        "shape:colon_count": min(value.count(":") + value.count("："), 4) / 4.0,
        "shape:separator_count": min(len(re.findall(r"[|｜丨•·—–/／]", value)), 4) / 4.0,
        "shape:question_count": min(value.count("?") + value.count("？"), 3) / 3.0,
        "shape:exclamation_count": min(value.count("!") + value.count("！"), 3) / 3.0,
        "shape:book_title_marks": min(value.count("《") + value.count("》"), 4) / 4.0,
        "shape:bracket_count": min(len(re.findall(r"[()（）\[\]【】{}〈〉]", value)), 6) / 6.0,
        "shape:digit_count": min(len(re.findall(r"\d", value)), 12) / 12.0,
        "shape:has_percent": float(bool(_PERCENT_RE.search(value))),
        "shape:has_multiplier": float(bool(_MULTIPLIER_RE.search(value))),
        "shape:journal_endorsement": float(bool(_JOURNAL_RE.search(value))),
        "shape:pain_point_words": float(any(word in value for word in _PAIN_WORDS)),
        "shape:tutorial_words": float(any(word in value for word in _TUTORIAL_WORDS)),
        "shape:practical_words": float(any(word in value for word in _PRACTICAL_WORDS)),
    }


def _latest_article_metrics(conn) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Return article metadata and metrics from each article's latest capture batch."""
    rows = conn.execute(
        """
        SELECT a.article_id, a.account, a.title, a.category,
               m.observation_id, m.captured_at, m.elapsed_hours,
               m.metric, m.value, m.availability_status
        FROM articles AS a
        JOIN metrics AS m ON m.article_id = a.article_id
        ORDER BY m.observation_id DESC
        """
    ).fetchall()

    articles: dict[str, dict[str, Any]] = {}
    latest: dict[str, tuple[tuple[int, float | str], dict[str, Any]]] = {}
    for raw in rows:
        row = dict(raw)
        article_id = str(row["article_id"])
        key = _timestamp_key(row.get("captured_at"))
        current = latest.get(article_id)
        if current is None or key > current[0]:
            metrics: dict[str, Any] = {}
            latest[article_id] = (key, metrics)
            articles[article_id] = {
                "article_id": article_id,
                "account": str(row.get("account") or "").strip(),
                "title": str(row.get("title") or "").strip(),
                "category": str(row.get("category") or "").strip(),
            }
        elif key < current[0]:
            continue
        metrics = latest[article_id][1]
        # Rows are ordered newest observation_id first; keep the newest
        # row for a metric when multiple collection sources share a timestamp.
        metrics.setdefault(str(row.get("metric")), row)
    return articles, {article_id: item[1] for article_id, item in latest.items()}


def build_training_dataset(conn) -> dict[str, Any]:
    """Build account-relative samples from the latest per-article capture batch.

    Censored 10万+ counters are counted separately, never converted to 100000
    or mixed into regression. Unknown-age rows are conservatively excluded
    because their stability cannot be established.
    """
    articles, metric_rows = _latest_article_metrics(conn)
    counters = {
        "latest_articles": len(articles),
        "excluded_missing_views": 0,
        "censored_views": 0,
        "excluded_unstable_age": 0,
        "excluded_unknown_age": 0,
        "excluded_invalid_views": 0,
        "excluded_accounts_below_minimum": 0,
    }
    eligible: list[dict[str, Any]] = []

    for article_id, article in articles.items():
        values = metric_rows.get(article_id, {})
        views_row = values.get("views")
        if views_row is None:
            counters["excluded_missing_views"] += 1
            continue
        availability = str(views_row.get("availability_status") or "")
        if availability == "censored":
            counters["censored_views"] += 1
            continue
        if availability != "captured" or views_row.get("value") is None:
            counters["excluded_missing_views"] += 1
            continue

        try:
            views = int(views_row["value"])
        except (TypeError, ValueError):
            counters["excluded_invalid_views"] += 1
            continue
        if views < 0:
            counters["excluded_invalid_views"] += 1
            continue

        elapsed = views_row.get("elapsed_hours")
        if elapsed is None:
            counters["excluded_unknown_age"] += 1
            continue
        try:
            elapsed = float(elapsed)
        except (TypeError, ValueError):
            counters["excluded_unknown_age"] += 1
            continue
        if elapsed < MIN_ELAPSED_HOURS:
            counters["excluded_unstable_age"] += 1
            continue

        likes_row = values.get("likes")
        likes = None
        if (
            likes_row
            and likes_row.get("availability_status") == "captured"
            and likes_row.get("value") is not None
        ):
            try:
                likes = max(0, int(likes_row["value"]))
            except (TypeError, ValueError):
                likes = None

        eligible.append({
            **article,
            "views": views,
            "likes": likes,
            "like_rate": (likes / max(views, 1)) if likes is not None else None,
            "elapsed_hours": elapsed,
            "captured_at": str(views_row.get("captured_at") or ""),
            "log_views": math.log1p(views),
        })

    by_account: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in eligible:
        if record["account"]:
            by_account[record["account"]].append(record)

    records: list[dict[str, Any]] = []
    baseline_accounts = 0
    for account, items in sorted(by_account.items()):
        if len(items) < MIN_ACCOUNT_SAMPLES:
            counters["excluded_accounts_below_minimum"] += len(items)
            continue
        baseline_accounts += 1
        median_log_views = float(statistics.median(item["log_views"] for item in items))
        for item in items:
            record = dict(item)
            record["median_log_views"] = median_log_views
            record["relative_lift"] = record["log_views"] - median_log_views
            records.append(record)

    counters["eligible_before_account_baseline"] = len(eligible)
    counters["baseline_accounts"] = baseline_accounts
    counters["training_samples"] = len(records)
    return {"records": records, "stats": counters}


def group_kfold_splits(records: Sequence[dict[str, Any]], n_splits: int = DEFAULT_FOLDS):
    """GroupKFold-equivalent splits: an account is wholly in one test fold.

    Groups are greedily assigned by descending group size to the currently
    smallest fold, matching GroupKFold's sample-count balancing objective.
    """
    if n_splits < 2:
        raise ValueError("n_splits must be at least 2")
    groups: dict[str, list[int]] = defaultdict(list)
    for index, record in enumerate(records):
        account = str(record.get("account") or "").strip()
        if not account:
            raise ValueError(f"sample at index {index} has no account group")
        groups[account].append(index)
    if len(groups) < n_splits:
        raise ValueError(
            f"5-fold account GroupKFold requires at least {n_splits} accounts; found {len(groups)}"
        )

    fold_groups: list[list[str]] = [[] for _ in range(n_splits)]
    fold_sizes = [0] * n_splits
    ordered_groups = sorted(groups, key=lambda account: (-len(groups[account]), account.casefold()))
    for account in ordered_groups:
        target = min(range(n_splits), key=lambda fold: (fold_sizes[fold], fold))
        fold_groups[target].append(account)
        fold_sizes[target] += len(groups[account])

    all_indices = set(range(len(records)))
    for test_accounts in fold_groups:
        test_set = set(test_accounts)
        test_indices = sorted(index for account in test_set for index in groups[account])
        train_indices = sorted(all_indices.difference(test_indices))
        train_accounts = {str(records[index]["account"]) for index in train_indices}
        if train_accounts.intersection(test_set):
            raise AssertionError("account leakage detected in GroupKFold split")
        yield train_indices, test_indices


def _fit_vectorizer(titles: Sequence[str], max_features: int = MAX_NGRAM_FEATURES) -> dict[str, Any]:
    document_frequency: Counter[str] = Counter()
    for title in titles:
        document_frequency.update(set(_char_ngrams(title)))
    selected = sorted(
        document_frequency,
        key=lambda token: (-document_frequency[token], token),
    )[:max_features]
    idf = {
        token: math.log((1.0 + len(titles)) / (1.0 + document_frequency[token])) + 1.0
        for token in selected
    }
    return {
        "feature_names": list(STRUCTURAL_LABELS) + selected,
        "ngram_idf": idf,
        "max_features": int(max_features),
    }


def _transform_titles(titles: Sequence[str], vectorizer: dict[str, Any]) -> list[dict[int, float]]:
    feature_names = vectorizer["feature_names"]
    index_of = {name: index for index, name in enumerate(feature_names)}
    idf = vectorizer.get("ngram_idf", {})
    matrices: list[dict[int, float]] = []
    for title in titles:
        row: dict[int, float] = {}
        for name, value in structural_features(title).items():
            row[index_of[name]] = float(value)
        counts = _char_ngrams(title)
        weighted = {
            index_of[token]: (1.0 + math.log(count)) * float(idf[token])
            for token, count in counts.items()
            if token in index_of and token in idf
        }
        norm = math.sqrt(sum(value * value for value in weighted.values())) or 1.0
        for index, value in weighted.items():
            row[index] = value / norm
        matrices.append(row)
    return matrices


def _fit_ridge(
    matrix: Sequence[dict[int, float]],
    targets: Sequence[float],
    *,
    alpha: float = RIDGE_ALPHA,
    iterations: int = RIDGE_ITERATIONS,
) -> dict[str, Any]:
    if not matrix or len(matrix) != len(targets):
        raise ValueError("Ridge training requires aligned, non-empty rows and targets")
    feature_count = max((max(row.keys(), default=-1) for row in matrix), default=-1) + 1
    count = len(matrix)
    intercept = float(sum(targets) / count)
    prediction = [intercept] * count
    weights = [0.0] * feature_count
    columns: list[list[tuple[int, float]]] = [[] for _ in range(feature_count)]
    for row_index, row in enumerate(matrix):
        for feature_index, value in row.items():
            if value:
                columns[feature_index].append((row_index, float(value)))

    for _ in range(iterations):
        for feature_index, entries in enumerate(columns):
            if not entries:
                continue
            old_weight = weights[feature_index]
            denominator = alpha + sum(value * value for _, value in entries)
            numerator = sum(
                value * (float(targets[row_index]) - prediction[row_index] + value * old_weight)
                for row_index, value in entries
            )
            new_weight = numerator / denominator
            delta = new_weight - old_weight
            if delta:
                weights[feature_index] = new_weight
                for row_index, value in entries:
                    prediction[row_index] += delta * value
        bias_delta = sum(float(targets[i]) - prediction[i] for i in range(count)) / count
        intercept += bias_delta
        if bias_delta:
            for index in range(count):
                prediction[index] += bias_delta

    return {"intercept": intercept, "coefficients": weights, "alpha": alpha}


def _predict_ridge(matrix: Sequence[dict[int, float]], model: dict[str, Any]) -> list[float]:
    coefficients = model["coefficients"]
    intercept = float(model["intercept"])
    predictions = []
    for row in matrix:
        predictions.append(
            intercept + sum(value * coefficients[index] for index, value in row.items()
                            if index < len(coefficients))
        )
    return predictions


def _rank(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda index: values[index])
    ranks = [0.0] * len(values)
    start = 0
    while start < len(order):
        end = start + 1
        while end < len(order) and values[order[end]] == values[order[start]]:
            end += 1
        average_rank = (start + 1 + end) / 2.0
        for position in range(start, end):
            ranks[order[position]] = average_rank
        start = end
    return ranks


def _pearson(left: Sequence[float], right: Sequence[float]) -> float | None:
    if len(left) != len(right) or len(left) < 2:
        return None
    mean_left = sum(left) / len(left)
    mean_right = sum(right) / len(right)
    dx = [value - mean_left for value in left]
    dy = [value - mean_right for value in right]
    denom = math.sqrt(sum(value * value for value in dx) * sum(value * value for value in dy))
    if denom == 0:
        return None
    return sum(a * b for a, b in zip(dx, dy)) / denom


def spearman_rho(actual: Sequence[float], predicted: Sequence[float]) -> float | None:
    if len(actual) != len(predicted) or len(actual) < 2:
        return None
    return _pearson(_rank(actual), _rank(predicted))


def evaluate_predictions(records: Sequence[dict[str, Any]], predictions: Sequence[float]) -> dict[str, Any]:
    if len(records) != len(predictions):
        raise ValueError("predictions must align with records")
    overall = spearman_rho(
        [float(record["relative_lift"]) for record in records],
        [float(value) for value in predictions],
    )
    by_account: dict[str, list[int]] = defaultdict(list)
    for index, record in enumerate(records):
        by_account[str(record["account"])].append(index)

    account_rhos = []
    pairwise_correct = 0.0
    pairwise_total = 0
    for account_indices in by_account.values():
        actual = [float(records[i]["relative_lift"]) for i in account_indices]
        predicted = [float(predictions[i]) for i in account_indices]
        rho = spearman_rho(actual, predicted)
        if rho is not None:
            account_rhos.append(rho)

        for left_pos in range(len(account_indices)):
            left_index = account_indices[left_pos]
            for right_pos in range(left_pos + 1, len(account_indices)):
                right_index = account_indices[right_pos]
                left_views = int(records[left_index]["views"])
                right_views = int(records[right_index]["views"])
                if left_views == right_views:
                    continue
                high_index, low_index = (
                    (left_index, right_index) if left_views > right_views
                    else (right_index, left_index)
                )
                low_views = int(records[low_index]["views"])
                high_views = int(records[high_index]["views"])
                # A zero-read denominator has no meaningful multiplicative ratio.
                if low_views <= 0 or high_views < low_views * 1.5:
                    continue
                pairwise_total += 1
                delta = float(predictions[high_index]) - float(predictions[low_index])
                pairwise_correct += 1.0 if delta > 1e-12 else (0.5 if abs(delta) <= 1e-12 else 0.0)

    return {
        "overall_spearman_rho": round(overall, 6) if overall is not None else None,
        "mean_within_account_spearman_rho": (
            round(sum(account_rhos) / len(account_rhos), 6) if account_rhos else None
        ),
        "within_account_pairwise_accuracy": (
            round(pairwise_correct / pairwise_total, 6) if pairwise_total else None
        ),
        "pairwise_comparisons": pairwise_total,
        "accounts_with_spearman": len(account_rhos),
        "samples": len(records),
    }


def _optional_booster():
    try:
        from lightgbm import LGBMRegressor  # type: ignore
        return "LightGBM", LGBMRegressor, {
            "n_estimators": 60, "num_leaves": 7, "max_depth": 3,
            "learning_rate": 0.05, "verbosity": -1, "random_state": 42,
        }
    except ImportError:
        pass
    try:
        from sklearn.ensemble import GradientBoostingRegressor  # type: ignore
        return "GradientBoostingRegressor", GradientBoostingRegressor, {
            "n_estimators": 60, "max_depth": 2, "learning_rate": 0.05,
            "max_features": 0.6, "random_state": 42,
        }
    except ImportError:
        return None


def _dense(matrix: Sequence[dict[int, float]], feature_count: int) -> list[list[float]]:
    return [
        [float(row.get(index, 0.0)) for index in range(feature_count)]
        for row in matrix
    ]


def _metrics_round(metrics: dict[str, Any]) -> dict[str, Any]:
    return {
        key: (round(value, 6) if isinstance(value, float) else value)
        for key, value in metrics.items()
    }


def _feature_weight_rows(feature_names: Sequence[str], coefficients: Sequence[float], limit: int = 12):
    rows = [
        {"feature": name, "label": STRUCTURAL_LABELS.get(name, name), "weight": float(coefficients[index])}
        for index, name in enumerate(feature_names)
        if index < len(coefficients)
    ]
    rows.sort(key=lambda item: item["weight"], reverse=True)
    return {
        "positive": [
            {**item, "weight": round(item["weight"], 6)}
            for item in rows if item["weight"] > 0
        ][:limit],
        "negative": [
            {**item, "weight": round(item["weight"], 6)}
            for item in reversed(rows) if item["weight"] < 0
        ][:limit],
    }


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def train_title_model(conn, out_dir: str | Path) -> dict[str, Any]:
    """Train/evaluate a five-fold account-grouped title model and persist JSON artifacts."""
    dataset = build_training_dataset(conn)
    records = dataset["records"]
    accounts = {str(record["account"]) for record in records}
    if len(accounts) < DEFAULT_FOLDS:
        raise ValueError(
            f"need at least {DEFAULT_FOLDS} accounts with >= {MIN_ACCOUNT_SAMPLES} stable samples; "
            f"found {len(accounts)}"
        )

    splits = list(group_kfold_splits(records, DEFAULT_FOLDS))
    booster_spec = _optional_booster()
    cv_predictions: dict[str, list[float | None]] = {
        "Ridge": [None] * len(records),
    }
    booster_error = None
    if booster_spec:
        cv_predictions[booster_spec[0]] = [None] * len(records)

    titles = [str(record["title"]) for record in records]
    targets = [float(record["relative_lift"]) for record in records]

    for train_indices, test_indices in splits:
        train_titles = [titles[index] for index in train_indices]
        test_titles = [titles[index] for index in test_indices]
        vectorizer = _fit_vectorizer(train_titles)
        train_matrix = _transform_titles(train_titles, vectorizer)
        test_matrix = _transform_titles(test_titles, vectorizer)
        ridge = _fit_ridge(train_matrix, [targets[index] for index in train_indices])
        fold_predictions = _predict_ridge(test_matrix, ridge)
        for index, prediction in zip(test_indices, fold_predictions):
            cv_predictions["Ridge"][index] = prediction

        if booster_spec and booster_error is None:
            name, estimator_class, estimator_kwargs = booster_spec
            try:
                estimator = estimator_class(**estimator_kwargs)
                feature_count = len(vectorizer["feature_names"])
                estimator.fit(
                    _dense(train_matrix, feature_count),
                    [targets[index] for index in train_indices],
                )
                booster_predictions = estimator.predict(_dense(test_matrix, feature_count))
                for index, prediction in zip(test_indices, booster_predictions):
                    cv_predictions[name][index] = float(prediction)
            except Exception as exc:  # optional comparison must not block the portable model
                booster_error = f"{type(exc).__name__}: {exc}"
                cv_predictions.pop(name, None)

    model_metrics = {}
    for model_name, predictions in cv_predictions.items():
        if any(value is None for value in predictions):
            continue
        model_metrics[model_name] = _metrics_round(
            evaluate_predictions(records, [float(value) for value in predictions])
        )

    final_vectorizer = _fit_vectorizer(titles)
    final_matrix = _transform_titles(titles, final_vectorizer)
    final_ridge = _fit_ridge(final_matrix, targets)
    feature_weights = _feature_weight_rows(
        final_vectorizer["feature_names"], final_ridge["coefficients"]
    )

    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    model_payload = {
        "model_version": MODEL_VERSION,
        "model_name": "Ridge",
        "alpha": RIDGE_ALPHA,
        "intercept": final_ridge["intercept"],
        "coefficients": final_ridge["coefficients"],
        "feature_names": final_vectorizer["feature_names"],
        "ngram_idf": final_vectorizer["ngram_idf"],
        "training_samples": len(records),
        "training_accounts": len(accounts),
        "feature_source": "title_structure_plus_char_ngram_tfidf",
    }
    examples: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        category = str(record.get("category") or "").strip() or "未分类"
        examples[category].append({
            "title": str(record["title"]),
            "relative_lift": round(float(record["relative_lift"]), 6),
            "views": int(record["views"]),
            "like_rate": (
                round(float(record["like_rate"]), 6)
                if record.get("like_rate") is not None else None
            ),
        })
    example_payload = {
        category: sorted(items, key=lambda item: item["relative_lift"], reverse=True)[:100]
        for category, items in sorted(examples.items())
    }

    metrics_payload = {
        "model_version": MODEL_VERSION,
        "cross_validation": {
            "strategy": "GroupKFold",
            "n_splits": DEFAULT_FOLDS,
            "group": "account",
            "distinct_accounts": len(accounts),
            "models": model_metrics,
            "booster": (
                booster_spec[0] if booster_spec and booster_error is None
                else "Ridge-only fallback"
            ),
            "booster_error": booster_error,
        },
        "dataset": dataset["stats"],
        "feature_weights": feature_weights,
        "scoring_model": "Ridge",
        "examples_by_category": {key: len(value) for key, value in example_payload.items()},
    }

    _write_json(target_dir / "title_model.json", model_payload)
    _write_json(target_dir / "metrics.json", metrics_payload)
    _write_json(target_dir / "examples.json", example_payload)
    return {
        "status": "completed",
        "model_dir": str(target_dir),
        "samples": len(records),
        "accounts": len(accounts),
        "cv": metrics_payload["cross_validation"],
        "dataset": dataset["stats"],
        "files": ["title_model.json", "metrics.json", "examples.json"],
    }


def load_title_model(model_dir: str | Path) -> dict[str, Any]:
    path = Path(model_dir) / "title_model.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("model_version") != MODEL_VERSION:
        raise ValueError(f"unsupported title model version: {payload.get('model_version')}")
    required = ("feature_names", "ngram_idf", "coefficients", "intercept")
    if any(key not in payload for key in required):
        raise ValueError("title model file is incomplete")
    return payload


def _feature_display(name: str) -> str:
    if name in STRUCTURAL_LABELS:
        return STRUCTURAL_LABELS[name]
    parts = name.split(":", 2)
    if len(parts) == 3:
        return f"字符片段“{parts[2]}”"
    return name


def score_titles(
    model_dir: str | Path,
    candidates: Sequence[str],
    *,
    slot: str = "",
    category: str = "",
) -> dict[str, Any]:
    model = load_title_model(model_dir)
    vectorizer = {
        "feature_names": model["feature_names"],
        "ngram_idf": model["ngram_idf"],
    }
    titles = [str(title) for title in candidates]
    matrix = _transform_titles(titles, vectorizer)
    ridge = {"intercept": model["intercept"], "coefficients": model["coefficients"]}
    predictions = _predict_ridge(matrix, ridge)
    ranked = []
    for title, row, prediction in zip(titles, matrix, predictions):
        contributions = [
            (index, value * float(model["coefficients"][index]))
            for index, value in row.items()
            if index < len(model["coefficients"]) and value
        ]
        contributions.sort(key=lambda item: abs(item[1]), reverse=True)
        explanations = [
            {
                "feature": _feature_display(model["feature_names"][index]),
                "contribution": round(contribution, 6),
                "direction": "positive" if contribution > 0 else "negative",
            }
            for index, contribution in contributions[:8]
        ]
        ranked.append({
            "title": title,
            "predicted_relative_lift": round(float(prediction), 6),
            "explanations": explanations,
        })
    ranked.sort(key=lambda item: item["predicted_relative_lift"], reverse=True)
    return {
        "status": "completed",
        "slot": slot,
        "category": category,
        "model": model["model_name"],
        "candidates": ranked,
    }


def retrieve_examples(
    model_dir: str | Path,
    *,
    category: str,
    top_k: int = 8,
) -> dict[str, Any]:
    if top_k < 1:
        raise ValueError("top_k must be >= 1")
    path = Path(model_dir) / "examples.json"
    examples_by_category = json.loads(path.read_text(encoding="utf-8"))
    examples = examples_by_category.get(category, [])
    return {
        "status": "completed",
        "category": category,
        "count": min(top_k, len(examples)),
        "examples": examples[:top_k],
    }
