"""Training-set quality utilities: stratification, comparable cohorts, leakage guards."""
from __future__ import annotations

import random
from collections import defaultdict

DEFAULT_VIEW_THRESHOLDS = (1000, 10000)  # low < 1000 <= medium < 10000 <= high


def views_bucket(value: int | None, thresholds: tuple[int, int] = DEFAULT_VIEW_THRESHOLDS) -> str:
    """Bucket a read count. Unknown/censored values are their own bucket, never 0."""
    if value is None:
        return "unknown"
    low, high = thresholds
    if value >= high:
        return "high"
    if value >= low:
        return "medium"
    return "low"


def elapsed_bucket(hours: float | None, width: float = 24.0) -> str:
    """Cohort key so articles with different ages are not compared directly."""
    if hours is None:
        return "unknown"
    return f"{int(hours // width) * int(width)}-{int(hours // width) * int(width) + int(width)}h"


def stratified_sample(
    records: list[dict],
    *,
    keys: tuple[str, ...] = ("account", "category", "views_bucket"),
    per_stratum: int = 1,
    seed: int = 42,
) -> list[dict]:
    """Proportional-free stratified sample: at least ``per_stratum`` per stratum."""
    rng = random.Random(seed)
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for record in records:
        groups[tuple(str(record.get(k, "")) for k in keys)].append(record)
    sampled: list[dict] = []
    for stratum in sorted(groups):
        items = sorted(groups[stratum], key=lambda r: str(r.get("article_id", "")))
        rng.shuffle(items)
        sampled.extend(items[:per_stratum])
    return sampled


def group_split(
    article_accounts: dict[str, str],
    *,
    test_ratio: float = 0.2,
    seed: int = 42,
) -> dict[str, set[str]]:
    """Split by account so no account (and therefore no article) crosses train/test."""
    accounts = sorted(set(article_accounts.values()))
    rng = random.Random(seed)
    rng.shuffle(accounts)
    test_accounts = set(accounts[: max(1, int(round(len(accounts) * test_ratio)))]) if accounts else set()
    train, test = set(), set()
    for article_id, account in article_accounts.items():
        (test if account in test_accounts else train).add(article_id)
    return {"train": train, "test": test, "test_accounts": test_accounts}


def assert_no_leakage(
    train_ids: set[str],
    test_ids: set[str],
    account_of: dict[str, str],
) -> None:
    overlap = train_ids & test_ids
    if overlap:
        raise ValueError(f"article leakage between splits: {sorted(overlap)[:5]}")
    train_accounts = {account_of[i] for i in train_ids if i in account_of}
    test_accounts = {account_of[i] for i in test_ids if i in account_of}
    shared = train_accounts & test_accounts
    if shared:
        raise ValueError(f"account leakage between splits: {sorted(shared)[:5]}")


def build_training_records(conn) -> list[dict]:
    """One record per (article, observation) with views and age at observation."""
    rows = conn.execute(
        """
        SELECT a.article_id, a.account, a.category, a.publish_time, a.title,
               m.captured_at, m.elapsed_hours, m.value AS views
        FROM articles a
        JOIN metrics m ON m.article_id = a.article_id
        WHERE m.metric = 'views'
        ORDER BY a.article_id, m.captured_at
        """
    ).fetchall()
    records = []
    for row in rows:
        record = dict(row)
        record["views_bucket"] = views_bucket(row["views"])
        record["elapsed_bucket"] = elapsed_bucket(row["elapsed_hours"])
        records.append(record)
    return records


def comparable_pairs(records: list[dict], *, max_age_gap_hours: float = 24.0) -> list[tuple[dict, dict]]:
    """Pairs of observations from the same age cohort (within max gap) for fair comparison."""
    pairs: list[tuple[dict, dict]] = []
    by_bucket: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        if record.get("elapsed_hours") is None or record.get("views") is None:
            continue
        by_bucket[record["elapsed_bucket"]].append(record)
    for bucket in sorted(by_bucket):
        items = sorted(by_bucket[bucket], key=lambda r: (r["elapsed_hours"], r["article_id"]))
        for left, right in zip(items, items[1:]):
            if abs(float(right["elapsed_hours"]) - float(left["elapsed_hours"])) <= max_age_gap_hours:
                pairs.append((left, right))
    return pairs
