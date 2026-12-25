#!/usr/bin/env python3
"""CLI for the collectfire training-data system (public WeChat articles only)."""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from collectfire import db  # noqa: E402
from collectfire.title_model import (  # noqa: E402
    retrieve_examples,
    score_titles,
    train_title_model,
)
from collectfire.benchmark import run_benchmark  # noqa: E402
from collectfire.content import ContentFetcher  # noqa: E402
from collectfire.discovery import (  # noqa: E402
    DEFAULT_STATE,
    DEFAULT_WHITELIST,
    discover_album,
    discover_search,
)
from collectfire.models import normalize_account_name  # noqa: E402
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
from collectfire.uia import (  # noqa: E402
    enumerate_embedded_browser_windows,
    enumerate_weixin_windows,
    read_snapshot,
    verify_window,
)
from collectfire.wechat_profile import (  # noqa: E402
    collect_account_profile,
    minimize_wechatappex_window,
    profile_failure_limit_reached,
    snapshot_browser_tab_count,
    snapshot_wechatappex_hwnds,
)

DEFAULT_DB = REPO_ROOT / "data/collectfire.sqlite3"
PROFILE_BATCH_STATE = REPO_ROOT / "data/profile_batch_state.json"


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
        stable_limit=args.stable_limit,
        target_cards=args.target_cards,
        scroll_delay=args.scroll_delay,
        scroll_method=args.scroll_method,
        background=getattr(args, "background", False),
        minimize_on_finish=getattr(args, "minimize_on_finish", True),
    )
    _print(result.as_dict())
    for card in result.cards:
        views = card["readings"]["views"]
        print(f"  {card['title'][:70]} | views={views.value} ({views.availability.value})")
    return 0 if result.status == "completed" and not result.save_error else 2


def _load_whitelisted_accounts(path: Path) -> list[str]:
    accounts = []
    seen = set()
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            account = (row.get("account") or "").strip()
            key = normalize_account_name(account)
            if account and key and key not in seen:
                accounts.append(account)
                seen.add(key)
    return accounts


def _load_profile_batch_state(path: Path = PROFILE_BATCH_STATE) -> dict:
    if not path.exists():
        return {"version": 1, "accounts": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
        raise ValueError("invalid profile batch state file")
    return data


def _write_profile_batch_state(
    state: dict,
    path: Path = PROFILE_BATCH_STATE,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)


def _profile_browser_hwnd() -> int:
    """Prefer one top-level WeChatAppEx window, then one embedded Chromium child."""
    top_level = [
        row for row in enumerate_weixin_windows()
        if (row.get("process") or "").casefold() == "wechatappex.exe"
        and int(row.get("hwnd") or 0) > 0
    ]
    if len(top_level) > 1:
        raise RuntimeError(
            "expected exactly one WeChatAppEx article-browser window; "
            f"found {len(top_level)} (main Weixin windows are not eligible)"
        )

    if top_level:
        selected = top_level[0]
    else:
        embedded = [
            row for row in enumerate_embedded_browser_windows()
            if (row.get("process") or "").casefold() == "wechatappex.exe"
            and (row.get("class") or "") == "Chrome_WidgetWin_0"
            and row.get("embedded") is True
            and int(row.get("hwnd") or 0) > 0
        ]
        if len(embedded) != 1:
            raise RuntimeError(
                "expected exactly one top-level or embedded WeChatAppEx article-browser window; "
                f"found {len(embedded)} embedded Chrome_WidgetWin_0 children"
            )
        selected = embedded[0]

    hwnd = int(selected["hwnd"])
    identity = verify_window(hwnd)
    if identity.get("process", "").casefold() != "wechatappex.exe":
        raise RuntimeError("selected HWND is not WeChatAppEx; refusing profile collection")
    return hwnd


def cmd_profile_batch(args: argparse.Namespace) -> int:
    try:
        accounts = _load_whitelisted_accounts(args.accounts)
        if not accounts:
            raise ValueError(f"no accounts found in whitelist: {args.accounts}")
        if args.limit is not None:
            if args.limit < 1:
                raise ValueError("--limit must be >= 1")
            accounts = accounts[:args.limit]
        if args.max_scrolls < 1:
            raise ValueError("--max-scrolls must be >= 1")
        if args.stable_limit < 1:
            raise ValueError("--stable-limit must be >= 1")
        if args.target_cards is not None and args.target_cards < 1:
            raise ValueError("--target-cards must be >= 1")
        if args.scroll_delay < 0:
            raise ValueError("--scroll-delay must be >= 0")
        if args.delay is not None and args.delay < 0:
            raise ValueError("--delay must be >= 0")
        state_path = args.state_file
        state = _load_profile_batch_state(state_path)
        initial_hwnds = snapshot_wechatappex_hwnds()
        hwnd = _profile_browser_hwnd()
        initial_hwnds.add(hwnd)
        baseline_tabs = snapshot_browser_tab_count(hwnd)
    except Exception as exc:
        _print({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
        return 2

    state_accounts = state.setdefault("accounts", {})
    completed_keys = {
        normalize_account_name(name)
        for name, item in state_accounts.items()
        if isinstance(item, dict) and item.get("status") == "completed"
    }
    results = []
    skipped = []
    consecutive_failures = 0
    stopped_reason = ""

    for index, account in enumerate(accounts):
        account_key = normalize_account_name(account)
        if args.resume and account_key in completed_keys:
            skipped.append(account)
            continue

        result = collect_account_profile(
            hwnd,
            account,
            db_path=DEFAULT_DB,
            max_scrolls=args.max_scrolls,
            state_path=REPO_ROOT / "data/wechat_profile_seen.json",
            stable_limit=args.stable_limit,
            target_cards=args.target_cards,
            scroll_delay=args.scroll_delay,
            scroll_method=args.scroll_method,
            background=getattr(args, "background", False),
            initial_hwnds=initial_hwnds,
            baseline_tabs=baseline_tabs,
        )
        summary = result.as_dict()
        results.append(summary)
        state_accounts[account] = {
            "status": result.status,
            "cards": len(result.cards),
            "with_views": summary["with_views"],
            "save_error": result.save_error,
            "finished_at": result.finished_at,
        }
        try:
            _write_profile_batch_state(state, state_path)
        except Exception as exc:
            if getattr(args, "minimize_on_finish", True):
                minimize_wechatappex_window(hwnd)
            _print({
                "status": "failed",
                "error": f"cannot write local resume state: {type(exc).__name__}: {exc}",
                "results": results,
            })
            return 2

        if result.status == "blocked":
            stopped_reason = result.save_error or "safety_prompt"
            break
        if result.status == "completed" and not result.save_error:
            consecutive_failures = 0
            completed_keys.add(account_key)
        elif result.status == "account_mismatch":
            # No exact account card is a normal lookup miss, not a system failure.
            pass
        elif result.status == "failed":
            consecutive_failures += 1
            if profile_failure_limit_reached(consecutive_failures):
                stopped_reason = "3 consecutive account failures"
                break

        if index < len(accounts) - 1:
            delay = args.delay if args.delay is not None else random.uniform(5.0, 8.0)
            time.sleep(delay)

    if getattr(args, "minimize_on_finish", True):
        try:
            minimize_wechatappex_window(hwnd)
        except Exception as exc:
            stopped_reason = stopped_reason or f"minimize_failed: {type(exc).__name__}: {exc}"

    _print({
        "status": "stopped" if stopped_reason else "completed",
        "accounts_requested": len(accounts),
        "accounts_completed": sum(1 for item in results if item["status"] == "completed"),
        "accounts_failed": sum(
            1 for item in results
            if item["status"] not in ("completed", "account_mismatch")
        ),
        "accounts_skipped": skipped,
        "stopped_reason": stopped_reason,
        "state_file": str(state_path),
        "database": str(DEFAULT_DB),
        "results": results,
    })
    return 2 if stopped_reason or any(
        item["status"] not in ("completed", "account_mismatch") for item in results
    ) else 0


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
    db.init_schema(conn)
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



def cmd_train_title_model(args: argparse.Namespace) -> int:
    conn = None
    try:
        conn = db.connect(args.db)
        payload = train_title_model(
            conn,
            args.out_dir,
            slot_aware=args.slot_aware,
            embedding_model=args.embedding_model,
        )
        _print(payload)
        return 0
    except Exception as exc:
        _print({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
        return 2
    finally:
        if conn is not None:
            conn.close()


def cmd_score_titles(args: argparse.Namespace) -> int:
    try:
        payload = score_titles(
            args.model_dir, args.candidate, slot=args.slot, category=args.category,
        )
        _print(payload)
        return 0
    except Exception as exc:
        _print({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
        return 2


def cmd_retrieve_examples(args: argparse.Namespace) -> int:
    try:
        payload = retrieve_examples(
            args.model_dir, category=args.category, top_k=args.top_k,
        )
        _print(payload)
        return 0
    except Exception as exc:
        _print({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
        return 2

def _add_profile_interaction_options(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--background", dest="background", action="store_true",
        help="use read-only/background UIA interaction; collection defaults to foreground",
    )
    mode.add_argument(
        "--foreground", "--allow-focus-steal", dest="background", action="store_false",
        help=(
            "use normal foreground interaction (default; "
            "--allow-focus-steal is a compatibility alias)"
        ),
    )
    parser.set_defaults(background=False)

    minimize = parser.add_mutually_exclusive_group()
    minimize.add_argument(
        "--minimize-on-finish", dest="minimize_on_finish", action="store_true",
        help="minimize the original WeChatAppEx article-browser window after collection (default)",
    )
    minimize.add_argument(
        "--no-minimize", dest="minimize_on_finish", action="store_false",
        help="leave the WeChatAppEx article-browser window in its current state",
    )
    parser.set_defaults(minimize_on_finish=True)

    parser.add_argument("--stable-limit", type=int, default=3)
    parser.add_argument("--target-cards", type=int, default=None)
    parser.add_argument("--scroll-delay", type=float, default=1.5)
    parser.add_argument(
        "--scroll-method",
        choices=("end", "wheel"),
        default="end",
        help="foreground profile scrolling method (background mode keeps its existing behavior)",
    )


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
    _add_profile_interaction_options(p)
    p.set_defaults(func=cmd_profile_collect)

    p = sub.add_parser("profile-batch")
    p.add_argument("--accounts", type=Path, default=REPO_ROOT / "data/accounts.csv")
    p.add_argument("--limit", type=int)
    p.add_argument("--max-scrolls", type=int, default=8)
    p.add_argument(
        "--delay", type=float, default=None,
        help="seconds between accounts; default is randomized between 5 and 8 seconds",
    )
    p.add_argument("--resume", action="store_true")
    p.add_argument("--state-file", type=Path, default=PROFILE_BATCH_STATE)
    _add_profile_interaction_options(p)
    p.set_defaults(func=cmd_profile_batch)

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

    p = sub.add_parser("train-title-model")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument("--out-dir", type=Path, default=Path("data/models/title_v2"))
    slot_mode = p.add_mutually_exclusive_group()
    slot_mode.add_argument("--slot-aware", dest="slot_aware", action="store_true")
    slot_mode.add_argument("--no-slot-aware", dest="slot_aware", action="store_false")
    p.set_defaults(slot_aware=True)
    p.add_argument(
        "--embedding-model",
        default=None,
        help="optional cached local sentence-transformers model, e.g. BAAI/bge-small-zh-v1.5",
    )
    p.set_defaults(func=cmd_train_title_model)

    p = sub.add_parser("score-titles")
    p.add_argument("--model-dir", type=Path, required=True)
    p.add_argument("--slot", required=True, help="slot1/headline, slot2/slot3/secondary, or single")
    p.add_argument("--category", default="")
    p.add_argument("--candidate", action="append", required=True)
    p.set_defaults(func=cmd_score_titles)

    p = sub.add_parser("retrieve-examples")
    p.add_argument("--model-dir", type=Path, required=True)
    p.add_argument("--category", required=True)
    p.add_argument("--top-k", type=int, default=8)
    p.set_defaults(func=cmd_retrieve_examples)

    p = sub.add_parser("quality")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.set_defaults(func=cmd_quality)
    return parser


def _configure_console_encoding() -> None:
    """Prefer UTF-8 JSON output without failing on host-managed streams."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            continue


def main(argv: list[str] | None = None) -> int:
    _configure_console_encoding()
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
