#!/usr/bin/env python3
"""CLI for the collectfire training-data system (public WeChat articles only)."""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from collectfire import db  # noqa: E402
from collectfire.benchmark import run_benchmark  # noqa: E402
from collectfire.content import ContentFetcher  # noqa: E402
from collectfire.discovery import (  # noqa: E402
    DEFAULT_STATE,
    DEFAULT_WHITELIST,
    discover_album,
    discover_search,
)
from collectfire.pipeline import (  # noqa: E402
    ingest_rows,
    load_accounts_meta,
    write_uia_targets,
)
from collectfire.quality import (  # noqa: E402
    build_training_records,
    comparable_pairs,
    group_split,
    stratified_sample,
)
from collectfire.uia import enumerate_weixin_windows, read_snapshot  # noqa: E402
from collectfire.wechat_profile import collect_account_profile  # noqa: E402

DEFAULT_DB = REPO_ROOT / "data/collectfire.sqlite3"


def _read_rows(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _print(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def cmd_init_db(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    db.init_schema(conn)
    _print({"db": str(args.db), "schema_version": db.SCHEMA_VERSION})
    return 0


def cmd_discover(args: argparse.Namespace) -> int:
    if args.url:
        result = discover_album(
            args.url, out_csv=args.out, state_path=args.state,
            whitelist_path=args.whitelist, headed=not args.headless, max_scrolls=args.max_scrolls,
        )
    else:
        result = discover_search(
            args.query, out_csv=args.out, state_path=args.state,
            whitelist_path=args.whitelist, headed=not args.headless, scroll_rounds=args.pages,
        )
    _print(result.as_dict())
    return 2 if result.blocked_reason else 0


def cmd_ingest(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    db.init_schema(conn)
    rows = _read_rows(args.csv)
    meta = load_accounts_meta(args.accounts)
    if args.no_content:
        stats = ingest_rows(
            conn, rows, fetcher=None, accounts_meta=meta,
            limit=args.limit, fetch_content=False,
        )
    else:
        with ContentFetcher(headless=not args.headed) as fetcher:
            stats = ingest_rows(
                conn, rows, fetcher=fetcher, accounts_meta=meta,
                limit=args.limit, fetch_content=True,
            )
    _print(stats.as_dict())
    _print(db.summarize(conn))
    return 0


def cmd_uia_windows(args: argparse.Namespace) -> int:
    _print(enumerate_weixin_windows())
    return 0


def cmd_uia_read(args: argparse.Namespace) -> int:
    snapshot = read_snapshot(args.hwnd, args.title or [])
    _print(snapshot.as_dict())
    return 0 if snapshot.match_status == "exact" else 3


def cmd_uia_targets(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    count = write_uia_targets(conn, args.out, limit=args.limit)
    _print({"targets": count, "out": str(args.out)})
    return 0


def cmd_profile_collect(args: argparse.Namespace) -> int:
    result = collect_account_profile(
        args.hwnd, args.account,
        db_path=None if args.no_save else args.db,
        max_scrolls=args.max_scrolls,
    )
    _print(result.as_dict())
    for card in result.cards:
        views = card["readings"]["views"]
        print(f"  {card['title'][:70]} | views={views.value} ({views.availability.value})")
    return 0 if result.cards and not result.save_error else 2


def cmd_benchmark(args: argparse.Namespace) -> int:
    rows = _read_rows(args.csv)
    with ContentFetcher(headless=not args.headed) as fetcher:
        summary = run_benchmark(
            rows, fetcher, limit=args.limit,
            discovery_per_article_s=args.discovery_per_article,
            uia_hwnd=args.uia_hwnd, out_dir=args.out_dir,
        )
    _print(summary)
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    articles, metrics = db.export_csv(conn, args.out_dir)
    _print({"articles_csv": str(articles), "metrics_csv": str(metrics)})
    return 0


def cmd_summary(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    _print(db.summarize(conn))
    return 0


def cmd_quality(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    records = build_training_records(conn)
    account_of = {}
    for row in conn.execute("SELECT article_id, account FROM articles"):
        account_of[row["article_id"]] = row["account"]
    sampled = stratified_sample(records)
    split = group_split(account_of)
    from collectfire.quality import assert_no_leakage

    assert_no_leakage(split["train"], split["test"], account_of)
    _print({
        "records": len(records),
        "sampled": len(sampled),
        "train_articles": len(split["train"]),
        "test_articles": len(split["test"]),
        "test_accounts": sorted(split["test_accounts"]),
        "comparable_pairs": len(comparable_pairs(records)),
    })
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="collectfire training-data collection")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init-db")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.set_defaults(func=cmd_init_db)

    p = sub.add_parser("discover")
    p.add_argument("--query", action="append", default=[])
    p.add_argument("--url", action="append", default=[])
    p.add_argument("--out", type=Path, default=Path("data/discovery.csv"))
    p.add_argument("--state", type=Path, default=DEFAULT_STATE)
    p.add_argument("--whitelist", type=Path, default=DEFAULT_WHITELIST)
    p.add_argument("--pages", type=int, default=1)
    p.add_argument("--max-scrolls", type=int, default=40)
    p.add_argument("--headless", action="store_true")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("ingest")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument("--csv", type=Path, required=True)
    p.add_argument("--accounts", type=Path, default=REPO_ROOT / "data/accounts.csv")
    p.add_argument("--limit", type=int)
    p.add_argument("--headed", action="store_true")
    p.add_argument("--no-content", action="store_true")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("uia-windows")
    p.set_defaults(func=cmd_uia_windows)

    p = sub.add_parser("uia-read")
    p.add_argument("--hwnd", type=int, required=True)
    p.add_argument("--title", action="append", default=[])
    p.set_defaults(func=cmd_uia_read)

    p = sub.add_parser("uia-targets")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument("--out", type=Path, default=Path("data/uia_targets.csv"))
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_uia_targets)

    p = sub.add_parser("profile-collect")
    p.add_argument("--hwnd", type=int, required=True)
    p.add_argument("--account", required=True, help="Official Account display name, e.g. 成核生长")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument("--max-scrolls", type=int, default=8)
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(func=cmd_profile_collect)

    p = sub.add_parser("benchmark")
    p.add_argument("--csv", type=Path, required=True)
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--discovery-per-article", type=float, default=0.0)
    p.add_argument("--uia-hwnd", type=int)
    p.add_argument("--out-dir", type=Path, default=Path("data/benchmark"))
    p.add_argument("--headed", action="store_true")
    p.set_defaults(func=cmd_benchmark)

    p = sub.add_parser("export-csv")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument("--out-dir", type=Path, default=Path("data/export"))
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("summary")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.set_defaults(func=cmd_summary)

    p = sub.add_parser("quality")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.set_defaults(func=cmd_quality)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
