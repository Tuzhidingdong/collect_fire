from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collectfire.models import Availability
from collectfire.wechat_profile import (
    _save_cards,
    card_identity,
    is_article_card,
    parse_article_card,
)


class ArticleCardDetectionTests(unittest.TestCase):
    def test_is_article_card_accepts_observed_class_variants(self):
        variants = (
            "js_article_card",
            "article-item article-item__image-content",
            "first_item article_item",
            "other_item js_article_card article_item",
        )
        for class_name in variants:
            with self.subTest(class_name=class_name):
                self.assertTrue(
                    is_article_card(
                        "ButtonControl",
                        class_name,
                        "Article title 阅读 17 赞 2",
                    )
                )

    def test_is_article_card_rejects_non_article_controls(self):
        self.assertFalse(
            is_article_card("TextControl", "js_article_card", "标题 阅读 17")
        )
        self.assertFalse(
            is_article_card("ButtonControl", "search-block", "标题 阅读 17")
        )
        self.assertFalse(
            is_article_card("ButtonControl", "js_article_card", "只有标题")
        )


class ArticleCardParsingTests(unittest.TestCase):
    def test_parse_normal_numbers_and_thousands_separators(self):
        card = parse_article_card(
            "标题 阅读 1,234 赞 8 在看 5 转发 3 收藏 2"
        )
        expected = {
            "views": 1234,
            "likes": 8,
            "wow": 5,
            "shares": 3,
            "favorites": 2,
        }
        for metric, value in expected.items():
            with self.subTest(metric=metric):
                reading = card["readings"][metric]
                self.assertEqual(reading.availability, Availability.CAPTURED)
                self.assertEqual(reading.value, value)
        self.assertEqual(card["readings"]["views"].display_value, "1,234")

    def test_parse_ten_thousand_plus_as_censored_not_exact(self):
        card = parse_article_card("爆款标题 阅读 10万+")
        views = card["readings"]["views"]
        self.assertEqual(views.availability, Availability.CENSORED)
        self.assertIsNone(views.value)
        self.assertEqual(views.display_value, "10万+")

    def test_missing_metrics_are_not_visible_and_null(self):
        card = parse_article_card("只有标题，没有显示计数器")
        for metric, reading in card["readings"].items():
            with self.subTest(metric=metric):
                self.assertEqual(reading.availability, Availability.NOT_VISIBLE)
                self.assertIsNone(reading.value)

    def test_parse_likes_wow_and_friend_likes_in_mixed_text(self):
        card = parse_article_card(
            "混合指标标题 阅读 1,234 赞 8 在看 5 3个朋友赞"
        )
        self.assertEqual(card["readings"]["views"].value, 1234)
        self.assertEqual(card["readings"]["likes"].value, 8)
        self.assertEqual(card["readings"]["wow"].value, 5)
        self.assertTrue(card["title"].startswith("混合指标标题"))

    def test_title_is_cut_before_counters_and_trimmed(self):
        card = parse_article_card(
            "  Article Alpha - | 阅读 1,234 赞 8 在看 5  "
        )
        self.assertEqual(card["title"], "Article Alpha")

    def test_card_identity_ignores_counter_changes_and_whitespace(self):
        first = card_identity("My Article 阅读 10 赞 1")
        second = card_identity(" my   article 阅读 9,999 赞 88 ")
        self.assertEqual(first, second)


class ProfileObservationPersistenceTests(unittest.TestCase):
    def test_save_cards_appends_each_observation_without_overwriting(self):
        first = parse_article_card("Article A 阅读 10 赞 1")
        second = parse_article_card("Article A 阅读 25 赞 3")
        first_time = "2026-12-18T10:00:00+00:00"
        second_time = "2026-12-18T10:05:00+00:00"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "collectfire.sqlite3"
            state_path = root / "profile_state.json"

            with patch(
                "collectfire.wechat_profile.utc_now_iso",
                side_effect=[first_time, second_time],
            ):
                _save_cards(db_path, "Example Account", [first], state_path)
                _save_cards(db_path, "Example Account", [second], state_path)

            with sqlite3.connect(db_path) as conn:
                view_rows = conn.execute(
                    """
                    SELECT captured_at, value
                    FROM metrics
                    WHERE metric = 'views'
                    ORDER BY captured_at
                    """
                ).fetchall()
                self.assertEqual(
                    view_rows,
                    [(first_time, 10), (second_time, 25)],
                )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0],
                    1,
                )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM metrics").fetchone()[0],
                    10,
                )

            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                state["Example Account"]["Article A"]["views"],
                25,
            )


if __name__ == "__main__":
    unittest.main()
