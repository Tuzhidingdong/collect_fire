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
    r"|(?P<today>今天)"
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
        if match.group("today"):
            return today.isoformat()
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


def parse_article_card(
    name: str,
    *,
    publish_time_hint: str = "",
    card_class: str = "",
    now: datetime | None = None,
) -> dict:
    """Parse one card's title, publication day, and visible metric readings."""
    text = (name or "").strip()
    publish_match = _PUBLISH_TIME_RE.search(text)
    publish_time = parse_publish_time(text, now=now) or parse_publish_time(
        publish_time_hint, now=now
    )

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
        "slot_position": None,
        "slot_type": "",
        "card_class": str(card_class or ""),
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


class BackgroundActionUnsupported(RuntimeError):
    """Raised when an action cannot be completed without taking foreground focus."""

    def __init__(self) -> None:
        super().__init__("background_action_unsupported")


def _native_hwnd(control) -> int:
    value = _safe_attr(control, "NativeWindowHandle", 0)
    try:
        handle = int(value or 0)
    except (TypeError, ValueError):
        handle = 0
    if not handle:
        try:
            handle = int(control.GetNativeWindowHandle() or 0)
        except Exception:
            handle = 0
    return handle


def _post_message(hwnd: int, message: int, wparam: int = 0, lparam: int = 0) -> bool:
    """Post a Win32 message without activating or moving the target window."""
    if not hwnd:
        return False
    try:
        import ctypes

        return bool(
            ctypes.windll.user32.PostMessageW(
                ctypes.c_void_p(int(hwnd)), int(message), ctypes.c_size_t(wparam),
                ctypes.c_ssize_t(lparam),
            )
        )
    except Exception:
        return False


def _top_level_control(control):
    current = control
    for _ in range(32):
        try:
            parent = current.GetParentControl()
        except Exception:
            break
        if parent is None or parent is current:
            break
        current = parent
    return current


def _activate_control(control, *, background: bool = False) -> bool:
    """Activate through UIA patterns/messages; Click fallback uses foreground input."""
    for getter_name, action_names in (
        ("GetInvokePattern", ("Invoke",)),
        ("GetSelectionItemPattern", ("Select", "AddToSelection")),
    ):
        try:
            pattern = getattr(control, getter_name)()
        except Exception:
            continue
        for action_name in action_names:
            try:
                getattr(pattern, action_name)()
                return True
            except Exception:
                continue

    handle = _native_hwnd(control)
    if handle:
        try:
            import ctypes
            from ctypes import wintypes

            rect = control.BoundingRectangle
            point = wintypes.POINT(
                (int(rect.left) + int(rect.right)) // 2,
                (int(rect.top) + int(rect.bottom)) // 2,
            )
            ctypes.windll.user32.ScreenToClient(
                ctypes.c_void_p(handle), ctypes.byref(point)
            )
            lparam = (((int(point.y) & 0xFFFF) << 16) | (int(point.x) & 0xFFFF))
            if (
                _post_message(handle, 0x0201, 0x0001, lparam)
                and _post_message(handle, 0x0202, 0, lparam)
            ):
                return True
        except Exception:
            pass

    if background:
        raise BackgroundActionUnsupported()

    root = _top_level_control(control)
    try:
        root.SetActive()
        control.Click()
        return True
    except Exception as exc:
        raise RuntimeError(f"foreground_action_failed: {type(exc).__name__}: {exc}") from exc


def _click_article_content_for_scroll(window, auto) -> bool:
    """Focus visible article-list whitespace without clicking a card or browser chrome."""
    controls = list(_walk_controls(window, max_depth=24))
    document_rects = []
    card_rects = []
    for control in controls:
        if _is_offscreen(control):
            continue
        rect = _safe_attr(control, "BoundingRectangle", None)
        if rect is None:
            continue
        try:
            left, top = float(rect.left), float(rect.top)
            right, bottom = float(rect.right), float(rect.bottom)
        except (TypeError, ValueError, AttributeError):
            continue
        if right <= left or bottom <= top:
            continue
        control_type = _safe_attr(control, "ControlTypeName", "")
        class_name = _safe_attr(control, "ClassName", "") or ""
        name = _safe_attr(control, "Name", "") or ""
        if control_type == "DocumentControl" or class_name == "DocumentControl":
            document_rects.append(((right - left) * (bottom - top), (left, top, right, bottom)))
        if is_article_card(control_type, class_name, name):
            card_rects.append((left, top, right, bottom))

    if document_rects:
        _, content = max(document_rects, key=lambda item: item[0])
    else:
        rect = _safe_attr(window, "BoundingRectangle", None)
        if rect is None:
            return False
        try:
            left, top, right, bottom = (
                float(rect.left), float(rect.top), float(rect.right), float(rect.bottom)
            )
        except (TypeError, ValueError, AttributeError):
            return False
        top += max(48.0, (bottom - top) * 0.08)
        content = (left, top, right, bottom)

    left, top, right, bottom = content
    if right - left < 32 or bottom - top < 32:
        return False

    def outside_cards(x: float, y: float) -> bool:
        return not any(
            card_left <= x <= card_right and card_top <= y <= card_bottom
            for card_left, card_top, card_right, card_bottom in card_rects
        )

    candidate_y = [(top + bottom) / 2, top + 16, bottom - 16]
    ordered_cards = sorted(card_rects, key=lambda item: item[1])
    for previous, following in zip(ordered_cards, ordered_cards[1:]):
        gap_top, gap_bottom = previous[3], following[1]
        if gap_bottom - gap_top >= 12:
            candidate_y.append((gap_top + gap_bottom) / 2)

    margin = min(16.0, max(6.0, (right - left) * 0.02))
    candidate_x = [right - margin, left + margin, (left + right) / 2]
    for y in candidate_y:
        if y < top + 6 or y > bottom - 6:
            continue
        for x in candidate_x:
            if not (left + 4 <= x <= right - 4) or not outside_cards(x, y):
                continue
            if _safe_click_point(window, int(x), int(y), auto):
                return True
    return False


def _scroll_container(
    window,
    *,
    background: bool = False,
    times: int = 1,
    scroll_method: str = "end",
    scroll_delay: float = 1.5,
) -> bool:
    """Scroll the profile list; foreground defaults to End, background behavior is unchanged."""
    count = max(int(times), 0)
    if count == 0:
        return True

    if background:
        try:
            pattern = window.GetScrollPattern()
            auto = _require_uia()
            amounts = getattr(auto, "ScrollAmount", None)
            vertical = getattr(amounts, "SmallIncrement", 1)
            horizontal = getattr(amounts, "NoAmount", 0)
            for _ in range(count):
                pattern.Scroll(vertical, horizontal)
            return True
        except Exception:
            pass

        handle = _native_hwnd(window)
        if handle:
            wheel_wparam = ((-120 & 0xFFFF) << 16)
            try:
                rect = window.BoundingRectangle
                x = (int(rect.left) + int(rect.right)) // 2
                y = (int(rect.top) + int(rect.bottom)) // 2
                wheel_lparam = ((y & 0xFFFF) << 16) | (x & 0xFFFF)
            except Exception:
                wheel_lparam = 0
            if all(
                _post_message(handle, 0x020A, wheel_wparam, wheel_lparam)
                for _ in range(count)
            ):
                return True
        raise BackgroundActionUnsupported()

    method = str(scroll_method or "").strip().casefold()
    if method not in {"end", "wheel"}:
        raise ValueError("scroll_method must be 'end' or 'wheel'")
    delay = float(scroll_delay)
    if delay < 0:
        raise ValueError("scroll_delay must be >= 0")

    root = _top_level_control(window)
    root.SetActive()
    auto = _require_uia()
    if method == "end":
        if not _click_article_content_for_scroll(window, auto):
            raise RuntimeError("article_list_scroll_focus_not_found")
        auto.SendKeys("{End}")
        if delay:
            time.sleep(delay)
        return True

    rect = window.BoundingRectangle
    auto.SetCursorPos((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
    for _ in range(count):
        auto.WheelDown(3, waitTime=0.8)
    if delay:
        time.sleep(delay)
    return True


def snapshot_wechatappex_hwnds() -> set[int]:
    """Snapshot only WeChatAppEx HWNDs; the Weixin.exe main process is excluded."""
    from .uia import enumerate_weixin_windows

    result: set[int] = set()
    for row in enumerate_weixin_windows():
        if (row.get("process") or "").casefold() != "wechatappex.exe":
            continue
        try:
            hwnd = int(row.get("hwnd") or 0)
        except (TypeError, ValueError):
            continue
        if hwnd > 0:
            result.add(hwnd)
    return result


def _close_new_wechatappex_windows(
    initial_hwnds: set[int] | list[int] | tuple[int, ...],
    *,
    keep_hwnd: int | None = None,
) -> dict:
    """Close only WeChatAppEx windows created after the initial snapshot."""
    from .uia import enumerate_weixin_windows, verify_window

    protected = {int(hwnd) for hwnd in initial_hwnds}
    if keep_hwnd:
        protected.add(int(keep_hwnd))
    closed: list[int] = []
    errors: list[dict] = []

    for row in enumerate_weixin_windows():
        if (row.get("process") or "").casefold() != "wechatappex.exe":
            continue
        try:
            hwnd = int(row.get("hwnd") or 0)
        except (TypeError, ValueError):
            continue
        if hwnd <= 0 or hwnd in protected:
            continue

        try:
            identity = verify_window(hwnd)
        except Exception as exc:
            errors.append({"hwnd": hwnd, "error": f"verify_failed:{type(exc).__name__}"})
            continue
        if (identity.get("process") or "").casefold() != "wechatappex.exe":
            continue

        closed_by_pattern = False
        try:
            window = _require_uia().ControlFromHandle(hwnd)
            window.GetWindowPattern().Close()
            closed_by_pattern = True
        except Exception:
            pass

        if closed_by_pattern or _post_message(hwnd, 0x0010, 0, 0):
            closed.append(hwnd)
        else:
            errors.append({"hwnd": hwnd, "error": "close_failed"})
    return {"closed_hwnds": closed, "errors": errors}


def _root_window_hwnd(hwnd: int) -> int:
    """Return the native root ancestor of an HWND, falling back to the HWND itself."""
    handle = int(hwnd)
    try:
        import ctypes

        root = ctypes.windll.user32.GetAncestor(ctypes.c_void_p(handle), 2)  # GA_ROOT
        return int(root) if root else handle
    except Exception:
        return handle


def minimize_wechatappex_window(hwnd: int) -> bool:
    """Minimize the verified WeChatAppEx HWND's root window, never Weixin.exe."""
    from .uia import verify_window

    identity = verify_window(int(hwnd))
    if (identity.get("process") or "").casefold() != "wechatappex.exe":
        raise RuntimeError("refusing to minimize a non-WeChatAppEx window")
    try:
        import ctypes

        root_hwnd = _root_window_hwnd(int(hwnd))
        ctypes.windll.user32.ShowWindow(ctypes.c_void_p(root_hwnd), 6)  # SW_MINIMIZE
        return True
    except Exception:
        return False


def profile_failure_limit_reached(
    consecutive_failures: int,
    limit: int = 3,
) -> bool:
    """Return whether the profile batch circuit breaker must stop the batch."""
    return int(consecutive_failures) >= max(int(limit), 1)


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


def _header_matches_account(header, target: str) -> bool:
    """Match a header by its exact nested account label, with strict legacy fallbacks."""
    target_key = normalize_account_name(target)
    if not target_key:
        return False

    text_controls = [
        control
        for control in _walk_controls(header, max_depth=3)
        if control is not header
        and _safe_attr(control, "ControlTypeName") == "TextControl"
    ]
    if any(
        normalize_account_name(_safe_attr(control, "Name", "")) == target_key
        for control in text_controls
    ):
        return True

    header_name = str(_safe_attr(header, "Name", "") or "")
    header_key = normalize_account_name(header_name)
    return (
        header_key == target_key
        or header_key.startswith(f"{target_key}公众号")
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


def _visible_browser_tabs(hwnd: int) -> list:
    """Return visible, non-zero-size Tab panes in left-to-right order."""
    window = _article_window(hwnd)
    tabs: list[tuple[float, object]] = []
    for control in _walk_controls(window, max_depth=18):
        if (
            _safe_attr(control, "ControlTypeName") != "PaneControl"
            or _safe_attr(control, "ClassName") != "Tab"
            or _is_offscreen(control)
        ):
            continue
        rect = _safe_attr(control, "BoundingRectangle", None)
        if rect is None:
            continue
        try:
            width = float(rect.width())
        except Exception:
            try:
                width = float(rect.right) - float(rect.left)
            except Exception:
                continue
        try:
            height = float(rect.height())
        except Exception:
            try:
                height = float(rect.bottom) - float(rect.top)
            except Exception:
                continue
        if width <= 0 or height <= 0:
            continue
        try:
            left = float(rect.left)
        except (TypeError, ValueError, AttributeError):
            continue
        tabs.append((left, control))
    tabs.sort(key=lambda item: item[0])
    return [control for _, control in tabs]


def snapshot_browser_tab_count(hwnd: int) -> int:
    """Count visible browser Tab panes, with one as the conservative minimum."""
    return max(len(_visible_browser_tabs(hwnd)), 1)


def _close_extra_browser_tabs(
    hwnd: int,
    baseline_tabs: int,
    *,
    background: bool = False,
) -> dict:
    """Close only tabs to the right of the original baseline; never close the last tab."""
    baseline = max(int(baseline_tabs), 1)
    closed = 0
    errors: list[dict] = []
    attempts = 0
    tabs: list = []

    while attempts < 12:
        try:
            tabs = _visible_browser_tabs(hwnd)
        except Exception as exc:
            errors.append({"error": f"tab_enumeration_failed:{type(exc).__name__}: {exc}"})
            break

        if len(tabs) <= baseline:
            break

        tab = tabs[-1]
        tab_rect = _safe_attr(tab, "BoundingRectangle", None)
        tab_left = _safe_attr(tab_rect, "left", None)
        close_buttons = [
            control
            for control in _walk_controls(tab, max_depth=2)
            if control is not tab
            and _safe_attr(control, "ControlTypeName") == "ButtonControl"
            and _safe_attr(control, "ClassName") == "ImageButton"
            and _safe_attr(control, "Name") == "关闭"
        ]
        if len(close_buttons) != 1:
            errors.append({
                "tab_left": tab_left,
                "error": "close_button_not_unique",
                "matches": len(close_buttons),
            })
            break

        close_button = close_buttons[0]
        try:
            close_button.GetInvokePattern().Invoke()
        except Exception as invoke_exc:
            if background:
                errors.append({
                    "tab_left": tab_left,
                    "error": f"invoke_failed_background:{type(invoke_exc).__name__}: {invoke_exc}",
                })
                break
            try:
                close_button.Click()
            except Exception as click_exc:
                errors.append({
                    "tab_left": tab_left,
                    "error": (
                        "close_failed:"
                        f"{type(invoke_exc).__name__}/{type(click_exc).__name__}: {click_exc}"
                    ),
                })
                break

        attempts += 1
        time.sleep(0.35)
        try:
            updated_tabs = _visible_browser_tabs(hwnd)
        except Exception as exc:
            errors.append({"error": f"tab_recheck_failed:{type(exc).__name__}: {exc}"})
            break
        if len(updated_tabs) >= len(tabs):
            errors.append({
                "tab_left": tab_left,
                "error": "close_action_did_not_reduce_tab_count",
            })
            tabs = updated_tabs
            break
        closed += 1
        tabs = updated_tabs

    if attempts >= 12:
        try:
            tabs = _visible_browser_tabs(hwnd)
        except Exception as exc:
            errors.append({"error": f"tab_recheck_failed:{type(exc).__name__}: {exc}"})
        if len(tabs) > baseline:
            errors.append({"error": "tab_cleanup_attempt_limit_reached"})

    try:
        remaining = snapshot_browser_tab_count(hwnd)
    except Exception as exc:
        remaining = max(len(tabs), 1)
        errors.append({"error": f"remaining_tab_count_failed:{type(exc).__name__}: {exc}"})

    return {
        "baseline_tabs": baseline,
        "closed_tabs": closed,
        "remaining_tabs": remaining,
        "errors": errors,
    }


def _search_editor(window):
    location = _find(window, lambda c: _safe_attr(c, "ClassName") == "LocationBarView")
    if location is None:
        return None
    editor = _find(
        location,
        lambda c: _safe_attr(c, "ClassName") == "OmniboxViewViews"
        or _safe_attr(c, "ControlTypeName") == "EditControl",
        max_depth=8,
    )
    return editor or location


def _inpage_search_controls(
    window,
) -> tuple[object | None, object | None]:
    """Find the paired in-page search edit and button inside DocumentControl only."""
    documents = [
        control
        for control in _walk_controls(window, max_depth=22)
        if (
            _safe_attr(control, "ControlTypeName") == "DocumentControl"
            or _safe_attr(control, "ClassName") == "DocumentControl"
        )
    ]

    def has_visible_rect(control) -> bool:
        if _is_offscreen(control):
            return False
        rect = _safe_attr(control, "BoundingRectangle", None)
        if rect is None:
            return False
        try:
            return (
                float(rect.right) > float(rect.left)
                and float(rect.bottom) > float(rect.top)
            )
        except (TypeError, ValueError, AttributeError):
            return False

    for document in documents:
        controls = _walk_controls(document, max_depth=22)
        edit = next(
            (
                control for control in controls
                if _safe_attr(control, "ControlTypeName") == "EditControl"
                and _safe_attr(control, "ClassName") != "OmniboxViewViews"
                and has_visible_rect(control)
            ),
            None,
        )
        search_button = next(
            (
                control for control in controls
                if _safe_attr(control, "ControlTypeName") == "ButtonControl"
                and _safe_attr(control, "Name") == "搜索"
                and has_visible_rect(control)
            ),
            None,
        )
        if edit is not None and search_button is not None:
            return edit, search_button

    return None, None


def _is_search_editor_focused(control) -> bool:
    return bool(
        control is not None
        and (
            _safe_attr(control, "ClassName") == "OmniboxViewViews"
            or _safe_attr(control, "ControlTypeName") == "EditControl"
        )
    )


def _expanded_search_editor_rect(control):
    """Return the visible editor rectangle; collapsed 0x0 nodes are not usable."""
    if not _is_search_editor_focused(control):
        return None
    rect = _safe_attr(control, "BoundingRectangle", None)
    if rect is None:
        return None
    try:
        if rect.right <= rect.left or rect.bottom <= rect.top:
            return None
    except Exception:
        return None
    return rect


def _safe_click_point(window, x: int, y: int, auto) -> bool:
    """Click only a positive on-screen point outside every visible close button."""
    try:
        click_x, click_y = int(x), int(y)
    except (TypeError, ValueError, OverflowError):
        return False

    if (
        click_x <= 0 or click_y <= 0
        or click_x < -10000 or click_y < -10000
    ):
        return False

    # Inspect only the explicitly supplied WeChatAppEx window subtree.
    for control in _walk_controls(window, max_depth=22):
        if (
            _safe_attr(control, "ControlTypeName") != "ButtonControl"
            or _safe_attr(control, "ClassName") != "ImageButton"
            or _safe_attr(control, "Name") != "关闭"
        ):
            continue
        try:
            if bool(control.IsOffscreen):
                continue
        except Exception:
            # An unreadable visibility flag must not make a close target safe.
            pass

        rect = _safe_attr(control, "BoundingRectangle", None)
        if rect is None:
            continue
        try:
            left, top = float(rect.left), float(rect.top)
            right, bottom = float(rect.right), float(rect.bottom)
        except (TypeError, ValueError, AttributeError):
            continue
        if right <= left or bottom <= top:
            continue

        # Include a 2 px guard band around the close button's visible rectangle.
        if left - 2 <= click_x <= right + 2 and top - 2 <= click_y <= bottom + 2:
            return False

    try:
        auto.Click(click_x, click_y)
        return True
    except Exception:
        return False


def _is_browser_window_focused(focused, hwnd: int) -> bool:
    """Accept focus reported on this Chromium browser window, not its document."""
    if (
        focused is None
        or _safe_attr(focused, "ControlTypeName") != "WindowControl"
        or _safe_attr(focused, "ClassName") != "Chrome_WidgetWin_0"
    ):
        return False

    try:
        focused_hwnd = int(_safe_attr(focused, "NativeWindowHandle", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        focused_hwnd = 0

    target_hwnd = int(hwnd)
    if focused_hwnd:
        try:
            root_hwnd = int(_root_window_hwnd(target_hwnd))
        except (TypeError, ValueError, OverflowError):
            root_hwnd = target_hwnd
        return focused_hwnd in {target_hwnd, root_hwnd}

    # Lightweight UIA mocks sometimes omit NativeWindowHandle. In that case,
    # accept only the exact current browser window object returned for this HWND.
    try:
        current_window = _article_window(target_hwnd)
        return focused is current_window or focused == current_window
    except Exception:
        return False


def _focus_search_editor(editor, rect, auto, window, hwnd) -> bool:
    """Focus an already-expanded editor without toggling its magnifier."""
    try:
        editor.SetFocus()
    except Exception:
        pass

    try:
        focused = auto.GetFocusedControl()
    except Exception:
        focused = None
    if _is_search_editor_focused(focused):
        return True

    point = (
        (int(rect.left) + int(rect.right)) // 2,
        (int(rect.top) + int(rect.bottom)) // 2,
    )
    if not _safe_click_point(window, point[0], point[1], auto):
        return False
    time.sleep(0.15)

    try:
        focused = auto.GetFocusedControl()
    except Exception:
        focused = None
    if _is_search_editor_focused(focused):
        return True
    if (
        _is_browser_window_focused(focused, hwnd)
        and _expanded_search_editor_rect(editor) is not None
    ):
        return True
    return False


def focus_search(hwnd: int, *, background: bool = False) -> bool:
    """Expand and focus the embedded browser search field."""
    window = _article_window(hwnd)
    if background:
        editor = _search_editor(window)
        if editor is None:
            return False
        try:
            editor.GetValuePattern()
            return True
        except Exception:
            return _activate_control(editor, background=True)

    root_hwnd = _root_window_hwnd(hwnd)
    try:
        import ctypes

        user32 = ctypes.windll.user32
        if user32.IsIconic(ctypes.c_void_p(int(root_hwnd))):
            user32.ShowWindow(
                ctypes.c_void_p(int(root_hwnd)), 9  # SW_RESTORE
            )
            time.sleep(0.6)
    except Exception:
        pass

    window.SetActive()
    time.sleep(0.5)
    auto = _require_uia()

    # The omnibox may already be expanded. Focus it directly; clicking its
    # magnifier again would collapse the search field.
    editor = _search_editor(window)
    editor_rect = _expanded_search_editor_rect(editor)
    if editor_rect is not None:
        return _focus_search_editor(editor, editor_rect, auto, window, hwnd)

    location = _find(
        window, lambda control: _safe_attr(control, "ClassName") == "LocationBarView"
    )
    if location is None:
        return False
    location_rect = _safe_attr(location, "BoundingRectangle", None)
    if location_rect is None:
        return False

    try:
        left, top = int(location_rect.left), int(location_rect.top)
        right, bottom = int(location_rect.right), int(location_rect.bottom)
    except (TypeError, ValueError, AttributeError):
        return False
    if right <= left or bottom <= top:
        return False
    click_x = (left + right) // 2
    click_y = (top + bottom) // 2

    for attempt in range(2):
        if not _safe_click_point(window, click_x, click_y, auto):
            return False
        time.sleep(0.6)

        try:
            focused = auto.GetFocusedControl()
        except Exception:
            focused = None
        if _is_search_editor_focused(focused):
            return True

        # The magnifier may have expanded the editor while focus remained on
        # DocumentControl. Re-query the tree before deciding to click again.
        editor = _search_editor(window)
        editor_rect = _expanded_search_editor_rect(editor)
        if editor_rect is not None:
            # Once expanded, never toggle the magnifier again, even if focus fails.
            return _focus_search_editor(editor, editor_rect, auto, window, hwnd)

        # Only a still-collapsed/missing editor permits another magnifier click.
        if attempt == 0:
            continue

    return False


def _submit_inpage_search(window, hwnd: int, account: str) -> bool:
    """Submit a WeChat page-level search without sending Enter to Chromium."""
    root_hwnd = _root_window_hwnd(hwnd)
    try:
        import ctypes

        user32 = ctypes.windll.user32
        if user32.IsIconic(ctypes.c_void_p(int(root_hwnd))):
            user32.ShowWindow(
                ctypes.c_void_p(int(root_hwnd)), 9  # SW_RESTORE
            )
            time.sleep(0.6)
    except Exception:
        pass

    window.SetActive()
    time.sleep(0.4)

    edit, search_button = _inpage_search_controls(window)
    if edit is None or search_button is None:
        return False

    auto = _require_uia()
    edit_rect = _safe_attr(edit, "BoundingRectangle", None)
    if edit_rect is None:
        return False
    try:
        edit_x = (int(edit_rect.left) + int(edit_rect.right)) // 2
        edit_y = (int(edit_rect.top) + int(edit_rect.bottom)) // 2
    except (TypeError, ValueError, AttributeError):
        return False
    if not _safe_click_point(window, edit_x, edit_y, auto):
        return False
    time.sleep(0.15)

    try:
        auto.SetClipboardText(account)
        auto.SendKeys("{Ctrl}a{Ctrl}v")
    except Exception:
        try:
            edit.GetValuePattern().SetValue(account)
        except Exception:
            return False

    try:
        search_button.GetInvokePattern().Invoke()
    except Exception:
        button_rect = _safe_attr(search_button, "BoundingRectangle", None)
        if button_rect is None:
            return False
        try:
            button_x = (int(button_rect.left) + int(button_rect.right)) // 2
            button_y = (int(button_rect.top) + int(button_rect.bottom)) // 2
        except (TypeError, ValueError, AttributeError):
            return False
        if not _safe_click_point(window, button_x, button_y, auto):
            return False

    time.sleep(3.5)
    return True


def submit_account_search(
    hwnd: int,
    account: str,
    *,
    background: bool = False,
) -> bool:
    window = _article_window(hwnd)

    if background:
        editor = _search_editor(window)
        if editor is None:
            return False
        try:
            editor.GetValuePattern().SetValue(account)
        except Exception as exc:
            raise BackgroundActionUnsupported() from exc

        target_hwnd = _native_hwnd(editor) or int(hwnd)
        key_down = _post_message(target_hwnd, 0x0100, 0x0D, 0)
        key_up = _post_message(target_hwnd, 0x0101, 0x0D, 0)
        if not (key_down and key_up) and target_hwnd != int(hwnd):
            key_down = _post_message(int(hwnd), 0x0100, 0x0D, 0)
            key_up = _post_message(int(hwnd), 0x0101, 0x0D, 0)
        if not (key_down and key_up):
            raise BackgroundActionUnsupported()
        time.sleep(3.5)
        return True

    # Prefer the in-page 搜一搜 controls. If this layout has none, preserve
    # the legacy omnibox path for clients that expose only browser chrome.
    inpage_edit, inpage_button = _inpage_search_controls(window)
    if inpage_edit is not None and inpage_button is not None:
        return _submit_inpage_search(window, hwnd, account)

    # Do not inspect _search_editor() before focus_search(): in collapsed
    # layouts the OmniboxViewViews child does not exist until LocationBarView
    # has been activated.
    if not focus_search(hwnd, background=False):
        return False
    auto = _require_uia()
    focused = auto.GetFocusedControl()
    if _is_search_editor_focused(focused):
        target = focused
    else:
        editor = _search_editor(window)
        if _expanded_search_editor_rect(editor) is None:
            return False
        target = editor

    try:
        target.GetValuePattern().SetValue(account)
    except Exception:
        return False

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


def open_account_profile(
    hwnd: int,
    account: str,
    *,
    timeout_s: float = 15.0,
    background: bool = False,
) -> str:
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
            if _header_matches_account(control, target)
        ]

        if len(exact_headers) > 1:
            return "account_mismatch"
        if len(exact_headers) == 1:
            # The header itself is the verified clickable account control.
            _activate_control(exact_headers[0], background=background)
            time.sleep(3.0)
            return "opened"

        time.sleep(0.5)

    return "account_mismatch"


def open_articles_tab(
    hwnd: int,
    *,
    timeout_s: float = 10.0,
    background: bool = False,
) -> bool:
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
            _activate_control(tab, background=background)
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


def _publish_time_label(control, *, max_depth: int = 2) -> str:
    """Find a visible publication label on a control or nearby UIA text descendants."""
    if control is None:
        return ""

    pending = [(control, 0)]
    while pending:
        current, depth = pending.pop()
        for label in _control_labels(current):
            value = str(label).strip()
            if value == "今天" or _PUBLISH_TIME_RE.search(value):
                return value
        if depth >= max_depth:
            continue
        try:
            children = list(current.GetChildren())
        except Exception:
            continue
        for child in reversed(children):
            if _safe_attr(child, "ControlTypeName") in {"GroupControl", "TextControl"}:
                pending.append((child, depth + 1))
    return ""


def _article_cards(hwnd: int) -> list[tuple[str, str, str]]:
    """Collect article text, date hints, and UIA card classes top-down."""
    window = _article_window(hwnd)
    cards: list[tuple[str, str, str]] = []
    prefetched_children: dict[int, list] = {}

    def children_for(node):
        cached = prefetched_children.pop(id(node), None)
        if cached is not None:
            return cached
        try:
            return list(node.GetChildren())
        except Exception:
            return []

    def matching_date_label(control) -> str:
        if _safe_attr(control, "ControlTypeName") != "TextControl":
            return ""
        for label in _control_labels(control):
            value = str(label).strip()
            if value == "今天" or _PUBLISH_TIME_RE.search(value):
                return value
        return ""

    def publish_time_group_label(group) -> str:
        """Read a publish_time group while caching every fetched child list."""
        pending = [(group, 0)]
        while pending:
            current, depth = pending.pop(0)
            for label in _control_labels(current):
                value = str(label).strip()
                if value == "今天" or _PUBLISH_TIME_RE.search(value):
                    return value
            if depth >= 2:
                continue
            nested = children_for(current)
            # Reuse this exact child list when the main traversal reaches current.
            prefetched_children[id(current)] = nested
            for child in nested:
                if _safe_attr(child, "ControlTypeName") in {
                    "GroupControl", "TextControl"
                }:
                    pending.append((child, depth + 1))
        return ""

    def date_label_for_sibling(sibling) -> str:
        control_type = _safe_attr(sibling, "ControlTypeName")
        if control_type == "TextControl":
            return matching_date_label(sibling)
        class_name = str(_safe_attr(sibling, "ClassName", "")).casefold()
        if control_type == "GroupControl" and "publish_time" in class_name:
            return publish_time_group_label(sibling)
        return ""

    def walk(node, depth: int, inherited_date: str = "") -> None:
        if depth > 26:
            return

        # Fetch once for this node. Date-group inspection may prefetch one of
        # these children's own lists; children_for() reuses those exact objects.
        children = children_for(node)
        date_siblings = [
            (index, date_label)
            for index, child in enumerate(children)
            if (date_label := date_label_for_sibling(child))
        ]

        for index, child in enumerate(children):
            nearest_date = min(
                (
                    (abs(date_index - index), date_index, label)
                    for date_index, label in date_siblings
                    if date_index != index
                ),
                default=None,
            )
            child_date = nearest_date[2] if nearest_date is not None else inherited_date

            if is_article_card(
                _safe_attr(child, "ControlTypeName", ""),
                _safe_attr(child, "ClassName", "") or "",
                _safe_attr(child, "Name", "") or "",
            ):
                cards.append((
                    _safe_attr(child, "Name", "") or "",
                    child_date,
                    _safe_attr(child, "ClassName", "") or "",
                ))
                continue

            walk(child, depth + 1, child_date)

    walk(window, 0)
    return cards


def scroll_profile(
    hwnd: int,
    times: int = 3,
    *,
    background: bool = False,
    scroll_method: str = "end",
    scroll_delay: float = 1.5,
) -> None:
    window = _article_window(hwnd)
    _scroll_container(
        window,
        background=background,
        times=times,
        scroll_method=scroll_method,
        scroll_delay=scroll_delay,
    )



def _assign_slot_positions(cards: list[dict]) -> None:
    """Assign one-based slots within each observed publication-day group."""
    groups: dict[str, list[dict]] = {}
    for card in cards:
        group_key = str(card.get("publish_time") or "").strip()
        groups.setdefault(group_key, []).append(card)

    for group in groups.values():
        next_secondary_position = 2
        for index, card in enumerate(group):
            card_class = str(card.get("card_class") or "").casefold()
            if "first_item" in card_class or "multi-first__item" in card_class:
                card["slot_type"] = "headline"
                card["slot_position"] = 1
            elif "other_item" in card_class:
                card["slot_type"] = "secondary"
                card["slot_position"] = next_secondary_position
                next_secondary_position += 1
            elif len(group) == 1:
                card["slot_type"] = "single"
                card["slot_position"] = 1
            elif index == 0:
                card["slot_type"] = "headline"
                card["slot_position"] = 1
            else:
                card["slot_type"] = "secondary"
                card["slot_position"] = next_secondary_position
                next_secondary_position += 1


def collect_account_profile(
    hwnd: int,
    account: str,
    *,
    db_path: str | Path | None = None,
    max_scrolls: int = 8,
    state_path: str | Path | None = DEFAULT_STATE,
    background: bool = False,
    initial_hwnds: set[int] | list[int] | tuple[int, ...] | None = None,
    baseline_tabs: int | None = None,
    minimize_on_finish: bool = False,
    stable_limit: int = 3,
    target_cards: int | None = None,
    scroll_delay: float = 1.5,
    scroll_method: str = "end",
) -> ProfileCollection:
    """Search and collect one public account, failing closed on identity or gates."""
    result = ProfileCollection(account=account, hwnd=int(hwnd))
    result.started_at = utc_now_iso()
    tab_snapshot_error = ""
    tab_cleanup_valid = True
    if baseline_tabs is None:
        try:
            baseline_tabs = snapshot_browser_tab_count(hwnd)
        except Exception as exc:
            tab_cleanup_valid = False
            tab_snapshot_error = f"{type(exc).__name__}: {exc}"
    else:
        try:
            baseline_tabs = max(int(baseline_tabs), 1)
        except (TypeError, ValueError) as exc:
            tab_cleanup_valid = False
            tab_snapshot_error = f"{type(exc).__name__}: {exc}"
            baseline_tabs = None
    snapshot_error = ""
    cleanup_snapshot_valid = initial_hwnds is not None
    if initial_hwnds is not None:
        protected_hwnds = {int(value) for value in initial_hwnds}
    else:
        try:
            protected_hwnds = snapshot_wechatappex_hwnds()
            cleanup_snapshot_valid = True
        except Exception as exc:
            protected_hwnds = set()
            snapshot_error = f"{type(exc).__name__}: {exc}"
    protected_hwnds.add(int(hwnd))
    result.ui_variant = dict(PROFILE_UI_VARIANTS.get(
        account, {"verified": False, "note": "best-effort: structure detected at runtime"}
    ))
    if snapshot_error:
        result.ui_variant["window_snapshot_error"] = snapshot_error

    try:
        _article_window(hwnd)
        prompt = detect_profile_safety_prompt(hwnd)
        if prompt:
            result.status = "blocked"
            result.save_error = f"safety_prompt:{prompt}"
            return result

        if not submit_account_search(hwnd, account, background=background):
            result.status = "failed"
            result.save_error = "search_box_not_focusable"
            return result

        prompt = detect_profile_safety_prompt(hwnd)
        if prompt:
            result.status = "blocked"
            result.save_error = f"safety_prompt:{prompt}"
            return result

        open_status = open_account_profile(hwnd, account, background=background)
        if open_status != "opened":
            result.status = "blocked" if open_status == "blocked" else "account_mismatch"
            result.save_error = open_status
            return result

        prompt = detect_profile_safety_prompt(hwnd)
        if prompt:
            result.status = "blocked"
            result.save_error = f"safety_prompt:{prompt}"
            return result

        has_tab = open_articles_tab(hwnd, background=background)
        result.ui_variant = dict(result.ui_variant, articles_tab_found=has_tab)
        if not has_tab:
            result.status = "failed"
            result.save_error = "articles_tab_not_found"
            return result
        result.ui_variant["cards_visible"] = wait_for_cards(hwnd)

        if int(stable_limit) < 1:
            raise ValueError("stable_limit must be >= 1")
        if target_cards is not None and int(target_cards) < 1:
            raise ValueError("target_cards must be >= 1")
        if float(scroll_delay) < 0:
            raise ValueError("scroll_delay must be >= 0")
        if not background and str(scroll_method).strip().casefold() not in {"end", "wheel"}:
            raise ValueError("scroll_method must be 'end' or 'wheel'")

        seen: dict[str, dict] = {}
        last_count, stable = -1, 0
        last_scroll_method = ""
        target = int(target_cards) if target_cards is not None else None
        for _ in range(max(max_scrolls, 1)):
            for name, publish_time_hint, card_class in _article_cards(hwnd):
                parsed = parse_article_card(
                    name, publish_time_hint=publish_time_hint, card_class=card_class,
                )
                key = re.sub(r"\s+", "", parsed["title"]).casefold()
                if key and key not in seen:
                    seen[key] = parsed
                    if target is not None and len(seen) >= target:
                        break
                elif key and not seen[key].get("card_class") and card_class:
                    seen[key]["card_class"] = card_class

            prompt = detect_profile_safety_prompt(hwnd)
            if prompt:
                result.status = "blocked"
                result.save_error = f"safety_prompt:{prompt}"
                break

            count = len(seen)
            if target is not None and count >= target:
                break

            no_growth = count == last_count
            if no_growth:
                stable += 1
                if stable >= int(stable_limit):
                    break
            else:
                stable = 0
            last_count = count

            next_method = scroll_method
            next_times = 2
            if (
                not background
                and str(scroll_method).strip().casefold() == "end"
                and no_growth
                and last_scroll_method == "end"
            ):
                next_method = "wheel"
                next_times = 6
            scroll_profile(
                hwnd,
                next_times,
                background=background,
                scroll_method=next_method,
                scroll_delay=scroll_delay,
            )
            last_scroll_method = next_method

        result.cards = list(seen.values())
        _assign_slot_positions(result.cards)
        if result.status != "blocked":
            result.status = "completed" if result.cards else "failed"
            if not result.cards:
                result.save_error = "no_article_cards_found"
    except BackgroundActionUnsupported:
        result.status = "failed"
        result.save_error = "background_action_unsupported"
    except Exception as exc:
        result.status = "failed"
        result.save_error = f"{type(exc).__name__}: {exc}"
    finally:
        result.finished_at = utc_now_iso()
        if cleanup_snapshot_valid:
            try:
                result.ui_variant["window_cleanup"] = _close_new_wechatappex_windows(
                    protected_hwnds, keep_hwnd=int(hwnd)
                )
            except Exception as exc:
                result.ui_variant["window_cleanup"] = {
                    "closed_hwnds": [],
                    "errors": [{"error": f"{type(exc).__name__}: {exc}"}],
                }
        else:
            result.ui_variant["window_cleanup"] = {
                "closed_hwnds": [],
                "errors": [{"error": "initial_window_snapshot_unavailable_cleanup_skipped"}],
            }

        if tab_cleanup_valid and baseline_tabs is not None:
            try:
                result.ui_variant["tab_cleanup"] = _close_extra_browser_tabs(
                    int(hwnd), baseline_tabs, background=background
                )
            except Exception as exc:
                result.ui_variant["tab_cleanup"] = {
                    "baseline_tabs": baseline_tabs,
                    "closed_tabs": 0,
                    "remaining_tabs": None,
                    "errors": [{"error": f"{type(exc).__name__}: {exc}"}],
                }
        else:
            result.ui_variant["tab_cleanup"] = {
                "baseline_tabs": None,
                "closed_tabs": 0,
                "remaining_tabs": None,
                "errors": [{
                    "error": (
                        "initial_tab_snapshot_unavailable_cleanup_skipped:"
                        f"{tab_snapshot_error}"
                    )
                }],
            }

        if minimize_on_finish:
            try:
                result.ui_variant["minimized_on_finish"] = minimize_wechatappex_window(
                    int(hwnd)
                )
            except Exception as exc:
                result.ui_variant["minimized_on_finish"] = False
                result.ui_variant["minimize_error"] = f"{type(exc).__name__}: {exc}"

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
                slot_position=card.get("slot_position"),
                slot_type=card.get("slot_type", ""),
                card_class=card.get("card_class", ""),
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
