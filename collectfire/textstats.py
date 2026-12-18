"""Text and HTML statistics stored on each article row."""
from __future__ import annotations

import re
from html import unescape

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’._+-]*")
_TAG_RE = re.compile(r"<[^>]+>")
_P_RE = re.compile(r"<p\b[^>]*>", re.I)
_IMG_RE = re.compile(r"<img\b[^>]*>", re.I)


def word_count(text: str | None) -> int:
    """CJK characters count individually; Latin/number runs count as words."""
    value = unescape(text or "")
    cjk = len(_CJK_RE.findall(value))
    latin = len(_LATIN_WORD_RE.findall(_CJK_RE.sub(" ", value)))
    return cjk + latin


def plain_text(html_text: str | None) -> str:
    value = _TAG_RE.sub(" ", html_text or "")
    value = unescape(value)
    return re.sub(r"[ \t\u00a0]+", " ", value).strip()


def paragraph_count(html_text: str | None) -> int:
    """Count non-empty <p> blocks; fall back to non-empty lines for plain text."""
    value = html_text or ""
    if _P_RE.search(value):
        blocks = re.split(r"</p\s*>", value, flags=re.I)
        return sum(1 for block in blocks if plain_text(block))
    return sum(1 for line in value.splitlines() if line.strip())


def image_count(html_text: str | None) -> int:
    return len(_IMG_RE.findall(html_text or ""))


def summarize_text(text: str | None, limit: int = 160) -> str:
    value = re.sub(r"\s+", " ", plain_text(text))
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"
