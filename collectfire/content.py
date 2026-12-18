"""Fetch public WeChat article content with the installed system Edge.

Only public article pages are opened. CAPTCHA / login / environment gates are
reported as ``blocked`` and never bypassed.
"""
from __future__ import annotations

import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterator

from .textstats import image_count, paragraph_count, summarize_text, word_count

BLOCK_URL_MARKERS = ("wappoc_appmsgcaptcha", "antispider", "captcha")
BLOCK_TEXT_MARKERS = (
    "环境异常", "验证码", "请在微信客户端打开链接", "该内容已被发布者删除",
    "此内容因违规无法查看", "访问过于频繁",
)
CONTENT_SOURCE = "wechat_public_article_edge"


@dataclass
class ContentResult:
    url: str
    final_url: str = ""
    status: str = "failed"           # captured | blocked | failed | not_found
    title: str = ""
    account: str = ""
    publish_time: str = ""
    content: str = ""
    content_html_len: int = 0
    summary: str = ""
    words: int = 0
    paragraphs: int = 0
    images: int = 0
    open_ms: float = 0.0
    read_ms: float = 0.0
    error: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def captured(self) -> bool:
        return self.status == "captured"


def _clean(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def epoch_to_local(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), timezone.utc).astimezone().strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def parse_publish_time(html_text: str, visible_text: str = "") -> str:
    patterns = [
        r"var\s+ct\s*=\s*[\"'](\d{9,})[\"']",
        r"var\s+create_time\s*=\s*[\"'](\d{9,})[\"']",
        r"\"publish_time\"\s*:\s*\"?(\d{9,})",
    ]
    for pattern in patterns:
        match = re.search(pattern, html_text or "")
        if match:
            return epoch_to_local(int(match.group(1)))
    for pattern in (
        r"var\s+createTime\s*=\s*['\"]([^'\"]+)['\"]",
        r"publish_time\s*=\s*['\"]([^'\"]+)['\"]",
    ):
        match = re.search(pattern, html_text or "")
        if match:
            return _clean(match.group(1))
    date_match = re.search(r"(20\d{2})[年\-/](\d{1,2})[月\-/](\d{1,2})", visible_text or "")
    if date_match:
        y, m, d = (int(x) for x in date_match.groups())
        return f"{y:04d}-{m:02d}-{d:02d}"
    return ""


def detect_block(final_url: str, body_text: str) -> str:
    lowered = (final_url or "").lower()
    for marker in BLOCK_URL_MARKERS:
        if marker in lowered:
            return f"blocked_url:{marker}"
    for marker in BLOCK_TEXT_MARKERS:
        if marker in (body_text or ""):
            return f"blocked_text:{marker}"
    return ""


class ContentFetcher:
    """Reusable Playwright Edge session for public article pages."""

    def __init__(self, *, headless: bool = True, timeout_ms: int = 60_000) -> None:
        self.headless = headless
        self.timeout_ms = timeout_ms
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None

    def __enter__(self) -> "ContentFetcher":
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            channel="msedge", headless=self.headless, timeout=self.timeout_ms
        )
        self._context = self._browser.new_context(locale="zh-CN")
        self._page = self._context.new_page()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        for closer in (self._context, self._browser):
            try:
                if closer is not None:
                    closer.close()
            except Exception:
                pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass

    def fetch(self, url: str) -> ContentResult:
        result = ContentResult(url=url)
        if self._page is None:
            raise RuntimeError("ContentFetcher must be used as a context manager")
        page = self._page
        open_start = time.perf_counter()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            result.open_ms = round((time.perf_counter() - open_start) * 1000, 1)
            result.final_url = page.url
            read_start = time.perf_counter()
            try:
                page.wait_for_selector("#js_content", timeout=8_000)
            except Exception:
                pass
            body_text = ""
            try:
                body_text = page.inner_text("body")
            except Exception:
                pass
            block = detect_block(page.url, body_text)
            if block:
                result.status = "blocked"
                result.error = block
                result.read_ms = round((time.perf_counter() - read_start) * 1000, 1)
                return result
            title = _clean(page.locator("#activity-name").first.inner_text()) if page.locator("#activity-name").count() else ""
            account = _clean(page.locator("#js_name").first.inner_text()) if page.locator("#js_name").count() else ""
            summary = ""
            if page.locator("meta[name='description']").count():
                summary = _clean(page.locator("meta[name='description']").first.get_attribute("content"))
            content_text = ""
            content_html = ""
            if page.locator("#js_content").count():
                content_text = page.locator("#js_content").first.inner_text()
                content_html = page.locator("#js_content").first.inner_html()
            if not title and not content_text:
                result.status = "not_found"
                result.error = "article_content_not_found"
            else:
                result.status = "captured"
                result.title = title
                result.account = account
                result.publish_time = parse_publish_time(page.content(), body_text)
                result.content = content_text
                result.content_html_len = len(content_html)
                result.summary = summary or summarize_text(content_text)
                result.words = word_count(content_text)
                result.paragraphs = paragraph_count(content_html or content_text)
                result.images = image_count(content_html)
            result.read_ms = round((time.perf_counter() - read_start) * 1000, 1)
            return result
        except Exception as exc:  # noqa: BLE001 - collection boundary
            result.open_ms = result.open_ms or round((time.perf_counter() - open_start) * 1000, 1)
            result.status = "failed"
            result.error = f"{type(exc).__name__}: {exc}"[:300]
            return result


@contextmanager
def content_fetcher(**kwargs) -> Iterator[ContentFetcher]:
    with ContentFetcher(**kwargs) as fetcher:
        yield fetcher


def fetch_article_content(url: str, *, headless: bool = True, timeout_ms: int = 60_000) -> ContentResult:
    with ContentFetcher(headless=headless, timeout_ms=timeout_ms) as fetcher:
        return fetcher.fetch(url)
