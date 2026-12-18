#!/usr/bin/env python3
"""Collect WeChat OA article titles/links from public Sogou search and public albums.

Search uses a normal Playwright-driven browser (the installed system Edge) against
the current public Sogou Weixin vertical page. The old requests-only
``weixin.sogou.com/weixin`` endpoint is deprecated: it returns an empty body to
non-browser clients and no longer yields article cards.

Read counts are merged only from a locally captured HAR whose
``/mp/getappmsgext`` response actually contains ``appmsgstat.read_num``.
Anonymous desktop browsing does not reliably expose that field; a HAR that merely
parses is not proof that a read count was collected.

The HAR may contain session cookies/tokens. Keep it local and never share it.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import csv
import datetime as dt
import html
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Iterator

from bs4 import BeautifulSoup

SOGOU_HOME = "https://weixin.sogou.com/"
SOGOU_RESULT_HOST = "www.sogou.com/iweixin"
ARTICLE_HOST = "mp.weixin.qq.com"

CSV_FIELDS = [
    "account",
    "title",
    "views",
    "publish_time",
    "article_url",
    "source",
    "view_status",
    "captured_at",
    "digest",
]

SEARCH_SOURCE = "sogou_weixin_browser_search"
ALBUM_SOURCE = "wechat_public_album"


class SourceBlocked(RuntimeError):
    """The public source returned a login/CAPTCHA/anti-bot gate. Never bypass it."""


# ---------------------------------------------------------------------------
# Small text helpers
# ---------------------------------------------------------------------------


def clean_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(value or "")).strip()


def normalize_account(value: str | None) -> str:
    return re.sub(r"\s+", "", value or "").casefold()


def normalize_article_url(value: str | None) -> str:
    """Undo only double-escaped ampersands; never treat ``&timestamp`` as ``&times``."""
    return (value or "").strip().replace("&amp;", "&")


def to_iso_timestamp(value: str | None) -> str:
    if not value:
        return ""
    try:
        stamp = int(value)
        return dt.datetime.fromtimestamp(stamp, dt.timezone.utc).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return ""


def decode_js_string(value: str) -> str:
    """Decode common JS quoted strings without executing page code."""
    value = value.strip()
    if value.startswith('"') and value.endswith('"'):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass
    if value.startswith(("'", '"')) and value.endswith(("'", '"')):
        import ast

        try:
            parsed = ast.literal_eval(value)
            return parsed if isinstance(parsed, str) else value
        except (SyntaxError, ValueError):
            return value[1:-1]
    return value


# ---------------------------------------------------------------------------
# CSV / state / whitelist
# ---------------------------------------------------------------------------


def read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in CSV_FIELDS})


def row_key(row: dict[str, str]) -> str:
    """Stable dedupe key: account + title + publish date, URL as fallback."""
    title = re.sub(r"\s+", " ", row.get("title", "")).strip().casefold()
    account = normalize_account(row.get("account", ""))
    if title:
        return f"{account}|{title}|{(row.get('publish_time') or '')[:10]}"
    return row.get("article_url", "")


def dedupe_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    unique: dict[str, dict[str, str]] = {}
    for row in rows:
        key = row_key(row)
        if key and key not in unique:
            unique[key] = row
    return list(unique.values())


def load_state(path: Path | None) -> dict[str, Any]:
    if not path or not path.exists():
        return {"version": 1, "completed": [], "seen_keys": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("version", 1)
    data.setdefault("completed", [])
    data.setdefault("seen_keys", [])
    return data


def save_state(path: Path | None, state: dict[str, Any]) -> None:
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def load_whitelist(path: Path | None) -> set[str]:
    if not path or not path.exists():
        return set()
    entries: set[str] = set()
    for row in read_csv(path):
        for field in ("account", "aliases"):
            for part in re.split(r"[;；|]", row.get(field, "")):
                normalized = normalize_account(part)
                if normalized:
                    entries.add(normalized)
    return entries


def account_allowed(account: str, whitelist: set[str]) -> bool:
    if not whitelist:
        return True
    return normalize_account(account) in whitelist


def make_row(
    *,
    account: str,
    title: str,
    article_url: str,
    publish_time: str = "",
    source: str,
    digest: str = "",
    views: str = "",
    view_status: str = "not_collected",
    captured_at: str = "",
) -> dict[str, str]:
    return {
        "account": clean_text(account),
        "title": clean_text(title),
        "views": views,
        "publish_time": publish_time,
        "article_url": normalize_article_url(article_url),
        "source": source,
        "view_status": view_status,
        "captured_at": captured_at,
        "digest": clean_text(digest),
    }


# ---------------------------------------------------------------------------
# Sogou public-search DOM parsing (current www.sogou.com/iweixin layout)
# ---------------------------------------------------------------------------


def parse_sogou_results(html_text: str) -> list[dict[str, str]]:
    """Parse article cards from the current Sogou Weixin vertical results page.

    Current structure: div.group contains three anchors:
      a[data-log linkid=title], a[... summary], a[... metainfo]
    The metainfo anchor contains span(account) and span(YYYY-MM-DD).
    """
    soup = BeautifulSoup(html_text, "html.parser")
    rows: list[dict[str, str]] = []
    for group in soup.select("div.group"):
        anchors = [
            a for a in group.select("a[href]") if ARTICLE_HOST in (a.get("href") or "")
        ]
        if not anchors:
            continue
        title_anchor = anchors[0]
        title = clean_text(title_anchor.get_text(" ", strip=True))
        if not title:
            continue
        meta_anchor = anchors[-1]
        meta_spans = [
            clean_text(span.get_text(" ", strip=True))
            for span in meta_anchor.select("span")
            if clean_text(span.get_text(" ", strip=True))
        ]
        account = meta_spans[0] if meta_spans else ""
        publish_time = ""
        for value in meta_spans[1:] + meta_spans[:1]:
            match = re.search(r"\d{4}-\d{2}-\d{2}", value)
            if match:
                publish_time = match.group(0)
                break
        if not account:
            meta_text = clean_text(meta_anchor.get_text(" ", strip=True))
            match = re.match(r"(.+?)\s+\d{4}-\d{2}-\d{2}$", meta_text)
            account = match.group(1) if match else meta_text
        digest = ""
        if len(anchors) >= 2 and anchors[1] is not meta_anchor:
            digest = clean_text(anchors[1].get_text(" ", strip=True))
        rows.append(
            make_row(
                account=account,
                title=title,
                article_url=title_anchor.get("href", ""),
                publish_time=publish_time,
                source=SEARCH_SOURCE,
                digest=digest,
            )
        )
    return dedupe_rows(rows)


def detect_sogou_gate(page_text: str, url: str) -> str | None:
    """Return a human-readable gate reason, or None when the page is usable."""
    lowered = (url or "").casefold()
    if "antispider" in lowered or "captcha" in lowered:
        return "搜狗返回验证码/反爬页面，已停止（不绕过）"
    for marker in ("验证码", "安全检测中", "请登录后继续查看内容", "请登录后继续查看"):
        if marker in (page_text or ""):
            return f"搜狗返回门控页面（命中“{marker}”），已停止（不绕过）"
    return None


# ---------------------------------------------------------------------------
# WeChat public album DOM parsing
# ---------------------------------------------------------------------------


def infer_publish_date(raw: str, today: dt.date | None = None) -> tuple[str, str]:
    """Infer a year for album MM/DD dates. Returns (iso_date, note)."""
    today = today or dt.date.today()
    match = re.match(r"\s*(\d{1,2})/(\d{1,2})\s*$", raw or "")
    if not match:
        return "", ""
    month, day = int(match.group(1)), int(match.group(2))
    year = today.year if (month, day) <= (today.month, today.day) else today.year - 1
    return f"{year:04d}-{month:02d}-{day:02d}", f"album_date_raw={raw}"


def parse_album_items(
    html_text: str, account: str, today: dt.date | None = None
) -> list[dict[str, str]]:
    """Parse li.album__list-item cards from a public WeChat album page."""
    soup = BeautifulSoup(html_text, "html.parser")
    rows: list[dict[str, str]] = []
    for item in soup.select("li.album__list-item"):
        title = clean_text(item.get("data-title", ""))
        url = html.unescape(item.get("data-link", ""))
        if not title or not url:
            continue
        date_node = item.select_one(".js_article_create_time")
        raw_date = clean_text(date_node.get_text(" ", strip=True) if date_node else "")
        publish_time, note = infer_publish_date(raw_date, today)
        rows.append(
            make_row(
                account=account,
                title=title,
                article_url=url,
                publish_time=publish_time,
                source=ALBUM_SOURCE,
                digest=note,
            )
        )
    return dedupe_rows(rows)


# ---------------------------------------------------------------------------
# HAR read-count parsing (unchanged public interface)
# ---------------------------------------------------------------------------


def parse_query_from_request(url: str, post_text: str | None) -> dict[str, str]:
    from urllib.parse import parse_qs, urlparse

    result: dict[str, str] = {}
    try:
        for k, values in parse_qs(urlparse(url).query, keep_blank_values=True).items():
            if values:
                result[k] = values[0]
    except Exception:
        pass
    if post_text:
        try:
            parsed = parse_qs(post_text, keep_blank_values=True)
            for k, values in parsed.items():
                if values and k not in result:
                    result[k] = values[0]
        except Exception:
            pass
        try:
            obj = json.loads(post_text)
            if isinstance(obj, dict):
                for k, v in obj.items():
                    result.setdefault(k, str(v))
        except Exception:
            pass
    return result


def article_key_from_url(article_url: str) -> tuple[str, str, str] | None:
    from urllib.parse import parse_qs, urlparse

    if not article_url:
        return None
    q = parse_qs(urlparse(article_url).query)
    biz = (q.get("__biz") or [""])[0]
    mid = (q.get("mid") or q.get("appmsgid") or [""])[0]
    idx = (q.get("idx") or ["1"])[0]
    return (biz, mid, idx) if biz and mid else None


def load_har_response_text(content: dict[str, Any]) -> str:
    text_value = content.get("text")
    if not isinstance(text_value, str) or not text_value:
        return ""
    if content.get("encoding") == "base64":
        try:
            return base64.b64decode(text_value).decode("utf-8", errors="replace")
        except Exception:
            return ""
    return text_value


def extract_metrics_from_har(har_path: Path) -> dict[tuple[str, str, str], dict[str, str]]:
    data = json.loads(har_path.read_text(encoding="utf-8"))
    entries = data.get("log", {}).get("entries", [])
    found: dict[tuple[str, str, str], dict[str, str]] = {}
    seen_requests = 0
    for entry in entries:
        request = entry.get("request", {})
        url = request.get("url", "")
        if "/mp/getappmsgext" not in url:
            continue
        seen_requests += 1
        post_data = request.get("postData", {}) or {}
        post_text = post_data.get("text", "")
        params = parse_query_from_request(url, post_text)
        # HAR formData may store fields separately.
        for field in post_data.get("params", []) or []:
            if isinstance(field, dict) and "name" in field:
                params.setdefault(field["name"], str(field.get("value", "")))
        biz = params.get("__biz", "")
        mid = params.get("mid", params.get("appmsgid", ""))
        idx = params.get("idx", "1")
        key = (biz, mid, idx)
        response_text = load_har_response_text(entry.get("response", {}).get("content", {}) or {})
        if not response_text:
            continue
        try:
            payload = json.loads(response_text)
        except json.JSONDecodeError:
            # Fiddler HAR can wrap JSON in a text response; look for the first JSON object.
            match = re.search(r"\{.*\}", response_text, flags=re.S)
            if not match:
                continue
            try:
                payload = json.loads(match.group(0))
            except json.JSONDecodeError:
                continue
        stat = payload.get("appmsgstat") if isinstance(payload, dict) else None
        if not isinstance(stat, dict) or "read_num" not in stat or not biz or not mid:
            continue
        found[key] = {
            "views": str(stat["read_num"]),
            "view_status": "captured_getappmsgext",
            "captured_at": entry.get("startedDateTime", ""),
        }
    print(f"[har] found {seen_requests} getappmsgext requests; extracted {len(found)} read counts")
    return found


def merge_har(csv_path: Path, har_path: Path, output: Path) -> None:
    metrics = extract_metrics_from_har(har_path)
    rows = read_csv(csv_path)
    matched = 0
    for row in rows:
        key = article_key_from_url(row.get("article_url", ""))
        if key and key in metrics:
            row.update(metrics[key])
            matched += 1
    write_csv(output, rows)
    print(f"[merge] matched {matched}/{len(rows)} article rows -> {output}")
    if not metrics:
        print(
            "[hint] HAR 中没有可解析的 appmsgstat.read_num。普通匿名桌面网页通常不会返回该统计；"
            "请确认 HAR 是在正常登录的微信客户端/微信内置浏览器打开文章时导出的，且 HAR 包含响应正文。",
            file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# Playwright browser access (normal browsing only; no gate bypass)
# ---------------------------------------------------------------------------


def _load_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise RuntimeError(
            "Playwright 未安装。请运行: python -m pip install -r requirements.txt"
        ) from exc
    return sync_playwright


@contextlib.contextmanager
def browser_page(
    *,
    headed: bool = False,
    profile_dir: Path | None = None,
    timeout_ms: int = 60_000,
) -> Iterator[Any]:
    """Yield a Playwright page backed by the installed system Edge."""
    sync_playwright = _load_playwright()
    with sync_playwright() as pw:
        browser = None
        if profile_dir:
            context = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                channel="msedge",
                headless=not headed,
                locale="zh-CN",
                timeout=timeout_ms,
            )
        else:
            browser = pw.chromium.launch(
                channel="msedge", headless=not headed, timeout=timeout_ms
            )
            context = browser.new_context(locale="zh-CN")
        page = context.pages[0] if context.pages else context.new_page()
        try:
            yield page
        finally:
            context.close()
            if browser is not None:
                browser.close()


def _search_once(page: Any, query: str, scroll_rounds: int, timeout_ms: int) -> list[dict[str, str]]:
    page.goto(SOGOU_HOME, wait_until="domcontentloaded", timeout=timeout_ms)
    gate = detect_sogou_gate(page.inner_text("body"), page.url)
    if gate:
        raise SourceBlocked(gate)

    box = page.locator("input[name='query'], input#query, input[type='text']").first
    box.fill(query)
    clicked = False
    for selector in ("button:has-text('搜文章')", "input[type='submit']", "button[type='submit']"):
        locator = page.locator(selector).first
        if locator.count():
            locator.click()
            clicked = True
            break
    if not clicked:
        box.press("Enter")
    page.wait_for_timeout(3000)

    gate = detect_sogou_gate(page.inner_text("body"), page.url)
    if gate:
        raise SourceBlocked(gate)

    rows = parse_sogou_results(page.content())
    for _ in range(max(scroll_rounds - 1, 0)):
        before = len(rows)
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(1500)
        rows = dedupe_rows(rows + parse_sogou_results(page.content()))
        if len(rows) == before:
            break
    return rows


def run_search(args: argparse.Namespace) -> None:
    state = load_state(args.state)
    existing = read_csv(args.out)
    seen = {row_key(row) for row in existing} | set(state.get("seen_keys", []))
    completed = set(state.get("completed", []))
    whitelist = set() if args.all else load_whitelist(args.whitelist)
    rows_all = existing

    with browser_page(
        headed=args.headed, profile_dir=args.profile_dir, timeout_ms=args.timeout * 1000
    ) as page:
        for query in args.query:
            task_key = f"search:{query}"
            if task_key in completed:
                print(f"[search] skip completed query={query!r}")
                continue
            print(f"[search] query={query!r}")
            rows = _search_once(page, query, args.pages, args.timeout * 1000)
            kept: list[dict[str, str]] = []
            for row in rows:
                if not account_allowed(row["account"], whitelist):
                    continue
                if args.account and normalize_account(row["account"]) != normalize_account(args.account):
                    continue
                if row_key(row) in seen:
                    continue
                seen.add(row_key(row))
                kept.append(row)
            rows_all.extend(kept)
            write_csv(args.out, rows_all)
            state["seen_keys"] = sorted(seen)
            state["completed"] = sorted(completed | {task_key})
            completed.add(task_key)
            save_state(args.state, state)
            print(
                f"[search] parsed={len(rows)} kept={len(kept)} total={len(rows_all)} -> {args.out}"
            )
            time.sleep(max(args.delay, 0.0))


def run_album(args: argparse.Namespace) -> None:
    state = load_state(args.state)
    existing = read_csv(args.out)
    seen = {row_key(row) for row in existing} | set(state.get("seen_keys", []))
    completed = set(state.get("completed", []))
    whitelist = set() if args.all else load_whitelist(args.whitelist)
    rows_all = existing

    with browser_page(
        headed=args.headed, profile_dir=args.profile_dir, timeout_ms=args.timeout * 1000
    ) as page:
        for url in args.url:
            task_key = f"album:{url}"
            if task_key in completed:
                print(f"[album] skip completed url={url}")
                continue
            page.goto(url, wait_until="domcontentloaded", timeout=args.timeout * 1000)
            page.wait_for_timeout(2500)
            body_text = page.inner_text("body")
            if "请在微信客户端打开链接" in body_text:
                raise SourceBlocked("账号历史页要求微信客户端；公开合集以外的历史不可得")
            name_node = page.locator(".album__author-name").first
            account = name_node.inner_text().strip() if name_node.count() else ""
            if not account_allowed(account, whitelist):
                print(f"[album] skip account={account!r} (not in whitelist)")
                continue

            collected: dict[str, dict[str, str]] = {}
            last_count = -1
            stable = 0
            for _ in range(max(args.max_scrolls, 1)):
                for row in parse_album_items(page.content(), account):
                    collected[row_key(row)] = row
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
                seen.add(row_key(row))
            rows_all.extend(kept)
            write_csv(args.out, rows_all)
            state["seen_keys"] = sorted(seen)
            state["completed"] = sorted(completed | {task_key})
            completed.add(task_key)
            save_state(args.state, state)
            print(f"[album] account={account!r} loaded={len(collected)} new={len(kept)} -> {args.out}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="WeChat OA title + read-count collector (free/local)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_browser_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("--headed", action="store_true", help="Show a normal browser window")
        p.add_argument(
            "--profile-dir",
            type=Path,
            default=None,
            help="Persistent browser profile directory for a user-controlled session",
        )
        p.add_argument("--timeout", type=float, default=60.0, help="Navigation timeout seconds")

    def add_filter_options(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--whitelist",
            type=Path,
            default=Path("data/accounts.csv"),
            help="Peer account whitelist CSV (default: data/accounts.csv)",
        )
        p.add_argument("--all", action="store_true", help="Disable whitelist filtering")

    p_search = sub.add_parser("search", help="Search public Sogou Weixin results with Playwright")
    p_search.add_argument("--query", action="append", required=True, help="Keyword; repeatable")
    p_search.add_argument(
        "--pages",
        type=int,
        default=1,
        help="Result scroll rounds to attempt (Sogou currently exposes one batch)",
    )
    p_search.add_argument("--account", default="", help="Only keep this exact account name")
    p_search.add_argument("--delay", type=float, default=3.0, help="Delay between queries")
    p_search.add_argument("--out", type=Path, default=Path("data/articles.csv"))
    p_search.add_argument("--state", type=Path, default=Path("data/collect_state.json"))
    add_filter_options(p_search)
    add_browser_options(p_search)

    p_album = sub.add_parser("album", help="Collect all articles from public WeChat album pages")
    p_album.add_argument("--url", action="append", required=True, help="Album URL; repeatable")
    p_album.add_argument("--max-scrolls", type=int, default=40)
    p_album.add_argument("--out", type=Path, default=Path("data/album_articles.csv"))
    p_album.add_argument("--state", type=Path, default=Path("data/collect_state.json"))
    add_filter_options(p_album)
    add_browser_options(p_album)

    p_merge = sub.add_parser(
        "merge-har", help="Extract read_num from a locally exported HAR and merge with article CSV"
    )
    p_merge.add_argument("--csv", type=Path, required=True)
    p_merge.add_argument("--har", type=Path, required=True)
    p_merge.add_argument("--out", type=Path, default=Path("articles_with_views.csv"))
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == "search":
            run_search(args)
        elif args.command == "album":
            run_album(args)
        elif args.command == "merge-har":
            merge_har(args.csv, args.har, args.out)
    except SourceBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
