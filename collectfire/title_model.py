"""Slot-aware, account-relative title ranking with portable Ridge and Pairwise models."""
from __future__ import annotations

import json
import math
import random
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

try:
    import numpy as _np  # type: ignore
except Exception:  # NumPy is an optional acceleration only.
    _np = None

MODEL_VERSION = 3
DEFAULT_FOLDS = 5
MIN_ACCOUNT_SAMPLES = 3
MIN_ELAPSED_HOURS = 24.0
MAX_NGRAM_FEATURES = 600
RIDGE_ALPHA = 100.0
RIDGE_ALPHAS = (10.0, 100.0, 1000.0, 10000.0)
RIDGE_SELECTION_ITERATIONS = 30
RIDGE_ITERATIONS = 55
PAIRWISE_ALPHA = 0.08
PAIRWISE_ITERATIONS = 120
PAIRWISE_MAX_PAIRS_PER_GROUP = 200
PAIRWISE_SAMPLE_SEED = 42
BOOTSTRAP_ITERATIONS = 1000
INTEGRATION_PAIRWISE_THRESHOLD = 0.58
INTEGRATION_CI_LOWER_THRESHOLD = 0.50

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
    """Character n-grams without short, ASCII-only fragments such as 'na' or '2x'."""
    text = re.sub(r"\s+", "", str(title or "").casefold())
    counts: Counter[str] = Counter()
    for width in (2, 3, 4):
        if len(text) < width:
            continue
        for index in range(len(text) - width + 1):
            gram = text[index:index + width]
            if gram.isascii() and len(gram) <= 4:
                continue
            counts[f"ngram:{width}:{gram}"] += 1
    return counts


def structural_features(title: str) -> dict[str, float]:
    """Return the fixed 14-dimensional, bounded structural feature vector."""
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
    """Read metadata and only the latest observation batch for each article."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(articles)").fetchall()}
    slot_expr = "a.slot_type" if "slot_type" in columns else "'' AS slot_type"
    position_expr = "a.slot_position" if "slot_position" in columns else "NULL AS slot_position"
    publish_expr = "a.publish_time" if "publish_time" in columns else "'' AS publish_time"
    rows = conn.execute(
        f"""
        SELECT a.article_id, a.account, a.title, a.category,
               {slot_expr}, {position_expr}, {publish_expr},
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
                "slot_type": str(row.get("slot_type") or "").strip(),
                "slot_position": row.get("slot_position"),
                "publish_time": str(row.get("publish_time") or "").strip(),
            }
        elif key < current[0]:
            continue
        metrics = latest[article_id][1]
        metrics.setdefault(str(row.get("metric")), row)
    return articles, {article_id: item[1] for article_id, item in latest.items()}


def build_training_dataset(conn, *, slot_aware: bool = True) -> dict[str, Any]:
    """Build latest, stable account-relative samples with slot-aware baseline fallback.

    Slot groups with at least three rows get their own median. Sparse slots borrow
    the account-wide median; accounts with fewer than three stable rows are omitted.
    Censored counters, missing views, and observations younger than 24 hours stay
    outside the training target.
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
        "excluded_sparse_slot_without_account_baseline": 0,
        "slot_baseline_groups": 0,
        "account_fallback_groups": 0,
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

    # A secondary article published on a day with one or more headline articles
    # is measured against that account's same-day headline median.  The target is
    # metadata only: it is never passed to the title feature transformer.
    headlines_by_account_day: dict[tuple[str, str], list[int]] = defaultdict(list)
    for item in eligible:
        if str(item.get("slot_type") or "").strip().casefold() != "headline":
            continue
        publish_day = str(item.get("publish_time") or "")[:10]
        if publish_day:
            headlines_by_account_day[(str(item["account"]), publish_day)].append(int(item["views"]))
    for item in eligible:
        if str(item.get("slot_type") or "").strip().casefold() != "secondary":
            item["same_day_headline_median_views"] = None
            item["secondary_retention_lift"] = None
            item["secondary_day_group"] = ""
            continue
        publish_day = str(item.get("publish_time") or "")[:10]
        same_day_headlines = headlines_by_account_day.get((str(item["account"]), publish_day), [])
        if publish_day and same_day_headlines:
            headline_median = float(statistics.median(same_day_headlines))
            item["same_day_headline_median_views"] = headline_median
            item["secondary_retention_lift"] = (
                math.log1p(int(item["views"])) - math.log1p(headline_median)
            )
            item["secondary_day_group"] = "same_day"
        else:
            item["same_day_headline_median_views"] = None
            item["secondary_retention_lift"] = None
            item["secondary_day_group"] = "cross_day"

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
        account_median = float(statistics.median(item["log_views"] for item in items))
        account_mean = statistics.fmean(item["log_views"] for item in items)
        account_scale = statistics.pstdev(item["log_views"] for item in items) or 1.0
        by_slot: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in items:
            by_slot[item["slot_type"] or "unknown"].append(item)

        for slot_key, slot_items in sorted(by_slot.items()):
            use_slot_baseline = bool(slot_aware and len(slot_items) >= MIN_ACCOUNT_SAMPLES)
            if use_slot_baseline:
                baseline_items = slot_items
                baseline_scope = "account_slot"
                counters["slot_baseline_groups"] += 1
            else:
                baseline_items = items
                baseline_scope = "account"
                counters["account_fallback_groups"] += 1

            if len(baseline_items) < MIN_ACCOUNT_SAMPLES:
                counters["excluded_sparse_slot_without_account_baseline"] += len(slot_items)
                continue
            median_log_views = float(statistics.median(item["log_views"] for item in baseline_items))
            scale = statistics.pstdev(item["log_views"] for item in baseline_items) or account_scale or 1.0
            # Keep the median as the relative-lift centre while using spread for z-score.
            for item in slot_items:
                record = dict(item)
                record["median_log_views"] = median_log_views
                record["relative_lift"] = record["log_views"] - median_log_views
                record["z_score"] = (record["log_views"] - median_log_views) / scale
                record["baseline_scope"] = baseline_scope
                record["baseline_sample_count"] = len(baseline_items)
                records.append(record)

    counters["eligible_before_account_baseline"] = len(eligible)
    counters["baseline_accounts"] = baseline_accounts
    counters["slot_aware"] = bool(slot_aware)
    counters["training_samples"] = len(records)
    counters["distinct_slot_types"] = len({row["slot_type"] or "unknown" for row in records})
    return {"records": records, "stats": counters}


def group_kfold_splits(records: Sequence[dict[str, Any]], n_splits: int = DEFAULT_FOLDS):
    """GroupKFold-equivalent splits: every account appears in only one test fold."""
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


def _fit_vectorizer(
    titles: Sequence[str],
    max_features: int = MAX_NGRAM_FEATURES,
    *,
    embedding_dimensions: int = 0,
    include_ngrams: bool = True,
    include_structural: bool = True,
) -> dict[str, Any]:
    structural_rows = [structural_features(title) for title in titles] if include_structural else []
    structural_mean: dict[str, float] = {}
    structural_scale: dict[str, float] = {}
    for name in STRUCTURAL_LABELS if include_structural else ():
        values = [float(row[name]) for row in structural_rows]
        structural_mean[name] = statistics.fmean(values) if values else 0.0
        structural_scale[name] = statistics.pstdev(values) if len(values) > 1 else 1.0
        if structural_scale[name] < 1e-8:
            structural_scale[name] = 1.0

    document_frequency: Counter[str] = Counter()
    if include_ngrams:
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
    embedding_names = [
        f"embedding:{index:04d}"
        for index in range(max(0, int(embedding_dimensions)))
    ]
    return {
        "feature_names": (
            (list(STRUCTURAL_LABELS) if include_structural else []) + selected + embedding_names
        ),
        "ngram_idf": idf,
        "max_features": int(max_features),
        "structural_mean": structural_mean,
        "structural_scale": structural_scale,
        "include_ngrams": bool(include_ngrams),
        "include_structural": bool(include_structural),
    }


def _transform_titles(
    titles: Sequence[str],
    vectorizer: dict[str, Any],
    embeddings: Sequence[Sequence[float]] | None = None,
) -> list[dict[int, float]]:
    feature_names = vectorizer["feature_names"]
    index_of = {name: index for index, name in enumerate(feature_names)}
    idf = vectorizer.get("ngram_idf", {})
    structural_mean = vectorizer.get("structural_mean", {})
    structural_scale = vectorizer.get("structural_scale", {})
    embedding_start = next(
        (index for index, name in enumerate(feature_names) if name.startswith("embedding:")),
        len(feature_names),
    )
    matrices: list[dict[int, float]] = []
    for row_number, title in enumerate(titles):
        row: dict[int, float] = {}
        for name, value in structural_features(title).items():
            if name not in index_of:
                continue
            mean = float(structural_mean.get(name, 0.0))
            scale = float(structural_scale.get(name, 1.0)) or 1.0
            row[index_of[name]] = max(-4.0, min(4.0, (float(value) - mean) / scale))
        counts = _char_ngrams(title) if idf else {}
        weighted = {
            index_of[token]: (1.0 + math.log(count)) * float(idf[token])
            for token, count in counts.items()
            if token in index_of and token in idf
        }
        norm = math.sqrt(sum(value * value for value in weighted.values())) or 1.0
        for index, value in weighted.items():
            row[index] = value / norm

        if embeddings is not None and row_number < len(embeddings):
            vector = [float(value) for value in embeddings[row_number]]
            vector_norm = math.sqrt(sum(value * value for value in vector))
            if vector_norm > 0.0:
                for offset, value in enumerate(vector):
                    index = embedding_start + offset
                    if index < len(feature_names) and math.isfinite(value):
                        row[index] = value / vector_norm
        matrices.append(row)
    return matrices


def _load_embedding_encoder(model_name: str | None):
    """Load cached local sentence-transformers weights, using explicit CLS pooling if modules.json is absent."""
    requested = str(model_name or "").strip()
    if not requested:
        return None, None, None
    try:
        from sentence_transformers import SentenceTransformer, models  # type: ignore
    except Exception as exc:
        return None, None, f"sentence-transformers unavailable: {type(exc).__name__}: {exc}"

    local_path = Path(requested).expanduser()
    if local_path.is_dir():
        resolved = str(local_path)
    else:
        try:
            from huggingface_hub import snapshot_download  # type: ignore
            resolved = snapshot_download(repo_id=requested, local_files_only=True)
        except Exception as exc:
            return None, None, f"embedding model not cached/offline: {type(exc).__name__}: {exc}"
    try:
        if (Path(resolved) / "modules.json").is_file():
            encoder = SentenceTransformer(resolved)
        else:
            transformer = models.Transformer(resolved)
            pooling = models.Pooling(
                transformer.get_word_embedding_dimension(),
                pooling_mode_cls_token=True,
                pooling_mode_mean_tokens=False,
            )
            encoder = SentenceTransformer(modules=[transformer, pooling])
        return encoder, requested, None
    except Exception as exc:
        return None, None, f"embedding model load failed: {type(exc).__name__}: {exc}"


def _encode_titles(encoder, titles: Sequence[str]) -> list[list[float]]:
    encoded = encoder.encode(
        list(titles),
        convert_to_numpy=True,
        normalize_embeddings=True,
        show_progress_bar=False,
    )
    vectors = encoded.tolist() if hasattr(encoded, "tolist") else encoded
    result = [[float(value) for value in vector] for vector in vectors]
    if result and any(len(row) != len(result[0]) for row in result):
        raise ValueError("embedding encoder returned inconsistent vector dimensions")
    return result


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

    # Prefer the exact closed-form solution when NumPy is available.  Centering
    # both X and y leaves the intercept unregularized, matching the objective
    # optimized by the portable coordinate-descent implementation below.
    if _np is not None and feature_count:
        try:
            dense = _np.zeros((count, feature_count), dtype=float)
            for row_index, row in enumerate(matrix):
                for feature_index, value in row.items():
                    dense[row_index, feature_index] = float(value)
            target_values = _np.asarray(targets, dtype=float)
            feature_means = dense.mean(axis=0)
            target_mean = float(target_values.mean())
            centered_features = dense - feature_means
            centered_targets = target_values - target_mean
            gram = centered_features.T @ centered_features
            gram.flat[::feature_count + 1] += float(alpha)
            right_hand_side = centered_features.T @ centered_targets
            solved = _np.linalg.solve(gram, right_hand_side)
            weights = [float(value) for value in solved.tolist()]
            intercept = target_mean - float(feature_means @ solved)
            return {"intercept": intercept, "coefficients": weights, "alpha": alpha}
        except Exception:
            # Missing/broken BLAS or a singular system must not make NumPy a
            # runtime requirement; use the same dependency-free solver below.
            pass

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


def _select_ridge_alpha(
    matrix: Sequence[dict[int, float]],
    targets: Sequence[float],
    records: Sequence[dict[str, Any]],
    *,
    candidates: Sequence[float] = RIDGE_ALPHAS,
) -> float:
    """Choose Ridge regularization by account-held-out validation inside the current fold."""
    if len(matrix) != len(targets) or len(records) != len(targets):
        raise ValueError("Ridge alpha selection requires aligned rows, targets, and records")
    accounts = sorted({
        str(record.get("account") or "").strip()
        for record in records
        if str(record.get("account") or "").strip()
    })
    if len(accounts) < 2:
        return float(max(candidates))

    # Keep each account wholly inside one validation fold while limiting the
    # inner search to at most three fits per alpha (rather than one per account).
    splits = list(group_kfold_splits(records, n_splits=min(3, len(accounts))))
    if not splits:
        return float(max(candidates))
    scored = []
    for alpha in candidates:
        account_losses = []
        for training, validation in splits:
            fitted = _fit_ridge(
                [matrix[i] for i in training],
                [float(targets[i]) for i in training],
                alpha=float(alpha),
                iterations=RIDGE_SELECTION_ITERATIONS,
            )
            predicted = _predict_ridge([matrix[i] for i in validation], fitted)
            losses_by_account: dict[str, list[float]] = defaultdict(list)
            for position, record_index in enumerate(validation):
                account = str(records[record_index].get("account") or "").strip()
                losses_by_account[account].append(
                    (predicted[position] - float(targets[record_index])) ** 2
                )
            # Preserve the prior macro-average: every account contributes one
            # mean squared error, independent of its number of validation rows.
            account_losses.extend(
                statistics.fmean(losses)
                for _, losses in sorted(losses_by_account.items())
            )
        scored.append((statistics.fmean(account_losses), float(alpha)))
    return min(scored, key=lambda item: (round(item[0], 12), -item[1]))[1]


def _predict_ridge(matrix: Sequence[dict[int, float]], model: dict[str, Any]) -> list[float]:
    coefficients = model["coefficients"]
    intercept = float(model.get("intercept", 0.0))
    return [
        intercept + sum(value * coefficients[index] for index, value in row.items()
                        if index < len(coefficients))
        for row in matrix
    ]


def _pairwise_group_indices(
    records: Sequence[dict[str, Any]],
    *,
    slot_aware: bool = True,
) -> dict[tuple[str, str], list[int]]:
    """Group comparisons by account and known slot, excluding unknown slot history."""
    groups: dict[tuple[str, str], list[int]] = defaultdict(list)
    for index, record in enumerate(records):
        account = str(record.get("account") or "").strip()
        if not account:
            continue
        slot = str(record.get("slot_type") or "").strip().casefold()
        if slot_aware and slot in {"", "unknown"}:
            continue
        groups[(account, slot if slot_aware else "")].append(index)
    return groups


def _eligible_pair_indices(
    records: Sequence[dict[str, Any]],
    *,
    slot_aware: bool = True,
    max_pairs_per_group: int | None = None,
    seed: int = PAIRWISE_SAMPLE_SEED,
):
    """Yield eligible within-account pairs, optionally using deterministic reservoir sampling.

    The cap is applied independently to each account/slot group.  Reservoir
    sampling bounds memory at the configured cap while retaining a uniform,
    reproducible sample without materializing every quadratic pair.
    """
    if max_pairs_per_group is not None and max_pairs_per_group < 0:
        raise ValueError("max_pairs_per_group must be >= 0 or None")

    for (account, slot), indices in _pairwise_group_indices(
        records, slot_aware=slot_aware,
    ).items():
        if max_pairs_per_group is None:
            selected = None
        else:
            selected = []
            rng = random.Random(f"{seed}:{account}:{slot}")
            eligible_seen = 0

        for left_pos, left_index in enumerate(indices):
            for right_index in indices[left_pos + 1:]:
                left_views = int(records[left_index].get("views") or 0)
                right_views = int(records[right_index].get("views") or 0)
                if left_views <= 0 or right_views <= 0 or left_views == right_views:
                    continue
                if max(left_views, right_views) < min(left_views, right_views) * 1.5:
                    continue
                high, low = (
                    (left_index, right_index) if left_views > right_views
                    else (right_index, left_index)
                )
                pair = (account, slot, high, low)
                if selected is None:
                    yield pair
                    continue
                eligible_seen += 1
                if len(selected) < max_pairs_per_group:
                    selected.append(pair)
                elif max_pairs_per_group:
                    replacement = rng.randrange(eligible_seen)
                    if replacement < max_pairs_per_group:
                        selected[replacement] = pair

        if selected:
            yield from sorted(selected, key=lambda item: (item[2], item[3]))


def _pairwise_differences(
    matrix: Sequence[dict[int, float]],
    records: Sequence[dict[str, Any]],
    *,
    slot_aware: bool = True,
    max_pairs_per_group: int | None = None,
    seed: int = PAIRWISE_SAMPLE_SEED,
) -> list[dict[int, float]]:
    pairs: list[dict[int, float]] = []
    for _, _, high, low in _eligible_pair_indices(
        records,
        slot_aware=slot_aware,
        max_pairs_per_group=max_pairs_per_group,
        seed=seed,
    ):
        high_row, low_row = matrix[high], matrix[low]
        diff: dict[int, float] = {}
        for feature_index in set(high_row).union(low_row):
            value = float(high_row.get(feature_index, 0.0)) - float(low_row.get(feature_index, 0.0))
            if value:
                diff[feature_index] = value
        if diff:
            pairs.append(diff)
    return pairs


def _fit_pairwise(
    matrix: Sequence[dict[int, float]],
    records: Sequence[dict[str, Any]],
    *,
    alpha: float = PAIRWISE_ALPHA,
    iterations: int = PAIRWISE_ITERATIONS,
    slot_aware: bool = True,
    max_pairs_per_group: int | None = PAIRWISE_MAX_PAIRS_PER_GROUP,
    seed: int = PAIRWISE_SAMPLE_SEED,
) -> dict[str, Any]:
    """Fit a pairwise logistic ranker using bounded, reproducible group samples."""
    pairs = _pairwise_differences(
        matrix,
        records,
        slot_aware=slot_aware,
        max_pairs_per_group=max_pairs_per_group,
        seed=seed,
    )
    feature_count = max((max(row.keys(), default=-1) for row in matrix), default=-1) + 1
    weights = [0.0] * feature_count
    if not pairs:
        return {
            "intercept": 0.0,
            "coefficients": weights,
            "alpha": alpha,
            "training_pairs": 0,
            "max_pairs_per_group": max_pairs_per_group,
        }
    pair_count = float(len(pairs))

    # The original objective is mean pairwise logistic loss plus the same
    # alpha-scaled L2 term, with the complete gradient divided by pair_count.
    # Keep clipping semantics identical at +/-30 to avoid exp overflow.
    if _np is not None:
        try:
            dense_pairs = _np.zeros((len(pairs), feature_count), dtype=float)
            for row_index, diff in enumerate(pairs):
                for feature_index, value in diff.items():
                    dense_pairs[row_index, feature_index] = float(value)
            vector_weights = _np.zeros(feature_count, dtype=float)
            for iteration in range(iterations):
                margins = dense_pairs @ vector_weights
                factors = _np.empty_like(margins)
                factors[margins > 30.0] = 0.0
                factors[margins < -30.0] = -1.0
                middle = (margins >= -30.0) & (margins <= 30.0)
                factors[middle] = -1.0 / (1.0 + _np.exp(margins[middle]))
                gradient = float(alpha) * vector_weights + factors @ dense_pairs
                step = 0.35 / math.sqrt(1.0 + iteration / 8.0)
                vector_weights -= step * gradient / pair_count
            weights = [float(value) for value in vector_weights.tolist()]
            return {
                "intercept": 0.0,
                "coefficients": weights,
                "alpha": alpha,
                "training_pairs": len(pairs),
                "max_pairs_per_group": max_pairs_per_group,
                "sampling_seed": seed,
                "solver": "numpy_vectorized",
            }
        except Exception:
            # Keep NumPy optional and preserve the portable reference solver.
            weights = [0.0] * feature_count

    for iteration in range(iterations):
        gradient = [alpha * value for value in weights]
        for diff in pairs:
            margin = sum(value * weights[index] for index, value in diff.items())
            if margin > 30.0:
                factor = 0.0
            elif margin < -30.0:
                factor = -1.0
            else:
                factor = -1.0 / (1.0 + math.exp(margin))
            for index, value in diff.items():
                gradient[index] += factor * value
        step = 0.35 / math.sqrt(1.0 + iteration / 8.0)
        for index in range(feature_count):
            weights[index] -= step * gradient[index] / pair_count
    return {
        "intercept": 0.0,
        "coefficients": weights,
        "alpha": alpha,
        "training_pairs": len(pairs),
        "max_pairs_per_group": max_pairs_per_group,
        "sampling_seed": seed,
        "solver": "python",
    }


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


def _account_pairwise_accuracies(
    records: Sequence[dict[str, Any]],
    predictions: Sequence[float],
    *,
    slot_aware: bool = True,
    target_key: str = "views",
    max_pairs_per_group: int | None = None,
) -> tuple[dict[str, float], int]:
    """Return account-balanced accuracy over eligible pairs ordered by target_key."""
    account_correct: dict[str, float] = defaultdict(float)
    account_compared: dict[str, int] = defaultdict(int)
    total = 0
    for account, _, first, second in _eligible_pair_indices(
        records,
        slot_aware=slot_aware,
        max_pairs_per_group=max_pairs_per_group,
    ):
        first_target = records[first].get(target_key)
        second_target = records[second].get(target_key)
        if first_target is None or second_target is None or float(first_target) == float(second_target):
            continue
        high, low = (first, second) if float(first_target) > float(second_target) else (second, first)
        delta = float(predictions[high]) - float(predictions[low])
        account_correct[account] += 1.0 if delta > 1e-12 else (0.5 if abs(delta) <= 1e-12 else 0.0)
        account_compared[account] += 1
        total += 1
    return {
        account: account_correct[account] / count
        for account, count in account_compared.items()
        if count
    }, total


def _slot_pairwise_metrics(
    records: Sequence[dict[str, Any]],
    predictions: Sequence[float],
    *,
    target_key: str = "views",
) -> dict[str, Any]:
    """Report same-slot pair counts and accuracy for the supported slot types."""
    result: dict[str, Any] = {}
    for slot in ("headline", "secondary", "single"):
        correct = 0.0
        comparisons = 0
        accounts: set[str] = set()
        for account, pair_slot, high, low in _eligible_pair_indices(records, slot_aware=True):
            if pair_slot != slot:
                continue
            left_target = records[high].get(target_key)
            right_target = records[low].get(target_key)
            if left_target is None or right_target is None or float(left_target) == float(right_target):
                continue
            actual_high, actual_low = (
                (high, low) if float(left_target) > float(right_target) else (low, high)
            )
            delta = float(predictions[actual_high]) - float(predictions[actual_low])
            correct += 1.0 if delta > 1e-12 else (0.5 if abs(delta) <= 1e-12 else 0.0)
            comparisons += 1
            accounts.add(account)
        result[slot] = {
            "comparisons": comparisons,
            "accuracy": round(correct / comparisons, 6) if comparisons else None,
            "accounts": len(accounts),
        }
    result["total_comparisons"] = sum(
        result[slot]["comparisons"] for slot in ("headline", "secondary", "single")
    )
    return result


def _quantile(values: Sequence[float], probability: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    position = (len(ordered) - 1) * probability
    low = int(math.floor(position))
    high = int(math.ceil(position))
    if low == high:
        return ordered[low]
    fraction = position - low
    return ordered[low] * (1.0 - fraction) + ordered[high] * fraction


def _bootstrap_pairwise_ci(
    account_accuracies: dict[str, float],
    *,
    iterations: int = BOOTSTRAP_ITERATIONS,
    seed: int = 42,
) -> dict[str, Any]:
    """Resample independent accounts (not articles) to estimate a 95% CI."""
    values = list(account_accuracies.values())
    if not values:
        return {
            "method": "account_bootstrap",
            "iterations": iterations,
            "lower": None,
            "upper": None,
            "accounts": 0,
        }
    rng = random.Random(seed)
    samples = []
    for _ in range(iterations):
        selected = [values[rng.randrange(len(values))] for _ in range(len(values))]
        samples.append(statistics.fmean(selected))
    return {
        "method": "account_bootstrap",
        "iterations": iterations,
        "lower": round(float(_quantile(samples, 0.025)), 6),
        "upper": round(float(_quantile(samples, 0.975)), 6),
        "accounts": len(values),
    }


def evaluate_predictions(
    records: Sequence[dict[str, Any]],
    predictions: Sequence[float],
    *,
    bootstrap_iterations: int = BOOTSTRAP_ITERATIONS,
    slot_aware: bool = True,
    target_key: str = "relative_lift",
) -> dict[str, Any]:
    if len(records) != len(predictions):
        raise ValueError("predictions must align with records")
    if any(record.get(target_key) is None for record in records):
        raise ValueError(f"evaluation records must contain target {target_key!r}")
    overall = spearman_rho(
        [float(record[target_key]) for record in records],
        [float(value) for value in predictions],
    )
    by_account: dict[str, list[int]] = defaultdict(list)
    for index, record in enumerate(records):
        by_account[str(record["account"])].append(index)

    account_rhos = []
    for account_indices in by_account.values():
        rho = spearman_rho(
            [float(records[i][target_key]) for i in account_indices],
            [float(predictions[i]) for i in account_indices],
        )
        if rho is not None:
            account_rhos.append(rho)

    account_pairwise, pairwise_total = _account_pairwise_accuracies(
        records, predictions, slot_aware=slot_aware, target_key=target_key,
    )
    pairwise_mean = statistics.fmean(account_pairwise.values()) if account_pairwise else None
    ci = _bootstrap_pairwise_ci(account_pairwise, iterations=bootstrap_iterations)
    slots = _slot_pairwise_metrics(records, predictions, target_key=target_key)
    return {
        "overall_spearman_rho": round(overall, 6) if overall is not None else None,
        "mean_within_account_spearman_rho": (
            round(sum(account_rhos) / len(account_rhos), 6) if account_rhos else None
        ),
        "within_account_pairwise_accuracy": round(pairwise_mean, 6) if pairwise_mean is not None else None,
        "within_account_pairwise_accuracy_ci_95": ci,
        "pairwise_comparisons": pairwise_total,
        "same_slot_pairwise_comparisons": slots["total_comparisons"],
        "slot_pairwise_accuracy": {
            slot: slots[slot] for slot in ("headline", "secondary", "single")
        },
        "accounts_with_spearman": len(account_rhos),
        "accounts_with_pairwise": len(account_pairwise),
        "samples": len(records),
    }


def _metrics_round(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _metrics_round(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_metrics_round(item) for item in value]
    if isinstance(value, float):
        return round(value, 6) if math.isfinite(value) else None
    return value


def _feature_weight_rows(feature_names: Sequence[str], coefficients: Sequence[float], limit: int = 12):
    rows = [
        {"feature": name, "label": STRUCTURAL_LABELS.get(name, name), "weight": float(coefficients[index])}
        for index, name in enumerate(feature_names)
        if index < len(coefficients) and not name.startswith("embedding:")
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



def _integration_gate(model_metrics: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    candidates = [
        (name, model_metrics[name])
        for name in ("Ridge", "Pairwise")
        if name in model_metrics
        and model_metrics[name].get("within_account_pairwise_accuracy") is not None
    ]
    best = max(
        candidates,
        key=lambda item: (
            float(item[1]["within_account_pairwise_accuracy"]),
            float((item[1].get("within_account_pairwise_accuracy_ci_95") or {}).get("lower") or -1.0),
        ),
        default=None,
    )
    name = best[0] if best else None
    metrics = best[1] if best else {}
    mean = metrics.get("within_account_pairwise_accuracy")
    lower = (metrics.get("within_account_pairwise_accuracy_ci_95") or {}).get("lower")
    ready = bool(
        mean is not None
        and lower is not None
        and float(mean) >= INTEGRATION_PAIRWISE_THRESHOLD
        and float(lower) > INTEGRATION_CI_LOWER_THRESHOLD
    )
    return ready, {
        "candidate_models": ["Ridge", "Pairwise"],
        "model": name,
        "metric": "mean_same_slot_pairwise_accuracy",
        "minimum_mean": INTEGRATION_PAIRWISE_THRESHOLD,
        "minimum_95ci_lower_exclusive": INTEGRATION_CI_LOWER_THRESHOLD,
        "observed_mean": mean,
        "observed_95ci_lower": lower,
        "same_slot_pairwise_comparisons": metrics.get("same_slot_pairwise_comparisons", 0),
    }


def _train_independent_slot(
    records: Sequence[dict[str, Any]],
    *,
    target_key: str,
    embedding_by_article: dict[str, Sequence[float]] | None,
    embedding_metadata: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Train and evaluate an independent account-grouped model for one slot."""
    accounts = {str(row.get("account") or "").strip() for row in records}
    accounts.discard("")
    if len(accounts) < DEFAULT_FOLDS:
        raise ValueError(
            f"slot {records[0].get('slot_type') if records else ''} needs "
            f"at least {DEFAULT_FOLDS} independent accounts"
        )
    if any(row.get(target_key) is None for row in records):
        raise ValueError(f"slot records contain missing training target {target_key!r}")

    titles = [str(row.get("title") or "") for row in records]
    targets = [float(row[target_key]) for row in records]
    folds = list(group_kfold_splits(records, DEFAULT_FOLDS))
    predictions: dict[str, list[float | None]] = {
        "Ridge": [None] * len(records),
        "Pairwise": [None] * len(records),
    }

    def rows_embeddings(indices):
        if embedding_by_article is None:
            return None
        return [
            list(embedding_by_article[str(records[index].get("article_id") or "")])
            for index in indices
        ]

    for train_indices, test_indices in folds:
        train_titles = [titles[index] for index in train_indices]
        train_embeddings = rows_embeddings(train_indices)
        test_embeddings = rows_embeddings(test_indices)
        vectorizer = _fit_vectorizer(
            train_titles,
            embedding_dimensions=(len(train_embeddings[0]) if train_embeddings else 0),
            include_ngrams=(embedding_by_article is None),
        )
        train_matrix = _transform_titles(train_titles, vectorizer, train_embeddings)
        test_matrix = _transform_titles(
            [titles[index] for index in test_indices], vectorizer, test_embeddings,
        )
        train_targets = [targets[index] for index in train_indices]
        train_records = [records[index] for index in train_indices]
        ridge_alpha = _select_ridge_alpha(train_matrix, train_targets, train_records)
        ridge = _fit_ridge(train_matrix, train_targets, alpha=ridge_alpha)
        pairwise = _fit_pairwise(
            train_matrix,
            train_records,
            slot_aware=True,
            max_pairs_per_group=PAIRWISE_MAX_PAIRS_PER_GROUP,
        )
        for index, value in zip(test_indices, _predict_ridge(test_matrix, ridge)):
            predictions["Ridge"][index] = value
        for index, value in zip(test_indices, _predict_ridge(test_matrix, pairwise)):
            predictions["Pairwise"][index] = value

    model_metrics = {
        name: _metrics_round(evaluate_predictions(
            records,
            [float(value) for value in values],
            bootstrap_iterations=BOOTSTRAP_ITERATIONS,
            slot_aware=True,
            target_key=target_key,
        ))
        for name, values in predictions.items()
        if all(value is not None for value in values)
    }
    ready, integration_gate = _integration_gate(model_metrics)

    all_embeddings = rows_embeddings(range(len(records)))
    final_vectorizer = _fit_vectorizer(
        titles,
        embedding_dimensions=(len(all_embeddings[0]) if all_embeddings else 0),
        include_ngrams=(embedding_by_article is None),
    )
    final_matrix = _transform_titles(titles, final_vectorizer, all_embeddings)
    final_alpha = _select_ridge_alpha(final_matrix, targets, records)
    final_ridge = _fit_ridge(final_matrix, targets, alpha=final_alpha)
    final_pairwise = _fit_pairwise(
        final_matrix,
        records,
        slot_aware=True,
        max_pairs_per_group=PAIRWISE_MAX_PAIRS_PER_GROUP,
    )
    like_indices = [
        index for index, row in enumerate(records)
        if row.get("like_rate") is not None
    ]
    like_model = None
    if len(like_indices) >= MIN_ACCOUNT_SAMPLES:
        like_model = _fit_ridge(
            [final_matrix[index] for index in like_indices],
            [float(records[index]["like_rate"]) for index in like_indices],
            alpha=final_alpha,
        )

    slot_name = str(records[0].get("slot_type") or "").strip().casefold()
    model_payload = {
        "model_version": MODEL_VERSION,
        "slot": slot_name,
        "model_name": "Ridge",
        "training_target": target_key,
        "alpha": final_alpha,
        "intercept": final_ridge["intercept"],
        "coefficients": final_ridge["coefficients"],
        "pairwise_model": final_pairwise,
        "like_rate_model": like_model,
        "feature_names": final_vectorizer["feature_names"],
        "ngram_idf": final_vectorizer["ngram_idf"],
        "structural_mean": final_vectorizer["structural_mean"],
        "structural_scale": final_vectorizer["structural_scale"],
        "embedding": embedding_metadata,
        "training_samples": len(records),
        "training_accounts": len(accounts),
        "slot_aware": True,
        "ready_for_integration": ready,
        "integration_gate": integration_gate,
    }
    cv_payload = {
        "target": target_key,
        "samples": len(records),
        "accounts": len(accounts),
        "models": model_metrics,
        "same_slot_pairwise_mean": (
            model_metrics.get("Pairwise", {}).get("within_account_pairwise_accuracy")
        ),
        "same_slot_pairwise_ci_95": (
            model_metrics.get("Pairwise", {}).get("within_account_pairwise_accuracy_ci_95")
        ),
        "same_account_spearman_rho": (
            model_metrics.get("Pairwise", {}).get("mean_within_account_spearman_rho")
        ),
        "ready_for_integration": ready,
        "integration_gate": integration_gate,
    }
    return model_payload, _metrics_round(cv_payload)


def _secondary_cross_day_cv(
    secondary_records: Sequence[dict[str, Any]],
    retention_records: Sequence[dict[str, Any]],
    *,
    embedding_by_article: dict[str, Sequence[float]] | None,
) -> dict[str, Any]:
    """Evaluate a same-day retention model on held-out cross-day secondary titles."""
    accounts = {
        str(row.get("account") or "").strip() for row in retention_records
        if str(row.get("account") or "").strip()
    }
    if len(accounts) < DEFAULT_FOLDS:
        return {
            "status": "insufficient_same_day_accounts",
            "target": "secondary_retention_lift",
            "same_day_accounts": len(accounts),
            "required_accounts": DEFAULT_FOLDS,
            "cross_day_models": {},
        }

    cross_day_predictions: dict[str, dict[str, float]] = {
        "Ridge": {},
        "Pairwise": {},
    }
    for train_indices, test_indices in group_kfold_splits(retention_records, DEFAULT_FOLDS):
        train_records = [retention_records[index] for index in train_indices]
        same_day_test = [retention_records[index] for index in test_indices]
        held_out_accounts = {str(row.get("account") or "") for row in same_day_test}
        cross_day_test = [
            row for row in secondary_records
            if str(row.get("account") or "") in held_out_accounts
            and row.get("secondary_day_group") == "cross_day"
        ]
        train_titles = [str(row.get("title") or "") for row in train_records]
        train_embeddings = (
            [list(embedding_by_article[str(row["article_id"])]) for row in train_records]
            if embedding_by_article is not None else None
        )
        test_rows = same_day_test + cross_day_test
        test_titles = [str(row.get("title") or "") for row in test_rows]
        test_embeddings = (
            [list(embedding_by_article[str(row["article_id"])]) for row in test_rows]
            if embedding_by_article is not None else None
        )
        vectorizer = _fit_vectorizer(
            train_titles,
            embedding_dimensions=(len(train_embeddings[0]) if train_embeddings else 0),
            include_ngrams=(embedding_by_article is None),
        )
        train_matrix = _transform_titles(train_titles, vectorizer, train_embeddings)
        test_matrix = _transform_titles(test_titles, vectorizer, test_embeddings)
        train_targets = [float(row["secondary_retention_lift"]) for row in train_records]
        alpha = _select_ridge_alpha(train_matrix, train_targets, train_records)
        ridge = _fit_ridge(train_matrix, train_targets, alpha=alpha)
        pairwise = _fit_pairwise(
            train_matrix,
            train_records,
            slot_aware=True,
            max_pairs_per_group=PAIRWISE_MAX_PAIRS_PER_GROUP,
        )
        for name, model in (("Ridge", ridge), ("Pairwise", pairwise)):
            values = _predict_ridge(test_matrix, model)
            for row, value in zip(test_rows, values):
                if row.get("secondary_day_group") == "cross_day":
                    cross_day_predictions[name][str(row["article_id"])] = float(value)

    cross_day_records = [
        row for row in secondary_records
        if row.get("secondary_day_group") == "cross_day"
        and str(row.get("article_id") or "") in cross_day_predictions["Pairwise"]
    ]
    model_metrics = {}
    for name, values_by_id in cross_day_predictions.items():
        aligned_records = [
            row for row in cross_day_records
            if str(row.get("article_id") or "") in values_by_id
        ]
        if not aligned_records:
            continue
        model_metrics[name] = _metrics_round(evaluate_predictions(
            aligned_records,
            [values_by_id[str(row["article_id"])] for row in aligned_records],
            bootstrap_iterations=BOOTSTRAP_ITERATIONS,
            slot_aware=True,
            target_key="relative_lift",
        ))
    return {
        "status": "completed" if model_metrics else "no_cross_day_samples",
        "target": "secondary_retention_lift",
        "same_day_accounts": len(accounts),
        "cross_day_samples": len(cross_day_records),
        "cross_day_models": model_metrics,
        "cross_day_pairwise_accuracy": (
            model_metrics.get("Pairwise", {}).get("within_account_pairwise_accuracy")
        ),
        "cross_day_pairwise_ci_95": (
            model_metrics.get("Pairwise", {}).get("within_account_pairwise_accuracy_ci_95")
        ),
    }


def train_title_model(
    conn,
    out_dir: str | Path,
    *,
    slot_aware: bool = True,
    embedding_model: str | None = None,
) -> dict[str, Any]:
    """Train 5-fold account-grouped Ridge and Pairwise models, then persist v2 artifacts."""
    dataset = build_training_dataset(conn, slot_aware=slot_aware)
    records = dataset["records"]
    accounts = {str(record["account"]) for record in records}
    if len(accounts) < DEFAULT_FOLDS:
        raise ValueError(
            f"need at least {DEFAULT_FOLDS} independent accounts with >= "
            f"{MIN_ACCOUNT_SAMPLES} stable samples; found {len(accounts)}"
        )

    splits = list(group_kfold_splits(records, DEFAULT_FOLDS))
    titles = [str(record["title"]) for record in records]
    targets = [float(record["relative_lift"]) for record in records]
    like_rate_values = [record.get("like_rate") for record in records]

    encoder = None
    active_embedding_model = None
    embedding_error = None
    embeddings = None
    if embedding_model:
        encoder, active_embedding_model, embedding_error = _load_embedding_encoder(embedding_model)
        if encoder is not None:
            try:
                embeddings = _encode_titles(encoder, titles)
            except Exception as exc:
                embeddings = None
                active_embedding_model = None
                embedding_error = f"embedding encode failed: {type(exc).__name__}: {exc}"
                encoder = None

    embedding_metadata = {
        "requested_model": str(embedding_model) if embedding_model else None,
        "enabled": bool(embeddings is not None),
        "model": active_embedding_model,
        "dimensions": len(embeddings[0]) if embeddings else 0,
        "fallback_reason": embedding_error,
        "loading_policy": "local_cache_only",
    }
    embedding_by_article = (
        {
            str(record.get("article_id") or ""): embeddings[index]
            for index, record in enumerate(records)
        }
        if embeddings is not None else None
    )

    cv_predictions: dict[str, list[float | None]] = {
        "Ridge": [None] * len(records),
        "Pairwise": [None] * len(records),
    }
    if embeddings is not None:
        cv_predictions["SemanticOnly"] = [None] * len(records)
    for train_indices, test_indices in splits:
        train_titles = [titles[index] for index in train_indices]
        test_titles = [titles[index] for index in test_indices]
        train_embeddings = [embeddings[index] for index in train_indices] if embeddings is not None else None
        test_embeddings = [embeddings[index] for index in test_indices] if embeddings is not None else None
        vectorizer = _fit_vectorizer(
            train_titles,
            embedding_dimensions=(len(train_embeddings[0]) if train_embeddings else 0),
            include_ngrams=(embeddings is None),
        )
        train_matrix = _transform_titles(train_titles, vectorizer, train_embeddings)
        test_matrix = _transform_titles(test_titles, vectorizer, test_embeddings)
        fold_targets = [targets[index] for index in train_indices]
        train_records = [records[index] for index in train_indices]
        ridge_alpha = _select_ridge_alpha(train_matrix, fold_targets, train_records)
        ridge = _fit_ridge(train_matrix, fold_targets, alpha=ridge_alpha)
        for index, prediction in zip(test_indices, _predict_ridge(test_matrix, ridge)):
            cv_predictions["Ridge"][index] = prediction

        pairwise = _fit_pairwise(train_matrix, train_records, slot_aware=slot_aware)
        for index, prediction in zip(test_indices, _predict_ridge(test_matrix, pairwise)):
            cv_predictions["Pairwise"][index] = prediction

        if embeddings is not None:
            semantic_vectorizer = _fit_vectorizer(
                train_titles,
                embedding_dimensions=len(train_embeddings[0]),
                include_ngrams=False,
                include_structural=False,
            )
            semantic_train = _transform_titles(train_titles, semantic_vectorizer, train_embeddings)
            semantic_test = _transform_titles(test_titles, semantic_vectorizer, test_embeddings)
            semantic_alpha = _select_ridge_alpha(semantic_train, fold_targets, train_records)
            semantic_model = _fit_ridge(semantic_train, fold_targets, alpha=semantic_alpha)
            for index, prediction in zip(test_indices, _predict_ridge(semantic_test, semantic_model)):
                cv_predictions["SemanticOnly"][index] = prediction

    model_metrics = {}
    for model_name, predictions in cv_predictions.items():
        if any(value is None for value in predictions):
            continue
        model_metrics[model_name] = _metrics_round(
            evaluate_predictions(
                records,
                [float(value) for value in predictions],
                bootstrap_iterations=BOOTSTRAP_ITERATIONS,
                slot_aware=slot_aware,
            )
        )

    per_slot_models: dict[str, dict[str, Any]] = {}
    per_slot_cv: dict[str, dict[str, Any]] = {}
    slot_records_by_name = {
        slot: [
            record for record in records
            if str(record.get("slot_type") or "").strip().casefold() == slot
        ]
        for slot in ("headline", "secondary", "single")
    }
    for slot, slot_records in slot_records_by_name.items():
        slot_accounts = {
            str(record.get("account") or "").strip()
            for record in slot_records if str(record.get("account") or "").strip()
        }
        if len(slot_accounts) < DEFAULT_FOLDS:
            continue

        training_records = slot_records
        target_key = "relative_lift"
        if slot == "secondary":
            same_day_records = [
                record for record in slot_records
                if record.get("secondary_retention_lift") is not None
            ]
            same_day_accounts = {
                str(record.get("account") or "").strip()
                for record in same_day_records
                if str(record.get("account") or "").strip()
            }
            if len(same_day_accounts) >= DEFAULT_FOLDS:
                training_records = same_day_records
                target_key = "secondary_retention_lift"

        independent_model, independent_cv = _train_independent_slot(
            training_records,
            target_key=target_key,
            embedding_by_article=embedding_by_article,
            embedding_metadata=embedding_metadata,
        )
        per_slot_models[slot] = independent_model
        per_slot_cv[slot] = independent_cv

    secondary_records = slot_records_by_name["secondary"]
    secondary_retention_records = [
        record for record in secondary_records
        if record.get("secondary_retention_lift") is not None
    ]
    retention_accounts = {
        str(record.get("account") or "").strip()
        for record in secondary_retention_records
        if str(record.get("account") or "").strip()
    }
    if len(retention_accounts) >= DEFAULT_FOLDS:
        secondary_cv_models = per_slot_cv.get("secondary", {}).get("models", {})
        same_day_pairwise = secondary_cv_models.get("Pairwise", {})
        secondary_retention_cv = {
            "status": "completed",
            "target": "secondary_retention_lift",
            "same_day_samples": len(secondary_retention_records),
            "same_day_accounts": len(retention_accounts),
            "within_account_spearman_rho": same_day_pairwise.get(
                "mean_within_account_spearman_rho"
            ),
            "same_day_pairwise_accuracy": same_day_pairwise.get(
                "within_account_pairwise_accuracy"
            ),
            "same_day_pairwise_ci_95": same_day_pairwise.get(
                "within_account_pairwise_accuracy_ci_95"
            ),
            "same_day_models": secondary_cv_models,
            "cross_day": _secondary_cross_day_cv(
                secondary_records,
                secondary_retention_records,
                embedding_by_article=embedding_by_article,
            ),
        }
    else:
        secondary_retention_cv = {
            "status": "insufficient_same_day_accounts",
            "target": "secondary_retention_lift",
            "same_day_samples": len(secondary_retention_records),
            "same_day_accounts": len(retention_accounts),
            "required_accounts": DEFAULT_FOLDS,
            "within_account_spearman_rho": None,
            "same_day_pairwise_accuracy": None,
            "same_day_pairwise_ci_95": _bootstrap_pairwise_ci(
                {}, iterations=BOOTSTRAP_ITERATIONS,
            ),
            "same_day_models": {},
            "cross_day": {"status": "not_run"},
        }

    final_vectorizer = _fit_vectorizer(
        titles,
        embedding_dimensions=(len(embeddings[0]) if embeddings else 0),
        include_ngrams=(embeddings is None),
    )
    final_matrix = _transform_titles(titles, final_vectorizer, embeddings)
    final_ridge_alpha = _select_ridge_alpha(final_matrix, targets, records)
    final_ridge = _fit_ridge(final_matrix, targets, alpha=final_ridge_alpha)
    final_pairwise = _fit_pairwise(final_matrix, records, slot_aware=slot_aware)
    like_indices = [index for index, value in enumerate(like_rate_values) if value is not None]
    like_rate_model = None
    if len(like_indices) >= MIN_ACCOUNT_SAMPLES:
        like_rate_model = _fit_ridge(
            [final_matrix[index] for index in like_indices],
            [float(like_rate_values[index]) for index in like_indices],
            alpha=final_ridge_alpha,
        )

    feature_weights = _feature_weight_rows(
        final_vectorizer["feature_names"], final_ridge["coefficients"]
    )
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    embedding_metadata = {
        "requested_model": str(embedding_model) if embedding_model else None,
        "enabled": bool(embeddings is not None),
        "model": active_embedding_model,
        "dimensions": len(embeddings[0]) if embeddings else 0,
        "fallback_reason": embedding_error,
        "loading_policy": "local_cache_only",
    }
    model_payload = {
        "model_version": MODEL_VERSION,
        "model_name": "Ridge",
        "alpha": final_ridge_alpha,
        "intercept": final_ridge["intercept"],
        "coefficients": final_ridge["coefficients"],
        "pairwise_model": final_pairwise,
        "like_rate_model": like_rate_model,
        "feature_names": final_vectorizer["feature_names"],
        "ngram_idf": final_vectorizer["ngram_idf"],
        "structural_mean": final_vectorizer["structural_mean"],
        "structural_scale": final_vectorizer["structural_scale"],
        "embedding": embedding_metadata,
        "training_samples": len(records),
        "training_accounts": len(accounts),
        "slot_aware": bool(slot_aware),
        "per_slot_models": per_slot_models,
        "feature_source": (
            "standardized_14_structural_plus_normalized_sentence_embedding"
            if embeddings is not None
            else "title_structure_standardized_plus_denoised_char_ngram_tfidf"
        ),
    }

    examples: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        category = str(record.get("category") or "").strip() or "未分类"
        examples[category].append({
            "title": str(record["title"]),
            "relative_lift": round(float(record["relative_lift"]), 6),
            "z_score": round(float(record["z_score"]), 6),
            "slot_type": str(record.get("slot_type") or ""),
            "baseline_scope": str(record.get("baseline_scope") or "account"),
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

    gate_candidates = [
        (name, model_metrics[name])
        for name in ("Ridge", "Pairwise")
        if name in model_metrics
        and model_metrics[name].get("within_account_pairwise_accuracy") is not None
    ]
    best_gate = max(
        gate_candidates,
        key=lambda item: (
            float(item[1]["within_account_pairwise_accuracy"]),
            float((item[1].get("within_account_pairwise_accuracy_ci_95") or {}).get("lower") or -1.0),
        ),
        default=None,
    )
    gate_model = best_gate[0] if best_gate else None
    gate_metrics = best_gate[1] if best_gate else {}
    gate_mean = gate_metrics.get("within_account_pairwise_accuracy")
    gate_ci = gate_metrics.get("within_account_pairwise_accuracy_ci_95", {})
    ci_lower = gate_ci.get("lower")
    ready_for_integration = bool(
        gate_mean is not None
        and ci_lower is not None
        and float(gate_mean) >= INTEGRATION_PAIRWISE_THRESHOLD
        and float(ci_lower) > INTEGRATION_CI_LOWER_THRESHOLD
    )
    metrics_payload = {
        "model_version": MODEL_VERSION,
        "cross_validation": {
            "strategy": "GroupKFold",
            "n_splits": DEFAULT_FOLDS,
            "group": "account",
            "distinct_accounts": len(accounts),
            "models": model_metrics,
            "evaluated_models": ["Ridge", "Pairwise"],
            "pairwise_training": "within_account_same_slot_1.5x_views_logistic_ranker",
            "pairwise_max_pairs_per_account_slot": PAIRWISE_MAX_PAIRS_PER_GROUP,
            "pairwise_sampling_seed": PAIRWISE_SAMPLE_SEED,
            "pairwise_slot_types": ["headline", "secondary", "single"],
            "bootstrap": {
                "unit": "account",
                "iterations": BOOTSTRAP_ITERATIONS,
                "confidence_level": 0.95,
            },
        },
        "dataset": dataset["stats"],
        "per_slot_cv": per_slot_cv,
        "secondary_retention_cv": _metrics_round(secondary_retention_cv),
        "features": {
            "structural_dimensions": len(STRUCTURAL_LABELS),
            "structural_standardization": "fold_train_mean_and_population_std",
            "ngram_denoising": "exclude_ascii_only_2_to_4_character_fragments",
            "ridge_alpha_candidates": list(RIDGE_ALPHAS),
            "ridge_alpha_selected": final_ridge_alpha,
            "embedding": embedding_metadata,
            "identity_fields_used_as_features": [],
        },
        "feature_weights": feature_weights,
        "scoring_model": "Ridge",
        "ready_for_integration": ready_for_integration,
        "integration_gate": {
            "candidate_models": ["Ridge", "Pairwise"],
            "model": gate_model,
            "metric": "mean_same_slot_pairwise_accuracy",
            "minimum_mean": INTEGRATION_PAIRWISE_THRESHOLD,
            "minimum_95ci_lower_exclusive": INTEGRATION_CI_LOWER_THRESHOLD,
            "observed_mean": gate_mean,
            "observed_95ci_lower": ci_lower,
            "same_slot_pairwise_comparisons": gate_metrics.get("same_slot_pairwise_comparisons", 0),
        },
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
        "ready_for_integration": ready_for_integration,
        "embedding": embedding_metadata,
        "files": ["title_model.json", "metrics.json", "examples.json"],
    }


def load_title_model(model_dir: str | Path) -> dict[str, Any]:
    path = Path(model_dir) / "title_model.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("model_version") not in (1, 2, MODEL_VERSION):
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


def _slot_policy(slot: str) -> tuple[str, float]:
    """Use predicted view lift as the ranking score for every slot."""
    return "views_lift", 0.0


def score_titles(
    model_dir: str | Path,
    candidates: Sequence[str],
    *,
    slot: str = "",
    category: str = "",
) -> dict[str, Any]:
    global_model = load_title_model(model_dir)
    requested_slot = str(slot or "").strip().casefold()
    slot_aliases = {
        "slot1": "headline",
        "headline": "headline",
        "slot2": "secondary",
        "slot3": "secondary",
        "secondary": "secondary",
        "single": "single",
    }
    normalized_slot = slot_aliases.get(requested_slot)
    per_slot_models = global_model.get("per_slot_models") or {}
    selected_model = (
        per_slot_models.get(normalized_slot)
        if normalized_slot and isinstance(per_slot_models, dict) else None
    )
    scoring_scope = f"per_slot:{normalized_slot}" if selected_model else "global_fallback"
    model = selected_model or global_model
    vectorizer = {
        "feature_names": model["feature_names"],
        "ngram_idf": model["ngram_idf"],
        "structural_mean": model.get("structural_mean", {}),
        "structural_scale": model.get("structural_scale", {}),
    }
    titles = [str(title) for title in candidates]
    embedding_meta = model.get("embedding") or global_model.get("embedding") or {}
    embeddings = None
    embedding_status = "disabled"
    if embedding_meta.get("enabled") and embedding_meta.get("model"):
        encoder, _, error = _load_embedding_encoder(embedding_meta["model"])
        if encoder is not None:
            try:
                embeddings = _encode_titles(encoder, titles)
                embedding_status = "loaded"
            except Exception as exc:
                error = f"embedding encode failed: {type(exc).__name__}: {exc}"
                embedding_status = "unavailable_zero_fallback"
        else:
            embedding_status = "unavailable_zero_fallback"
        if embeddings is None:
            # Keep the trained model usable offline; unavailable embedding dimensions are zeroed.
            expected = int(embedding_meta.get("dimensions") or 0)
            embeddings = [[0.0] * expected for _ in titles] if expected else None
    matrix = _transform_titles(titles, vectorizer, embeddings)
    ridge = {"intercept": model["intercept"], "coefficients": model["coefficients"]}
    predictions = _predict_ridge(matrix, ridge)
    like_model = model.get("like_rate_model")
    like_predictions = (
        [max(0.0, _predict_ridge(matrix, like_model)[i]) for i in range(len(titles))]
        if like_model else [0.0] * len(titles)
    )
    policy, like_weight = _slot_policy(slot)

    ranked = []
    for title, row, prediction, predicted_like_rate in zip(
        titles, matrix, predictions, like_predictions,
    ):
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
        slot_adjusted = float(prediction) + like_weight * float(predicted_like_rate)
        ranked.append({
            "title": title,
            "predicted_relative_lift": round(float(prediction), 6),
            "predicted_like_rate": round(float(predicted_like_rate), 6),
            "slot_adjusted_score": round(slot_adjusted, 6),
            "explanations": explanations,
        })
    ranked.sort(key=lambda item: item["slot_adjusted_score"], reverse=True)
    return {
        "status": "completed",
        "slot": slot,
        "category": category,
        "model": model["model_name"],
        "slot_scoring_policy": policy,
        "embedding_status": embedding_status,
        "scoring_scope": scoring_scope,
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
