"""Collect visible article cards from a WeChat in-app article-browser window.

The collector is intentionally scoped to WeChatAppEx only. It never targets the
WeChat main process, chats, contacts, messages, or login/security prompts.
"""
from __future__ import annotations

import csv
import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from . import db
from .models import (
    ArticleRecord,
    Availability,
    METRIC_NAMES,
    MetricReading,
    ObservationBatch,
    elapsed_hours,
    normalize_account_name,
    stable_article_id,
    utc_now_iso,
)

UIA_SOURCE = "wechat_inapp_uia"
DEFAULT_STATE = Path("data/wechat_profile_seen.json")
DEFAULT_ACCOUNTS = Path(__file__).resolve().parents[1] / "data" / "accounts.csv"

_SPACE = r"[\s\u2004\u2005\u00a0]*"
_COUNTER_RE = {
    "views": re.compile(r"阅读" + _SPACE + r"(10万\+|[0-9][0-9,]*)"),
    "likes": re.compile(r"(?<!点)赞" + _SPACE + r"([0-9][0-9,]*)"),
    "wow": re.compile(r"在看" + _SPACE + r"([0-9][0-9,]*)"),
    "shares": re.compile(r"(?:分享|转发)" + _SPACE + r"([0-9][0-9,]*)"),
    "favorites": re.compile(r"收藏" + _SPACE + r"([0-9][0-9,]*)"),
}
_TITLE_CUT_RE = re.compile(r"(阅读|赞|在看|分享|转发|收藏)" + _SPACE + r"[0-9１０万]")
_PUBLISH_TIME_RE = re.compile(
    r"(?P<iso>(?<!\d)\d{4}-\d{1,2}-\d{1,2}(?!\d))"
    r"|(?P<full_cn>(?<!\d)\d{4}年\d{1,2}月\d{1,2}日?)"
    r"|(?P<month_day>(?<!\d)\d{1,2}月\d{1,2}日)"
    r"|(?P<yesterday>昨天)"
    r"|(?P<days>\d+天前)"
    r"|(?P<hours>\d+小时前)"
)

SAFETY_PROMPTS = (
    "验证码", "安全验证", "请完成验证", "拖动滑块", "操作频繁",
    "访问过于频繁", "环境异常", "登录后继续", "请先登录", "请登录",
    "登录验证", "当前访问受限", "账号存在风险", "异常访问",
    "无法完成访问",
)

# Documented UI variants. Only these layouts have been observed in the current client.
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
        "note": "verified 2026-12-18; card class differs, counter-in-name pattern is the same",
    },
}


def is_article_card(control_type: str, class_name: str, name: str) -> bool:
    """Generic article-card predicate across the observed account layouts."""
    return (
        control_type == "ButtonControl"
        and "阅读" in (name or "")
        and "article" in (class_name or "").lower()
    )


def parse_publish_time(text: str, *, now: datetime | None = None) -> str:
    """Parse visible WeChat publication labels into YYYY-MM-DD; unknown stays empty."""
    match = _PUBLISH_TIME_RE.search(text or "")
    if not match:
        return ""
    reference = now or datetime.now().astimezone()
    today = reference.date()

    try:
        if match.group("iso"):
            return date.fromisoformat(match.group("iso")).isoformat()
        if match.group("full_cn"):
            value = match.group("full_cn").removesuffix("日")
            year_text, month_text, day_text = re.match(
                r"(\d{4})年(\d{1,2})月(\d{1,2})", value
            ).groups()
            return date(int(year_text), int(month_text), int(day_text)).isoformat()
        if match.group("month_day"):
            month_text, day_text = re.match(
                r"(\d{1,2})月(\d{1,2})日", match.group("month_day")
            ).groups()
            month, day = int(month_text), int(day_text)
            year = today.year
            candidate = date(year, month, day)
            if candidate > today:
                candidate = date(year - 1, month, day)
            return candidate.isoformat()
        if match.group("yesterday"):
            return (today - timedelta(days=1)).isoformat()
        if match.group("days"):
            amount = int(re.match(r"(\d+)天前", match.group("days")).group(1))
            return (today - timedelta(days=amount)).isoformat()
        if match.group("hours"):
            amount = int(re.match(r"(\d+)小时前", match.group("hours")).group(1))
            return (reference - timedelta(hours=amount)).date().isoformat()
    except (ValueError, TypeError):
        return ""
    return ""


def parse_article_card(name: str, *, now: datetime | None = None) -> dict:
    """Parse one card's title, publication day, and visible metric readings."""
    text = (name or "").strip()
    publish_match = _PUBLISH_TIME_RE.search(text)
    publish_time = parse_publish_time(text, now=now)

    title_source = text
    if publish_match:
        title_source = (
            title_source[:publish_match.start()] + " " + title_source[publish_match.end():]
        )

    readings: dict[str, MetricReading] = {}
    for metric in METRIC_NAMES:
        match = _COUNTER_RE[metric].search(text)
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

    cut = _TITLE_CUT_RE.search(title_source)
    title = (title_source[:cut.start()] if cut else title_source).strip(" \u2004\u2005-|")
    return {
        "title": title,
        "publish_time": publish_time,
        "raw": text,
        "readings": readings,
    }


def card_identity(name: str) -> str:
    return re.sub(r"\s+", "", parse_article_card(name)["title"]).casefold()


@dataclass
class ProfileCollection:
    account: str
    hwnd: int
    cards: list[dict] = field(default_factory=list)
    save_error: str = ""
    status: str = "failed"
    ui_variant: dict = field(default_factory=dict)
    started_at: str = ""
    finished_at: str = ""

    def as_dict(self) -> dict:
        return {
            "account": self.account,
            "hwnd": self.hwnd,
            "status": self.status,
            "cards": len(self.cards),
            "with_views": sum(1 for c in self.cards if c["readings"]["views"].value is not None),
            "censored_views": sum(1 for c in self.cards if c["readings"]["views"].availability is Availability.CENSORED),
            "save_error": self.save_error,
            "ui_variant": self.ui_variant,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


# ---------------------------------------------------------------------------
# UIA helpers. Every UIA operation is re-scoped to the embedded article browser.
# ---------------------------------------------------------------------------


def _require_uia():
    import uiautomation as auto

    return auto


def _article_window(hwnd: int):
    """Return a verified WeChatAppEx window; reject the main Weixin process."""
    from .uia import verify_window

    identity = verify_window(int(hwnd))
    if identity.get("process", "").casefold() != "wechatappex.exe":
        raise RuntimeError(
            f"refusing HWND {hwnd}: article collection requires WeChatAppEx.exe, "
            f"got {identity.get('process')!r}"
        )
    return _require_uia().ControlFromHandle(int(hwnd))


def _walk_controls(control, *, max_depth: int = 22):
    def walk(node, depth):
        if depth > max_depth:
            return
        yield node
        try:
            children = node.GetChildren()
        except Exception:
            return
        for child in children:
            yield from walk(child, depth + 1)

    yield from walk(control, 0)


def _find(control, predicate, max_depth: int = 22):
    for candidate in _walk_controls(control, max_depth=max_depth):
        try:
            if predicate(candidate):
                return candidate
        except Exception:
            continue
    return None


def _is_offscreen(control) -> bool:
    try:
        return bool(control.IsOffscreen)
    except Exception:
        return True


def _safe_attr(control, name: str, default=""):
    try:
        return getattr(control, name)
    except Exception:
        return default


def _control_labels(control) -> list[str]:
    labels = []
    for attr in ("Name", "HelpText", "ItemStatus", "Title"):
        try:
            value = getattr(control, attr)
        except Exception:
            continue
        if value:
            labels.append(str(value))
    try:
        value = control.GetValuePattern().Value
        if value:
            labels.append(str(value))
    except Exception:
        pass
    return labels


def _control_matches_account(control, account: str) -> bool:
    target = normalize_account_name(account)
    return bool(target) and any(
        normalize_account_name(label) == target for label in _control_labels(control)
    )


def _matching_avatar_ancestors(avatar, window, account: str) -> bool:
    parent = avatar
    for _ in range(6):
        try:
            parent = parent.GetParentControl()
        except Exception:
            return False
        if parent is None or parent == window:
            return False
        if _control_matches_account(parent, account):
            return True
    return False


def _is_descendant(control, ancestor) -> bool:
    parent = control
    for _ in range(8):
        try:
            parent = parent.GetParentControl()
        except Exception:
            return False
        if parent is None:
            return False
        if parent is ancestor or parent == ancestor:
            return True
    return False


def focus_search(hwnd: int) -> bool:
    """Focus the in-app browser's search control, never another WeChat window."""
    auto = _require_uia()
    window = _article_window(hwnd)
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


def detect_profile_safety_prompt(hwnd: int) -> str:
    """Return a visible login/CAPTCHA/security prompt; never attempt to dismiss it."""
    from .uia import read_scoped_text

    _article_window(hwnd)
    visible_text = "\n".join(read_scoped_text(int(hwnd)))
    for prompt in SAFETY_PROMPTS:
        if prompt in visible_text:
            return prompt
    return ""


def open_account_profile(hwnd: int, account: str, *, timeout_s: float = 15.0) -> str:
    """Open only one uniquely identified exact account entry.

    Returns opened or account_mismatch. A missing or ambiguous exact match is
    fail-closed: no account/avatar control is clicked.
    """
    window = _article_window(hwnd)
    deadline = time.monotonic() + timeout_s
    target = normalize_account_name(account)

    while time.monotonic() < deadline:
        if detect_profile_safety_prompt(hwnd):
            return "blocked"

        controls = list(_walk_controls(window))
        headers = [
            control for control in controls
            if _safe_attr(control, "ClassName") == "header-detail"
            and _safe_attr(control, "ControlTypeName") == "ButtonControl"
            and not _is_offscreen(control)
        ]
        exact_headers = [
            control for control in headers
            if _control_matches_account(control, target)
        ]

        # Some layouts expose only the avatar. It is clickable only when its own
        # accessible title or a nearby ancestor title exactly matches the account.
        avatars = [
            control for control in controls
            if _safe_attr(control, "ClassName") == "account-header-icon"
            and not _is_offscreen(control)
        ]
        exact_avatars = [
            avatar for avatar in avatars
            if _control_matches_account(avatar, target)
            or _matching_avatar_ancestors(avatar, window, target)
        ]

        if len(exact_headers) > 1:
            return "account_mismatch"
        if len(exact_headers) == 1:
            header = exact_headers[0]
            external_matches = [
                avatar for avatar in exact_avatars
                if not _is_descendant(avatar, header)
            ]
            if external_matches:
                return "account_mismatch"
            header_avatars = [
                avatar for avatar in exact_avatars
                if _is_descendant(avatar, header)
            ]
            if len(header_avatars) > 1:
                return "account_mismatch"
            # Use the validated avatar when present, otherwise the validated header.
            (header_avatars[0] if header_avatars else header).Click()
            time.sleep(3.0)
            return "opened"

        if len(exact_avatars) > 1:
            return "account_mismatch"
        if len(exact_avatars) == 1:
            exact_avatars[0].Click()
            time.sleep(3.0)
            return "opened"

        time.sleep(0.5)

    return "account_mismatch"


def open_articles_tab(hwnd: int, *, timeout_s: float = 10.0) -> bool:
    window = _article_window(hwnd)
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
    window = _article_window(hwnd)
    names: list[str] = []
    for child in _walk_controls(window, max_depth=26):
        try:
            if is_article_card(
                child.ControlTypeName, child.ClassName or "", child.Name or ""
            ):
                names.append(child.Name)
        except Exception:
            pass
    return names


def scroll_profile(hwnd: int, times: int = 3) -> None:
    auto = _require_uia()
    window = _article_window(hwnd)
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
    """Search and collect one public account, failing closed on identity or gates."""
    result = ProfileCollection(account=account, hwnd=int(hwnd))
    result.started_at = utc_now_iso()
    result.ui_variant = PROFILE_UI_VARIANTS.get(
        account, {"verified": False, "note": "best-effort: structure detected at runtime"}
    )

    try:
        _article_window(hwnd)
        prompt = detect_profile_safety_prompt(hwnd)
        if prompt:
            result.status = "blocked"
            result.save_error = f"safety_prompt:{prompt}"
            return result

        if not submit_account_search(hwnd, account):
            result.status = "failed"
            result.save_error = "search_box_not_focusable"
            return result

        prompt = detect_profile_safety_prompt(hwnd)
        if prompt:
            result.status = "blocked"
            result.save_error = f"safety_prompt:{prompt}"
            return result

        open_status = open_account_profile(hwnd, account)
        if open_status != "opened":
            result.status = "blocked" if open_status == "blocked" else "account_mismatch"
            result.save_error = open_status
            return result

        prompt = detect_profile_safety_prompt(hwnd)
        if prompt:
            result.status = "blocked"
            result.save_error = f"safety_prompt:{prompt}"
            return result

        has_tab = open_articles_tab(hwnd)
        result.ui_variant = dict(result.ui_variant, articles_tab_found=has_tab)
        if not has_tab:
            result.status = "failed"
            result.save_error = "articles_tab_not_found"
            return result
        result.ui_variant["cards_visible"] = wait_for_cards(hwnd)

        seen: dict[str, dict] = {}
        last_count, stable = -1, 0
        for _ in range(max(max_scrolls, 1)):
            for name in _article_cards(hwnd):
                parsed = parse_article_card(name)
                key = re.sub(r"\s+", "", parsed["title"]).casefold()
                if key and key not in seen:
                    seen[key] = parsed

            prompt = detect_profile_safety_prompt(hwnd)
            if prompt:
                result.status = "blocked"
                result.save_error = f"safety_prompt:{prompt}"
                break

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
        if result.status != "blocked":
            result.status = "completed" if result.cards else "failed"
            if not result.cards:
                result.save_error = "no_article_cards_found"
    except Exception as exc:
        result.status = "failed"
        result.save_error = f"{type(exc).__name__}: {exc}"
    finally:
        result.finished_at = utc_now_iso()

    if db_path is not None and result.cards:
        try:
            _save_cards(Path(db_path), account, result.cards, state_path)
        except Exception as exc:  # noqa: BLE001
            result.save_error = f"{type(exc).__name__}: {exc}"
            result.status = "failed"
    return result


def _load_account_categories(path: Path = DEFAULT_ACCOUNTS) -> dict[str, str]:
    """Load the account -> domain/category mapping from the local allowlist."""
    categories: dict[str, str] = {}
    if not path.exists():
        return categories
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            account_name = row.get("account", "")
            category = (row.get("domain") or row.get("category") or "").strip()
            if not account_name.strip() or not category:
                continue
            categories[normalize_account_name(account_name)] = category
            for alias in (row.get("aliases") or "").split(";"):
                if alias.strip():
                    categories[normalize_account_name(alias)] = category
    return categories


def _date_completeness(value: str | None) -> tuple[int, int]:
    text = (value or "").strip()
    if not text:
        return (0, 0)
    has_time = int(bool(re.search(r"[T ]\d{1,2}:\d{2}", text)))
    return (1 + has_time, len(text))


def _save_cards(
    db_path: Path,
    account: str,
    cards: list[dict],
    state_path: str | Path | None,
) -> None:
    conn = db.connect(db_path)
    try:
        db.init_schema(conn)
        captured_at = utc_now_iso()
        categories = _load_account_categories()
        category = categories.get(normalize_account_name(account), "")
        state = {}
        state_file = Path(state_path) if state_path else None
        if state_file and state_file.exists():
            state = json.loads(state_file.read_text(encoding="utf-8"))
        account_state = state.setdefault(account, {})

        for card in cards:
            title = card["title"]
            observed_publish_time = card.get("publish_time") or ""
            existing = db.find_articles_by_account_title(conn, account, title)
            existing_row = max(
                existing,
                key=lambda row: _date_completeness(row["publish_time"]),
                default=None,
            )

            if existing_row is not None:
                article_id = existing_row["article_id"]
                existing_publish_time = existing_row["publish_time"] or ""
                publish_time = (
                    existing_publish_time
                    if _date_completeness(existing_publish_time)
                    >= _date_completeness(observed_publish_time)
                    else observed_publish_time
                )
            else:
                publish_time = observed_publish_time
                article_id = stable_article_id(account, title, publish_time)

            db.upsert_article(conn, ArticleRecord(
                article_id=article_id,
                account=account,
                title=title,
                publish_time=publish_time,
                category=category,
                content_status="not_found",
                discovered_at=captured_at,
            ))

            readings = card["readings"]
            db.record_observation(conn, ObservationBatch(
                article_id=article_id,
                captured_at=captured_at,
                readings=[readings[metric] for metric in METRIC_NAMES],
                match_status="profile_card",
                elapsed_hours=elapsed_hours(publish_time, captured_at),
            ))
            account_state[title] = {
                "captured_at": captured_at,
                "publish_time": publish_time,
                "views": readings["views"].value,
            }

        if state_file:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text(
                json.dumps(state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
    finally:
        conn.close()
