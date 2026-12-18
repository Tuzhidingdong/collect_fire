"""Automate the WeChat in-app browser search -> Official Account profile -> articles.

VERIFIED UI VARIANT: 成核生长 (2026-12-18, Weixin 4.x on Windows)
----------------------------------------------------------------
Flow verified end-to-end against the real client:
  1. click the magnifier at the left edge of ``LocationBarView``;
  2. the ``OmniboxViewViews`` edit receives focus; set the account name and Enter;
  3. the result page shows a 账号 block; click the account avatar
     (``account-header-icon``) - NOT an article card;
  4. the profile page exposes tabs 全部/贴图/文章/视频号;
  5. the 文章 tab lists article cards whose accessible name already contains
     ``阅读 N`` / ``赞 N`` / ``在看 N`` counters.

Other Official Accounts may render a different profile layout (tabs, card
classes or counters). The collector therefore detects structure at runtime and
reports what it found instead of assuming the 成核生长 layout. It never opens
chat/moments/video results and only reads the article-browser window (WeChatAppEx).

Everything stays local: no uploads, no HAR, no cookies, no chat content.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import db
from .models import (
    ArticleRecord,
    Availability,
    METRIC_NAMES,
    MetricReading,
    ObservationBatch,
    elapsed_hours,
    stable_article_id,
    utc_now_iso,
)

UIA_SOURCE = "wechat_inapp_uia"
DEFAULT_STATE = Path("data/wechat_profile_seen.json")

_SPACE = r"[\s\u2004\u2005\u00a0]*"
_COUNTER_RE = {
    "views": re.compile(r"阅读" + _SPACE + r"(10万\+|[0-9][0-9,]*)"),
    "likes": re.compile(r"(?<!点)赞" + _SPACE + r"([0-9][0-9,]*)"),
    "wow": re.compile(r"在看" + _SPACE + r"([0-9][0-9,]*)"),
    "shares": re.compile(r"(?:分享|转发)" + _SPACE + r"([0-9][0-9,]*)"),
    "favorites": re.compile(r"收藏" + _SPACE + r"([0-9][0-9,]*)"),
}
_TITLE_CUT_RE = re.compile(r"(阅读|赞|在看|分享|转发|收藏)" + _SPACE + r"[0-9１０万]")

# Documented UI variants. Only 成核生长 is verified; others are best-effort.
PROFILE_UI_VARIANTS: dict[str, dict] = {
    "成核生长": {
        "verified": True,
        "tabs": ["全部", "贴图", "文章", "视频号"],
        "article_card_class": "js_article_card",
        "counter_in_card_name": True,
        "note": "verified 2026-12-18; counters are part of the card accessible name",
    },
    "芯的未来": {
        "verified": True,
        "tabs": ["全部", "贴图", "文章", "视频号"],
        "article_card_class": "article-item article-item__image-content / js_article_card / first_item article_item",
        "counter_in_card_name": True,
        "note": "verified 2026-12-18; card class differs from 成核生长, same counter-in-name pattern",
    },
}


def is_article_card(control_type: str, class_name: str, name: str) -> bool:
    """Generic article-card predicate across the observed account layouts."""
    return (
        control_type == "ButtonControl"
        and "阅读" in (name or "")
        and "article" in (class_name or "").lower()
    )


def parse_article_card(name: str) -> dict:
    """Parse one article card accessible name into title + metric readings.

    Example: ``"标题 阅读\u200617 赞\u20062 2个朋友赞"``.
    Missing counters are ``not_visible`` with NULL value (never 0).
    """
    text = (name or "").strip()
    readings: dict[str, MetricReading] = {}
    for metric in METRIC_NAMES:
        pattern = _COUNTER_RE[metric]
        match = pattern.search(text)
        if not match:
            readings[metric] = MetricReading(
                metric=metric, availability=Availability.NOT_VISIBLE,
                value=None, source=UIA_SOURCE,
            )
            continue
        raw = match.group(1)
        if "10万+" in raw:
            readings[metric] = MetricReading(
                metric=metric, availability=Availability.CENSORED,
                value=None, display_value="10万+", source=UIA_SOURCE,
            )
        else:
            readings[metric] = MetricReading(
                metric=metric, availability=Availability.CAPTURED,
                value=int(raw.replace(",", "")), display_value=raw, source=UIA_SOURCE,
            )
    cut = _TITLE_CUT_RE.search(text)
    title = (text[: cut.start()] if cut else text).strip(" \u2004\u2005-|")
    return {"title": title, "raw": text, "readings": readings}


def card_identity(name: str) -> str:
    return re.sub(r"\s+", "", parse_article_card(name)["title"]).casefold()


@dataclass
class ProfileCollection:
    account: str
    hwnd: int
    cards: list[dict] = field(default_factory=list)
    save_error: str = ""
    ui_variant: dict = field(default_factory=dict)
    started_at: str = ""
    finished_at: str = ""

    def as_dict(self) -> dict:
        return {
            "account": self.account,
            "hwnd": self.hwnd,
            "cards": len(self.cards),
            "with_views": sum(1 for c in self.cards if c["readings"]["views"].value is not None),
            "censored_views": sum(1 for c in self.cards if c["readings"]["views"].availability is Availability.CENSORED),
            "save_error": self.save_error,
            "ui_variant": self.ui_variant,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


# ---------------------------------------------------------------------------
# UIA navigation helpers (scoped to the explicitly supplied article window)
# ---------------------------------------------------------------------------


def _require_uia():
    import uiautomation as auto

    return auto


def _find(control, predicate, max_depth: int = 22):
    if predicate(control):
        return control
    if max_depth <= 0:
        return None
    for child in control.GetChildren():
        found = _find(child, predicate, max_depth - 1)
        if found is not None:
            return found
    return None


def focus_search(hwnd: int) -> bool:
    """Click the magnifier at the left edge of LocationBarView and verify focus."""
    auto = _require_uia()
    window = auto.ControlFromHandle(int(hwnd))
    window.SetActive()
    time.sleep(0.4)
    location = _find(window, lambda c: c.ClassName == "LocationBarView")
    if location is None:
        return False
    rect = location.BoundingRectangle
    auto.Click(rect.left + 10, rect.top + 15)
    time.sleep(0.8)
    focused = auto.GetFocusedControl()
    if focused is None:
        return False
    if focused.ClassName == "OmniboxViewViews":
        return True
    # On some pages the focused omnibox proxy reports an empty class name; verify
    # by geometry that the focused edit is inside the location bar.
    if focused.ControlTypeName == "EditControl":
        frect = focused.BoundingRectangle
        return bool(
            frect.right > rect.left and frect.left < rect.right
            and frect.bottom > rect.top and frect.top < rect.bottom
        )
    return False


def submit_account_search(hwnd: int, account: str) -> bool:
    auto = _require_uia()
    if not focus_search(hwnd):
        return False
    focused = auto.GetFocusedControl()
    focused.GetValuePattern().SetValue(account)
    time.sleep(0.3)
    auto.SendKeys("{Enter}")
    time.sleep(3.5)
    return True


def open_account_profile(hwnd: int, account: str, *, timeout_s: float = 15.0) -> bool:
    """Click the 公众号 account entry (avatar), never an article/chat/moments entry."""
    auto = _require_uia()
    window = auto.ControlFromHandle(int(hwnd))
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        avatar = _find(
            window,
            lambda c: c.ClassName == "account-header-icon" and not c.IsOffscreen,
        )
        if avatar is not None:
            avatar.Click()
            time.sleep(3.0)
            return True
        # Fallback: the account header button (contains name + 公众号).
        header = _find(
            window,
            lambda c: c.ControlTypeName == "ButtonControl"
            and c.ClassName == "header-detail"
            and account in (c.Name or ""),
        )
        if header is not None:
            header.Click()
            time.sleep(3.0)
            return True
        time.sleep(0.5)
    return False


def open_articles_tab(hwnd: int, *, timeout_s: float = 10.0) -> bool:
    auto = _require_uia()
    window = auto.ControlFromHandle(int(hwnd))
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        tab = _find(
            window,
            lambda c: c.ControlTypeName == "TabItemControl"
            and c.Name == "文章"
            and not c.IsOffscreen
            and c.BoundingRectangle.width() > 0,
        )
        if tab is not None:
            tab.Click()
            time.sleep(2.0)
            return True
        time.sleep(0.5)
    return False


def wait_for_cards(hwnd: int, *, timeout_s: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _article_cards(hwnd):
            return True
        time.sleep(0.5)
    return False


def _article_cards(hwnd: int) -> list[str]:
    window = _require_uia().ControlFromHandle(int(hwnd))
    names: list[str] = []

    def scan(control, depth: int) -> None:
        if depth > 26:
            return
        for child in control.GetChildren():
            try:
                if is_article_card(
                    child.ControlTypeName, child.ClassName or "", child.Name or ""
                ):
                    names.append(child.Name)
            except Exception:
                pass
            scan(child, depth + 1)

    scan(window, 0)
    return names


def scroll_profile(hwnd: int, times: int = 3) -> None:
    auto = _require_uia()
    window = auto.ControlFromHandle(int(hwnd))
    rect = window.BoundingRectangle
    auto.SetCursorPos((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
    for _ in range(max(times, 0)):
        auto.WheelDown(3, waitTime=0.8)


def collect_account_profile(
    hwnd: int,
    account: str,
    *,
    db_path: str | Path | None = None,
    max_scrolls: int = 8,
    state_path: str | Path | None = DEFAULT_STATE,
) -> ProfileCollection:
    """Search an account and collect its 文章 tab cards with real visible counters."""
    result = ProfileCollection(account=account, hwnd=int(hwnd))
    result.started_at = utc_now_iso()
    result.ui_variant = PROFILE_UI_VARIANTS.get(
        account, {"verified": False, "note": "best-effort: structure detected at runtime"}
    )
    if not submit_account_search(hwnd, account):
        result.save_error = "search_box_not_focusable"
        result.finished_at = utc_now_iso()
        return result
    if not open_account_profile(hwnd, account):
        result.save_error = "account_entry_not_found"
        result.finished_at = utc_now_iso()
        return result
    has_tab = open_articles_tab(hwnd)
    result.ui_variant = dict(result.ui_variant, articles_tab_found=has_tab)
    result.ui_variant["cards_visible"] = wait_for_cards(hwnd)

    seen: dict[str, dict] = {}
    last_count, stable = -1, 0
    for _ in range(max(max_scrolls, 1)):
        for name in _article_cards(hwnd):
            parsed = parse_article_card(name)
            key = card_identity(name)
            if key and key not in seen:
                seen[key] = parsed
        count = len(seen)
        if count == last_count:
            stable += 1
            if stable >= 2:
                break
        else:
            stable = 0
        last_count = count
        scroll_profile(hwnd, 2)
    result.cards = list(seen.values())
    result.finished_at = utc_now_iso()

    if db_path is not None:
        try:
            _save_cards(Path(db_path), account, result.cards, state_path)
        except Exception as exc:  # noqa: BLE001 - keep collection data even if save fails
            result.save_error = f"{type(exc).__name__}: {exc}"
    return result


def _save_cards(db_path: Path, account: str, cards: list[dict], state_path: str | Path | None) -> None:
    conn = db.connect(db_path)
    try:
        db.init_schema(conn)
        captured_at = utc_now_iso()
        state = {}
        state_file = Path(state_path) if state_path else None
        if state_file and state_file.exists():
            state = json.loads(state_file.read_text(encoding="utf-8"))
        account_state = state.setdefault(account, {})
        for card in cards:
            title = card["title"]
            article_id = stable_article_id(account, title, "")
            db.upsert_article(conn, ArticleRecord(
                article_id=article_id, account=account, title=title,
                content_status="not_found", discovered_at=captured_at,
            ))
            readings = card["readings"]
            db.record_observation(conn, ObservationBatch(
                article_id=article_id, captured_at=captured_at,
                readings=[readings[m] for m in METRIC_NAMES],
                match_status="profile_card",
                elapsed_hours=None,
            ))
            account_state[title] = {
                "captured_at": captured_at,
                "views": readings["views"].value,
            }
        if state_file:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        conn.close()
