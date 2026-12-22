from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collectfire.models import Availability  # noqa: E402
from collectfire.wechat_profile import (  # noqa: E402
    PROFILE_UI_VARIANTS,
    card_identity,
    is_article_card,
    parse_article_card,
)


class ArticleCardParsingTests(unittest.TestCase):
    def test_views_only(self):
        card = parse_article_card("浙江工业大学AFM：预测描述符引导的双金属 阅读\u200617\u2004\u2005")
        self.assertEqual(card["title"], "浙江工业大学AFM：预测描述符引导的双金属")
        self.assertEqual(card["readings"]["views"].value, 17)
        self.assertEqual(card["readings"]["views"].availability, Availability.CAPTURED)
        self.assertIsNone(card["readings"]["likes"].value)
        self.assertEqual(card["readings"]["likes"].availability, Availability.NOT_VISIBLE)

    def test_views_likes_and_friend_hint(self):
        card = parse_article_card("提高水分子无序度，水系钾电池反而实现−40 阅读\u200634\u2004\u2005赞\u20061\u2004\u20051个朋友赞")
        self.assertEqual(card["readings"]["views"].value, 34)
        self.assertEqual(card["readings"]["likes"].value, 1)
        self.assertTrue(card["title"].startswith("提高水分子无序度"))

    def test_censored_views_keep_display_and_null_value(self):
        card = parse_article_card("某爆款文章 阅读 10万+")
        views = card["readings"]["views"]
        self.assertEqual(views.availability, Availability.CENSORED)
        self.assertIsNone(views.value)
        self.assertEqual(views.display_value, "10万+")

    def test_no_counter_is_not_zero(self):
        card = parse_article_card("只有标题没有计数器")
        for metric in ("views", "likes", "wow", "shares", "favorites"):
            self.assertIsNone(card["readings"][metric].value)
            self.assertEqual(card["readings"][metric].availability, Availability.NOT_VISIBLE)

    def test_wow_is_parsed_separately_from_likes(self):
        card = parse_article_card("标题 阅读 5 在看 3 赞 2")
        self.assertEqual(card["readings"]["wow"].value, 3)
        self.assertEqual(card["readings"]["likes"].value, 2)

    def test_card_identity_ignores_counters(self):
        a = card_identity("标题A 阅读 10")
        b = card_identity("标题A 阅读 99")
        self.assertEqual(a, b)

    def test_profile_ui_variant_marks_chenghe_verified(self):
        variant = PROFILE_UI_VARIANTS["成核生长"]
        self.assertTrue(variant["verified"])
        self.assertIn("文章", variant["tabs"])

    def test_article_card_predicate_covers_both_layouts(self):
        self.assertTrue(is_article_card(
            "ButtonControl", "js_article_card other_item article_item",
            "标题 阅读 17 赞 1",
        ))
        self.assertTrue(is_article_card(
            "ButtonControl", "article-item article-item__image-content",
            "标题 阅读 425 赞 5",
        ))
        self.assertFalse(is_article_card("ButtonControl", "search-block", "标题 阅读 17"))
        self.assertFalse(is_article_card("ButtonControl", "js_article_card", "无计数器"))


if __name__ == "__main__":
    unittest.main()
