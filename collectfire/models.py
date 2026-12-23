"""Shared data models and vocabulary for the collectfire training dataset."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Mapping


class Availability(str, Enum):
    """Why a metric has (or has not) a numeric value.

    Only CAPTURED may carry a numeric value. Everything else must stay NULL
    so an invisible counter is never confused with a real zero.
    """

    CAPTURED = "captured"
    CENSORED = "censored"
    NOT_VISIBLE = "not_visible"
    NOT_SUPPORTED = "not_supported"
    COLLECTION_FAILED = "collection_failed"
    BLOCKED = "blocked"


METRIC_NAMES: tuple[str, ...] = ("views", "likes", "wow", "shares", "favorites")

METRIC_LABELS: Mapping[str, tuple[str, ...]] = {
    "views": ("阅读",),
    "likes": ("赞",),
    "wow": ("在看",),
    "shares": ("分享", "转发"),
    "favorites": ("收藏",),
}

CONTENT_STATUSES = ("captured", "blocked", "failed", "not_found")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            if fmt is None:
                dt = datetime.fromisoformat(text)
            else:
                dt = datetime.strptime(text, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            continue
    return None


def elapsed_hours(publish_time: str | None, captured_at: str | None) -> float | None:
    """Hours between publication and observation, or None when unknown."""
    pub = parse_iso(publish_time)
    cap = parse_iso(captured_at)
    if pub is None or cap is None:
        return None
    # A date-only publication value represents local midnight on that date;
    # align it to the observation timezone instead of treating it as UTC.
    raw_publish_time = str(publish_time or "").strip()
    if len(raw_publish_time) == 10 and cap.tzinfo is not None:
        pub = pub.replace(tzinfo=cap.tzinfo)
    delta = (cap - pub).total_seconds() / 3600.0
    return round(delta, 3) if delta >= 0 else None


def stable_article_id(account: str, title: str, publish_time: str | None = None) -> str:
    """Stable, non-reversible identity for an article."""
    day = (publish_time or "")[:10]
    identity = lambda v: re.sub(r"\s+", "", normalize_text(v))
    material = f"{identity(account)}|{identity(title)}|{day}"
    return "art_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def normalize_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def normalize_account_name(value: str | None) -> str:
    """Normalize visible account labels without accepting partial-name matches."""
    text = unicodedata.normalize("NFKC", normalize_text(value))
    # Remove only clearly separated UI labels. Do not strip a suffix that may
    # legitimately be part of an Official Account's real display name.
    text = re.sub(r"^公众号[\s:：|·•\-]+", "", text)
    text = re.sub(r"[\s:：|·•\-]+公众号$", "", text)
    return re.sub(r"\s+", "", text).casefold()


@dataclass
class MetricReading:
    metric: str
    availability: Availability
    value: int | None = None
    display_value: str = ""
    source: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        if self.metric not in METRIC_NAMES:
            raise ValueError(f"unknown metric: {self.metric}")
        if self.availability is Availability.CAPTURED:
            if self.value is None:
                raise ValueError("captured metric requires a numeric value")
        elif self.value is not None:
            raise ValueError("only captured metrics may carry a numeric value")

    def as_dict(self) -> dict:
        return {
            "metric": self.metric,
            "availability_status": self.availability.value,
            "value": self.value,
            "display_value": self.display_value,
            "source": self.source,
            "note": self.note,
        }


@dataclass
class ArticleRecord:
    article_id: str
    account: str
    title: str
    content: str = ""
    summary: str = ""
    publish_time: str = ""
    article_url: str = ""
    category: str = ""
    word_count: int = 0
    paragraph_count: int = 0
    image_count: int = 0
    content_status: str = "not_found"
    content_source: str = ""
    discovered_at: str = ""
    content_captured_at: str = ""
    extra: dict = field(default_factory=dict)
    slot_position: int | None = None
    slot_type: str = ""
    card_class: str = ""


@dataclass
class ObservationBatch:
    """One capture session for one article (multiple metrics at one timestamp)."""

    article_id: str
    captured_at: str
    readings: list[MetricReading]
    match_status: str = ""
    elapsed_hours: float | None = None
