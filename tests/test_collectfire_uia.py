from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collectfire.models import Availability  # noqa: E402
from collectfire.uia import (  # noqa: E402
    match_title,
    normalize_title,
    parse_number,
    parse_visible_counters,
)


class CounterParsingTests(unittest.TestCase):
    def test_simple_views(self):
        readings = parse_visible_counters("阅读 4")
        self.assertEqual(readings["views"].availability, Availability.CAPTURED)
        self.assertEqual(readings["views"].value, 4)
        self.assertEqual(readings["likes"].availability, Availability.NOT_VISIBLE)
        self.assertIsNone(readings["likes"].value)

    def test_views_and_likes(self):
        readings = parse_visible_counters("阅读 65 赞 1")
        self.assertEqual(readings["views"].value, 65)
        self.assertEqual(readings["likes"].value, 1)
        self.assertIsNone(readings["wow"].value)

    def test_thousands_separator(self):
        self.assertEqual(parse_number("1,234")[0], 1234)
        self.assertEqual(parse_visible_counters("阅读 1,234")["views"].value, 1234)

    def test_censored_10wan(self):
        readings = parse_visible_counters("阅读 10万+")
        self.assertEqual(readings["views"].availability, Availability.CENSORED)
        self.assertIsNone(readings["views"].value)
        self.assertEqual(readings["views"].display_value, "10万+")

    def test_missing_counter_stays_null(self):
        readings = parse_visible_counters("欢迎阅读本文")
        for metric in ("views", "likes", "wow", "shares", "favorites"):
            self.assertIsNone(readings[metric].value)
            self.assertEqual(readings[metric].availability, Availability.NOT_VISIBLE)

    def test_wow_is_not_confused_with_likes(self):
        readings = parse_visible_counters("在看 7 赞 2")
        self.assertEqual(readings["wow"].value, 7)
        self.assertEqual(readings["likes"].value, 2)

    def test_dianzan_is_not_plain_like(self):
        readings = parse_visible_counters("点赞 9")
        self.assertEqual(readings["likes"].availability, Availability.NOT_VISIBLE)

    def test_shares_and_favorites(self):
        readings = parse_visible_counters("分享 3 收藏 5")
        self.assertEqual(readings["shares"].value, 3)
        self.assertEqual(readings["favorites"].value, 5)


class TitleMatchingTests(unittest.TestCase):
    def test_exact_match_ignores_spacing(self):
        title, status = match_title("这是 标题A 的正文", ["标题A", "标题B"])
        self.assertEqual((title, status), ("标题A", "exact"))

    def test_duplicate_titles_are_ambiguous(self):
        title, status = match_title("标题A 与 标题A", ["标题A"])
        self.assertIsNone(title)
        self.assertEqual(status, "ambiguous")

    def test_missing_title(self):
        title, status = match_title("完全无关", ["标题A"])
        self.assertIsNone(title)
        self.assertEqual(status, "missing")

    def test_normalize_title(self):
        self.assertEqual(normalize_title(" A B\n"), "ab")


if __name__ == "__main__":
    unittest.main()
