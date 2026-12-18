#!/usr/bin/env python3
"""Collect WeChat OA article titles and view counts from public search results + a local HAR.

This tool does NOT log in, request WeChat private endpoints, or transmit credentials.
It has two stages:
  1) search: fetch public Sogou Weixin search pages and export article URLs/titles.
  2) merge-har: parse a HAR file exported locally from a user-initiated WeChat article
     browsing session, extracting only getappmsgext.appmsgstat.read_num.

The HAR may contain session cookies/tokens. Keep it local and never share it.
"""
from __future__ import annotations

import argparse
import ast
import base64
import csv
import datetime as dt
import html
import json
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SEARCH_URL = "https://weixin.sogou.com/weixin"


def clean_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(value or "")).strip()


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
        try:
            parsed = ast.literal_eval(value)
            return parsed if isinstance(parsed, str) else value
        except (SyntaxError, ValueError):
            return value[1:-1]
    return value


def resolve_sogou_link(session: requests.Session, link: str) -> str:
    """Resolve Sogou's JS redirect page, without executing arbitrary JavaScript."""
    absolute = urljoin("https://weixin.sogou.com/", link)
    try:
        resp = session.get(absolute, timeout=20, allow_redirects=True)
        if "mp.weixin.qq.com/" in resp.url:
            return resp.url
        body = resp.text
        # Sogou often emits: var url = ''; url += 'https://...'; url += '...';
        chunks = re.findall(r"url\s*\+=\s*(['\"])(.*?)\1", body, flags=re.S)
        if chunks:
            candidate = "".join(decode_js_string(q + part + q) for q, part in chunks)
            candidate = html.unescape(candidate.replace("\\/", "/"))
            if candidate.startswith("http"):
                return candidate
        # Some versions encode the target in a direct URL or meta refresh.
        match = re.search(r"https?://mp\.weixin\.qq\.com/[^\s\"'<>]+", body)
        if match:
            return html.unescape(match.group(0).replace("\\/", "/"))
        return resp.url if resp.url != absolute else absolute
    except requests.RequestException:
        return absolute


def parse_sogou_page(session: requests.Session, query: str, page: int, account_filter: str) -> list[dict[str, str]]:
    params = {"type": "2", "ie": "utf8", "query": query, "page": str(page)}
    resp = session.get(SEARCH_URL, params=params, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    if "验证码" in soup.get_text(" ", strip=True) or "antispider" in resp.url:
        raise RuntimeError("搜狗触发验证码/反爬验证；停止该查询，不尝试绕过。可稍后用浏览器手动访问并导出搜索结果。")

    rows: list[dict[str, str]] = []
    for card in soup.select(".news-list li"):
        a = card.select_one("h3 a")
        if not a:
            continue
        title = clean_text(a.get_text(" ", strip=True))
        href = a.get("href", "").strip()
        account_node = card.select_one(".all-time-y2")
        account = clean_text(account_node.get_text(" ", strip=True) if account_node else "")
        if account_filter and account_filter.casefold() not in account.casefold():
            continue
        date = ""
        card_html = str(card)
        stamp_match = re.search(r"timeConvert\(['\"](\d+)['\"]\)", card_html)
        if stamp_match:
            date = to_iso_timestamp(stamp_match.group(1))
        digest_node = card.select_one(".txt-info")
        digest = clean_text(digest_node.get_text(" ", strip=True) if digest_node else "")
        article_url = resolve_sogou_link(session, href) if href else ""
        rows.append({
            "account": account,
            "title": title,
            "views": "",
            "publish_time": date,
            "article_url": article_url,
            "source": "sogou_weixin_public_search",
            "view_status": "not_collected",
            "digest": digest,
        })
    return rows


def search_accounts(queries: list[str], account_filter: str, pages: int, output: Path, delay: float) -> None:
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
    rows: list[dict[str, str]] = []
    for query in queries:
        for page in range(1, pages + 1):
            print(f"[search] query={query!r} page={page}", flush=True)
            batch = parse_sogou_page(session, query, page, account_filter)
            rows.extend(batch)
            time.sleep(max(delay, 1.0))
    # Dedupe by canonical URL; title+date fallback for empty URLs.
    unique: dict[str, dict[str, str]] = {}
    for row in rows:
        key = row["article_url"] or f"{row['title']}|{row['publish_time']}"
        if key and key not in unique:
            unique[key] = row
    final_rows = list(unique.values())
    write_csv(output, final_rows)
    print(f"[search] saved {len(final_rows)} articles -> {output}")


def parse_query_from_request(url: str, post_text: str | None) -> dict[str, str]:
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
    if not article_url:
        return None
    q = parse_query_from_request(article_url, None)
    biz = q.get("__biz", "")
    mid = q.get("mid", q.get("appmsgid", ""))
    idx = q.get("idx", "1")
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
        print("[hint] HAR 中没有可解析的 appmsgstat.read_num。普通匿名桌面网页通常不会返回该统计；请确认 HAR 是在正常登录的微信客户端/微信内置浏览器打开文章时导出的，且 HAR 包含响应正文。", file=sys.stderr)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    fields = ["account", "title", "views", "publish_time", "article_url", "source", "view_status", "captured_at", "digest"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fields})


def main() -> int:
    parser = argparse.ArgumentParser(description="WeChat OA title + read-count collector (free/local)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_search = sub.add_parser("search", help="Search public Sogou Weixin results and collect title/article URLs")
    p_search.add_argument("--query", action="append", required=True, help="Search keyword/account name; repeatable")
    p_search.add_argument("--account", default="", help="Optional exact/partial account-name filter")
    p_search.add_argument("--pages", type=int, default=2)
    p_search.add_argument("--delay", type=float, default=2.0)
    p_search.add_argument("--out", type=Path, default=Path("articles.csv"))

    p_merge = sub.add_parser("merge-har", help="Extract read_num from a locally exported HAR and merge with article CSV")
    p_merge.add_argument("--csv", type=Path, required=True)
    p_merge.add_argument("--har", type=Path, required=True)
    p_merge.add_argument("--out", type=Path, default=Path("articles_with_views.csv"))

    args = parser.parse_args()
    try:
        if args.command == "search":
            search_accounts(args.query, args.account, args.pages, args.out, args.delay)
        elif args.command == "merge-har":
            merge_har(args.csv, args.har, args.out)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
