"""Real collection benchmark: per-article timings, percentiles and projections.

Every number in the report comes from an actual run. The views stage is only
timed when a WeChat in-app article window is available; otherwise it is marked
blocked (never estimated as zero).
"""
from __future__ import annotations

import csv
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .content import ContentFetcher
from .uia import read_snapshot


@dataclass
class ArticleTiming:
    index: int
    account: str
    title: str
    url: str
    started_at: str = ""
    finished_at: str = ""
    total_s: float = 0.0
    discovery_s: float = 0.0
    content_open_s: float = 0.0
    content_read_s: float = 0.0
    views_s: float = 0.0
    manual_wait_s: float = 0.0
    content_status: str = ""
    views_status: str = ""
    error: str = ""

    def as_row(self) -> dict:
        return asdict(self)


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile. Returns None for an empty sample."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = max(1, min(len(ordered), -(-int(p * len(ordered)) // 100)))
    return round(ordered[rank - 1], 3)


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 3) if values else None


def summarize_timings(timings: list[ArticleTiming]) -> dict:
    totals = [t.total_s for t in timings]
    content_ok = [t for t in timings if t.content_status == "captured"]
    views_ok = [t for t in timings if t.views_status == "captured"]
    blocked_views = [t for t in timings if t.views_status.startswith("blocked")]
    manual = [t.manual_wait_s for t in timings]

    stages = {
        "discovery_s": [t.discovery_s for t in timings],
        "content_open_s": [t.content_open_s for t in timings],
        "content_read_s": [t.content_read_s for t in timings],
        "views_s": [t.views_s for t in timings if t.views_s > 0],
    }
    stage_summary = {
        name: {"mean": _mean(vals), "median": percentile(vals, 50), "p90": percentile(vals, 90), "n": len(vals)}
        for name, vals in stages.items()
    }
    mean_total = _mean(totals)
    mean_measured = _mean([t.discovery_s + t.content_open_s + t.content_read_s for t in timings])
    return {
        "articles": len(timings),
        "success_rate_content": round(len(content_ok) / len(timings), 4) if timings else None,
        "views_captured": len(views_ok),
        "views_blocked": len(blocked_views),
        "manual_intervention_s": round(sum(manual), 3),
        "total_s": {"mean": mean_total, "median": percentile(totals, 50), "p90": percentile(totals, 90)},
        "measured_stages_without_views_s": {
            "mean": mean_measured,
            "projection_100": round(mean_measured * 100, 1) if mean_measured is not None else None,
            "projection_500": round(mean_measured * 500, 1) if mean_measured is not None else None,
            "note": "views stage excluded when no WeChat article window is available",
        },
        "total_with_all_stages_s": {
            "mean": mean_total,
            "projection_100": round(mean_total * 100, 1) if mean_total is not None else None,
            "projection_500": round(mean_total * 500, 1) if mean_total is not None else None,
        },
        "stages": stage_summary,
    }


def run_benchmark(
    rows: list[dict],
    fetcher: ContentFetcher,
    *,
    limit: int = 20,
    discovery_per_article_s: float = 0.0,
    uia_hwnd: int | None = None,
    out_dir: str | Path = "data/benchmark",
) -> dict:
    folder = Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    timings: list[ArticleTiming] = []
    for index, row in enumerate(rows[:limit], start=1):
        timing = ArticleTiming(
            index=index,
            account=row.get("account", ""),
            title=row.get("title", ""),
            url=row.get("article_url", ""),
            discovery_s=round(discovery_per_article_s, 3),
        )
        started = time.perf_counter()
        timing.started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        result = fetcher.fetch(timing.url)
        timing.content_open_s = round(result.open_ms / 1000.0, 3)
        timing.content_read_s = round(result.read_ms / 1000.0, 3)
        timing.content_status = result.status
        timing.error = result.error
        timing.title = result.title or timing.title
        timing.account = result.account or timing.account

        if uia_hwnd is not None:
            views_start = time.perf_counter()
            snapshot = read_snapshot(uia_hwnd, [timing.title])
            timing.views_s = round(time.perf_counter() - views_start, 3)
            if snapshot.match_status == "exact" and snapshot.stable:
                timing.views_status = "captured"
            else:
                timing.views_status = f"unmatched:{snapshot.match_status}"
        else:
            timing.views_status = "blocked_no_wechat_article_window"

        timing.total_s = round(time.perf_counter() - started, 3)
        timing.finished_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        timings.append(timing)

    summary = summarize_timings(timings)
    summary["discovery_per_article_s"] = round(discovery_per_article_s, 3)
    summary["views_mode"] = "uia" if uia_hwnd is not None else "blocked_no_wechat_article_window"

    csv_path = folder / "article_timings.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(ArticleTiming(0, "", "", "").as_row().keys()))
        writer.writeheader()
        for timing in timings:
            writer.writerow(timing.as_row())
    json_path = folder / "benchmark_summary.json"
    json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    summary["files"] = {"timings_csv": str(csv_path), "summary_json": str(json_path)}
    return summary
