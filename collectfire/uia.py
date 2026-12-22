"""Windows UI Automation reader for visible WeChat in-app browser counters.

Scope guard rails:
- attach only to an explicitly supplied HWND (top-level or embedded browser);
- verify it belongs to Weixin.exe / WeChatAppEx.exe;
- read only text controls inside that window;
- never persist the UIA tree or unrelated page text;
- never touch the WeChat main/chat window.
"""
from __future__ import annotations

import ctypes
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable

from .models import Availability, MetricReading, normalize_text

UIA_SOURCE = "wechat_inapp_uia"
ALLOWED_PROCESSES = ("weixin.exe", "wechatappex.exe")

_COUNTER_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "views": (re.compile(r"阅读\s*(10万\+|[0-9][0-9,]*)"),),
    "likes": (re.compile(r"(?<!点)赞\s*([0-9][0-9,]*)"),),
    "wow": (re.compile(r"在看\s*([0-9][0-9,]*)"),),
    "shares": (re.compile(r"(?:分享|转发)\s*([0-9][0-9,]*)"),),
    "favorites": (re.compile(r"收藏\s*([0-9][0-9,]*)"),),
}


def normalize_title(value: str | None) -> str:
    return re.sub(r"\s+", "", normalize_text(value)).casefold()


def parse_number(raw: str) -> tuple[int | None, str, Availability]:
    """Return (value, display, availability) for a visible counter string."""
    text = (raw or "").strip()
    if not text:
        return None, "", Availability.NOT_VISIBLE
    if "10万+" in text:
        return None, "10万+", Availability.CENSORED
    digits = text.replace(",", "")
    if digits.isdigit():
        return int(digits), text, Availability.CAPTURED
    return None, text, Availability.NOT_VISIBLE


def parse_visible_counters(text: str | Iterable[str], *, source: str = UIA_SOURCE) -> dict[str, MetricReading]:
    """Extract metrics from visible text. Missing metrics stay not_visible with NULL value."""
    joined = text if isinstance(text, str) else "\n".join(str(x) for x in text)
    readings: dict[str, MetricReading] = {}
    for metric, patterns in _COUNTER_PATTERNS.items():
        raw = ""
        for pattern in patterns:
            match = pattern.search(joined)
            if match:
                raw = match.group(1)
                break
        if not raw:
            readings[metric] = MetricReading(
                metric=metric, availability=Availability.NOT_VISIBLE,
                value=None, display_value="", source=source,
                note="counter not present in visible article text",
            )
            continue
        value, display, availability = parse_number(raw)
        readings[metric] = MetricReading(
            metric=metric, availability=availability, value=value,
            display_value=display, source=source,
        )
    return readings


def match_title(visible_text: str, pending_titles: Iterable[str]) -> tuple[str | None, str]:
    """Exact unique match of a pending title inside visible text.

    Returns (matched_title, status) where status is exact / ambiguous / missing.
    """
    haystack = normalize_title(visible_text)
    hits = []
    for title in pending_titles:
        needle = normalize_title(title)
        if not needle:
            continue
        occurrences = haystack.count(needle)
        if occurrences:
            hits.append((title, occurrences))
    if len(hits) == 1 and hits[0][1] == 1:
        return hits[0][0], "exact"
    if len(hits) > 1 or (hits and hits[0][1] > 1):
        return None, "ambiguous"
    return None, "missing"


def _process_name(pid: int) -> str:
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = ctypes.c_ulong(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1].lower()
        return ""
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def verify_window(hwnd: int) -> dict:
    """Verify the HWND identity without reading any content."""
    import uiautomation as auto

    control = auto.ControlFromHandle(int(hwnd))
    if control is None:
        raise RuntimeError(f"HWND {hwnd} is not a UIA window")
    pid = control.ProcessId
    proc = _process_name(pid)
    if proc not in ALLOWED_PROCESSES:
        raise RuntimeError(f"HWND {hwnd} belongs to {proc!r}; only Weixin/WeChatAppEx windows are allowed")
    return {
        "hwnd": int(hwnd),
        "pid": pid,
        "process": proc,
        "name": control.Name,
        "class": control.ClassName,
    }


def enumerate_weixin_windows() -> list[dict]:
    """List top-level Weixin/WeChatAppEx windows (identity only, no content)."""
    import uiautomation as auto

    windows: list[dict] = []
    for window in auto.GetRootControl().GetChildren():
        try:
            pid = window.ProcessId
        except Exception:
            continue
        proc = _process_name(pid)
        if proc not in ALLOWED_PROCESSES:
            continue
        windows.append({
            "hwnd": window.NativeWindowHandle,
            "pid": pid,
            "process": proc,
            "name": window.Name,
            "class": window.ClassName,
        })
    return windows


def enumerate_embedded_browser_windows() -> list[dict]:
    """Find WeChatAppEx Chromium child HWNDs embedded below Weixin.exe windows.

    EnumChildWindows visits direct children and all descendants. This function
    records identity only; UIA content is still read later from the selected
    WeChatAppEx HWND subtree, never from the Weixin.exe parent tree.
    """
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        enum_proc_type = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
        )
    except (AttributeError, OSError):
        return []

    # Declare pointer-sized HWND signatures explicitly for 64-bit Windows.
    user32.GetWindowThreadProcessId.argtypes = (
        wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
    )
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetClassNameW.argtypes = (
        wintypes.HWND, wintypes.LPWSTR, ctypes.c_int
    )
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetParent.argtypes = (wintypes.HWND,)
    user32.GetParent.restype = wintypes.HWND
    user32.EnumChildWindows.argtypes = (
        wintypes.HWND, enum_proc_type, wintypes.LPARAM
    )
    user32.EnumChildWindows.restype = wintypes.BOOL
    user32.EnumWindows.argtypes = (enum_proc_type, wintypes.LPARAM)
    user32.EnumWindows.restype = wintypes.BOOL

    process_cache: dict[int, str] = {}

    def process_for(pid: int) -> str:
        if pid not in process_cache:
            process_cache[pid] = _process_name(pid)
        return process_cache[pid]

    embedded: list[dict] = []
    seen_hwnds: set[int] = set()

    def child_callback(child_hwnd, _lparam) -> bool:
        hwnd_value = int(child_hwnd or 0)
        if hwnd_value <= 0 or hwnd_value in seen_hwnds:
            return True

        child_pid = wintypes.DWORD()
        if not user32.GetWindowThreadProcessId(
            child_hwnd, ctypes.byref(child_pid)
        ):
            return True
        process = process_for(int(child_pid.value))
        if process != "wechatappex.exe":
            return True

        class_name = ctypes.create_unicode_buffer(256)
        if user32.GetClassNameW(
            child_hwnd, class_name, len(class_name)
        ) <= 0 or class_name.value != "Chrome_WidgetWin_0":
            return True

        parent_hwnd = user32.GetParent(child_hwnd)
        seen_hwnds.add(hwnd_value)
        embedded.append({
            "hwnd": hwnd_value,
            "pid": int(child_pid.value),
            "process": process,
            "class": class_name.value,
            "parent_hwnd": int(parent_hwnd or 0),
            "embedded": True,
        })
        return True

    child_proc = enum_proc_type(child_callback)

    def root_callback(root_hwnd, _lparam) -> bool:
        root_pid = wintypes.DWORD()
        if not user32.GetWindowThreadProcessId(
            root_hwnd, ctypes.byref(root_pid)
        ):
            return True
        if process_for(int(root_pid.value)) != "weixin.exe":
            return True
        user32.EnumChildWindows(root_hwnd, child_proc, 0)
        return True

    root_proc = enum_proc_type(root_callback)
    user32.EnumWindows(root_proc, 0)
    return embedded


def _collect_text(control, *, max_nodes: int = 6000, max_depth: int = 24) -> list[str]:
    """Collect only text-bearing control names from one window subtree."""
    texts: list[str] = []
    visited = 0

    def walk(node, depth: int) -> None:
        nonlocal visited
        if depth > max_depth or visited >= max_nodes:
            return
        for child in node.GetChildren():
            visited += 1
            if visited >= max_nodes:
                return
            try:
                if child.ControlTypeName in ("TextControl", "EditControl", "DocumentControl"):
                    name = normalize_text(child.Name)
                    if name:
                        texts.append(name)
            except Exception:
                pass
            walk(child, depth + 1)

    walk(control, 0)
    return texts


@dataclass
class UiaSnapshot:
    hwnd: int
    captured_at: str
    visible_title: str = ""
    match_status: str = "missing"
    readings: dict[str, MetricReading] = field(default_factory=dict)
    stable: bool = False
    counter_texts: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "hwnd": self.hwnd,
            "captured_at": self.captured_at,
            "visible_title": self.visible_title,
            "match_status": self.match_status,
            "stable": self.stable,
            "counter_texts": self.counter_texts,
            "metrics": {k: v.as_dict() for k, v in self.readings.items()},
        }


def read_scoped_text(hwnd: int) -> list[str]:
    import uiautomation as auto

    verify_window(hwnd)
    return _collect_text(auto.ControlFromHandle(int(hwnd)))


def read_snapshot(
    hwnd: int,
    pending_titles: Iterable[str] = (),
    *,
    polls: int = 2,
    interval_s: float = 0.7,
) -> UiaSnapshot:
    """Read the visible article pane twice and require stable title/counters."""
    titles = list(pending_titles)
    previous: tuple | None = None
    stable_reads = 0
    last_texts: list[str] = []
    last_title, last_status = "", "missing"
    for _ in range(max(polls, 2)):
        texts = read_scoped_text(hwnd)
        joined = "\n".join(texts)
        title, status = match_title(joined, titles)
        counter_texts = [
            line for line in texts
            if any(p.search(line) for patterns in _COUNTER_PATTERNS.values() for p in patterns)
        ]
        current = (title, tuple(counter_texts))
        if previous is not None and current == previous:
            stable_reads += 1
        else:
            stable_reads = 0
        previous = current
        last_texts = texts
        last_title, last_status = title or "", status
        if stable_reads >= 1:
            break
        time.sleep(interval_s)
    readings = parse_visible_counters(last_texts)
    return UiaSnapshot(
        hwnd=int(hwnd),
        captured_at=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        visible_title=last_title,
        match_status=last_status,
        readings=readings,
        stable=stable_reads >= 1,
        counter_texts=[
            line for line in last_texts
            if any(p.search(line) for patterns in _COUNTER_PATTERNS.values() for p in patterns)
        ],
    )
