"""Public article discovery (Sogou Weixin search / public albums).

Reuses the tested collector in
``.agents/skills/collect-fire/scripts/wechat_title_views_collector.py`` and adds
per-query timing, whitelist priority and resume/dedupe bookkeeping. A CAPTCHA or
login gate stops the run; it is never bypassed.
"""
from __future__ import annotations

import importlib.util
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
COLLECTOR_PATH = REPO_ROOT / ".agents/skills/collect-fire/scripts/wechat_title_views_collector.py"
DEFAULT_WHITELIST = REPO_ROOT / "data/accounts.csv"
DEFAULT_STATE = REPO_ROOT / "data/collect_state.json"


def load_collector_module():
    spec = importlib.util.spec_from_file_location("collect_fire_collector", COLLECTOR_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load collector from {COLLECTOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@dataclass
class DiscoveryResult:
    rows: list[dict] = field(default_factory=list)
    elapsed_s: float = 0.0
    per_query: list[dict] = field(default_factory=list)
    blocked_reason: str = ""
    output_path: str = ""

    def as_dict(self) -> dict:
        return {
            "rows": len(self.rows),
            "elapsed_s": round(self.elapsed_s, 2),
            "per_query": self.per_query,
            "blocked_reason": self.blocked_reason,
            "output_path": self.output_path,
        }


def prioritize_whitelist(rows: list[dict], whitelist: set[str]) -> list[dict]:
    """Whitelisted peer accounts first, original order preserved inside groups."""
    collector = load_collector_module()

    def is_peer(row: dict) -> bool:
        return collector.account_allowed(row.get("account", ""), whitelist)

    return [r for r in rows if is_peer(r)] + [r for r in rows if not is_peer(r)]


def discover_search(
    queries: list[str],
    *,
    out_csv: str | Path,
    state_path: str | Path | None = DEFAULT_STATE,
    whitelist_path: str | Path | None = DEFAULT_WHITELIST,
    headed: bool = True,
    scroll_rounds: int = 1,
    timeout_s: float = 60.0,
    delay_s: float = 3.0,
) -> DiscoveryResult:
    collector = load_collector_module()
    out_path = Path(out_csv)
    state_file = Path(state_path) if state_path else None
    whitelist = collector.load_whitelist(Path(whitelist_path)) if whitelist_path else set()

    state = collector.load_state(state_file)
    existing = collector.read_csv(out_path)
    seen = {collector.row_key(r) for r in existing} | set(state.get("seen_keys", []))
    completed = set(state.get("completed", []))
    rows_all = existing
    result = DiscoveryResult(output_path=str(out_path))
    started = time.perf_counter()

    with collector.browser_page(headed=headed, timeout_ms=int(timeout_s * 1000)) as page:
        for query in queries:
            task_key = f"search:{query}"
            if task_key in completed:
                result.per_query.append({"query": query, "skipped": True})
                continue
            q_start = time.perf_counter()
            entry = {"query": query, "parsed": 0, "kept": 0, "seconds": 0.0, "blocked": ""}
            try:
                rows = collector._search_once(page, query, scroll_rounds, int(timeout_s * 1000))
            except collector.SourceBlocked as exc:
                entry["blocked"] = str(exc)
                entry["seconds"] = round(time.perf_counter() - q_start, 2)
                result.blocked_reason = str(exc)
                result.per_query.append(entry)
                break
            kept = []
            for row in rows:
                if not collector.account_allowed(row.get("account", ""), whitelist):
                    continue
                key = collector.row_key(row)
                if key in seen:
                    continue
                seen.add(key)
                kept.append(row)
            rows_all.extend(kept)
            collector.write_csv(out_path, rows_all)
            state["seen_keys"] = sorted(seen)
            state["completed"] = sorted(completed | {task_key})
            completed.add(task_key)
            collector.save_state(state_file, state)
            entry["parsed"] = len(rows)
            entry["kept"] = len(kept)
            entry["seconds"] = round(time.perf_counter() - q_start, 2)
            result.per_query.append(entry)
            time.sleep(max(delay_s, 0.0))

    result.rows = rows_all
    result.elapsed_s = time.perf_counter() - started
    return result


def discover_album(
    urls: list[str],
    *,
    out_csv: str | Path,
    state_path: str | Path | None = DEFAULT_STATE,
    whitelist_path: str | Path | None = DEFAULT_WHITELIST,
    headed: bool = True,
    max_scrolls: int = 40,
    timeout_s: float = 60.0,
) -> DiscoveryResult:
    collector = load_collector_module()
    out_path = Path(out_csv)
    state_file = Path(state_path) if state_path else None
    whitelist = collector.load_whitelist(Path(whitelist_path)) if whitelist_path else set()

    state = collector.load_state(state_file)
    existing = collector.read_csv(out_path)
    seen = {collector.row_key(r) for r in existing} | set(state.get("seen_keys", []))
    completed = set(state.get("completed", []))
    rows_all = existing
    result = DiscoveryResult(output_path=str(out_path))
    started = time.perf_counter()

    with collector.browser_page(headed=headed, timeout_ms=int(timeout_s * 1000)) as page:
        for url in urls:
            task_key = f"album:{url}"
            if task_key in completed:
                result.per_query.append({"url": url, "skipped": True})
                continue
            a_start = time.perf_counter()
            entry = {"url": url, "loaded": 0, "kept": 0, "seconds": 0.0, "blocked": ""}
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=int(timeout_s * 1000))
                page.wait_for_timeout(2500)
                body_text = page.inner_text("body")
                if "请在微信客户端打开链接" in body_text:
                    raise collector.SourceBlocked("账号历史页要求微信客户端；公开合集以外的历史不可得")
                account_node = page.locator(".album__author-name").first
                account = account_node.inner_text().strip() if account_node.count() else ""
                if not collector.account_allowed(account, whitelist):
                    entry["skipped_account"] = account
                    result.per_query.append(entry)
                    continue
                collected: dict[str, dict] = {}
                last_count, stable = -1, 0
                for _ in range(max(max_scrolls, 1)):
                    for row in collector.parse_album_items(page.content(), account):
                        collected[collector.row_key(row)] = row
                    count = len(collected)
                    if count == last_count:
                        stable += 1
                        if stable >= 2:
                            break
                    else:
                        stable = 0
                    last_count = count
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(1800)
                kept = [row for key, row in collected.items() if key not in seen]
                for row in kept:
                    seen.add(collector.row_key(row))
                rows_all.extend(kept)
                collector.write_csv(out_path, rows_all)
                state["seen_keys"] = sorted(seen)
                state["completed"] = sorted(completed | {task_key})
                completed.add(task_key)
                collector.save_state(state_file, state)
                entry["loaded"] = len(collected)
                entry["kept"] = len(kept)
            except collector.SourceBlocked as exc:
                entry["blocked"] = str(exc)
                result.blocked_reason = str(exc)
            entry["seconds"] = round(time.perf_counter() - a_start, 2)
            result.per_query.append(entry)
            if entry["blocked"]:
                break

    result.rows = rows_all
    result.elapsed_s = time.perf_counter() - started
    return result
