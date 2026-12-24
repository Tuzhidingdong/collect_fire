from __future__ import annotations

import contextlib
import importlib.util
import inspect
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

from collectfire.models import Availability
from collectfire.wechat_profile import (
    BackgroundActionUnsupported,
    _activate_control,
    _article_cards,
    _assign_slot_positions,
    _close_extra_browser_tabs,
    _close_new_wechatappex_windows,
    _control_matches_account,
    _header_matches_account,
    _is_browser_window_focused,
    _inpage_search_controls,
    _save_cards,
    _root_window_hwnd,
    _root_window_hwnd,
    _safe_click_point,
    _scroll_container,
    minimize_wechatappex_window,
    minimize_wechatappex_window,
    card_identity,
    collect_account_profile,
    focus_search,
    is_article_card,
    open_account_profile,
    open_articles_tab,
    parse_article_card,
    parse_publish_time,
    profile_failure_limit_reached,
    scroll_profile,
    snapshot_browser_tab_count,
    submit_account_search,
    snapshot_wechatappex_hwnds,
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

    def test_save_cards_persists_slot_metadata_to_articles(self):
        card = parse_article_card(
            "Article with slot 阅读 25",
            publish_time_hint="2026-12-18",
            card_class="other_item js_article_card",
        )
        card.update(slot_position=2, slot_type="secondary")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "collectfire.sqlite3"
            _save_cards(db_path, "Example Account", [card], None)
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                row = conn.execute(
                    "SELECT slot_position, slot_type, card_class FROM articles"
                ).fetchone()

        self.assertEqual(row, (2, "secondary", "other_item js_article_card"))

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

            with contextlib.closing(sqlite3.connect(db_path)) as conn:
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


class _FakeRect:
    def __init__(self, left=0, top=0, right=100, bottom=40):
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom

    def width(self):
        return self.right - self.left

    def height(self):
        return self.bottom - self.top


class _FakeInvokePattern:
    def __init__(self, callback=None):
        self.invoked = False
        self.callback = callback

    def Invoke(self):
        self.invoked = True
        if self.callback is not None:
            self.callback()


class _FakeControl:
    def __init__(
        self,
        name="",
        class_name="",
        control_type="PaneControl",
        children=None,
        *,
        invoke_pattern=None,
        hwnd=0,
        rect=None,
    ):
        self.Name = name
        self.ClassName = class_name
        self.ControlTypeName = control_type
        self.HelpText = ""
        self.ItemStatus = ""
        self.Title = ""
        self.IsOffscreen = False
        self.NativeWindowHandle = hwnd
        self.BoundingRectangle = rect or _FakeRect()
        self.clicked = False
        self._children = list(children or [])
        self._parent = None
        self._invoke_pattern = invoke_pattern
        for child in self._children:
            child._parent = self

    def GetChildren(self):
        return list(self._children)

    def GetParentControl(self):
        return self._parent

    def GetInvokePattern(self):
        if self._invoke_pattern is None:
            raise RuntimeError("InvokePattern unavailable")
        return self._invoke_pattern

    def GetSelectionItemPattern(self):
        raise RuntimeError("SelectionItemPattern unavailable")

    def Click(self):
        self.clicked = True


def _fresh_control_clone(control):
    rect = control.BoundingRectangle
    return _FreshChildrenControl(
        name=control.Name,
        class_name=control.ClassName,
        control_type=control.ControlTypeName,
        children=control._children,
        rect=_FakeRect(rect.left, rect.top, rect.right, rect.bottom),
    )


class _FreshChildrenControl(_FakeControl):
    """Mock UIA node whose GetChildren() returns new, identity-unequal objects."""

    def GetChildren(self):
        return [_fresh_control_clone(child) for child in self._children]

    def GetParentControl(self):
        raise AssertionError("article traversal must not consult parent controls")


class PublishDateAssociationTests(unittest.TestCase):
    def test_today_parses_to_injected_local_date(self):
        now = datetime(2026, 12, 18, 9, 30)
        self.assertEqual(parse_publish_time("今天", now=now), "2026-12-18")

    def test_today_hint_is_used_by_article_parser(self):
        now = datetime(2026, 12, 18, 9, 30)
        card = parse_article_card(
            "Article Today 阅读 17",
            publish_time_hint="今天",
            now=now,
        )
        self.assertEqual(card["title"], "Article Today")
        self.assertEqual(card["publish_time"], "2026-12-18")


    def test_article_cards_preserve_card_class_as_third_tuple_item(self):
        first = _FakeControl(
            name="Headline 阅读 25",
            class_name="first_item article_item",
            control_type="ButtonControl",
        )
        other = _FakeControl(
            name="Secondary 阅读 10",
            class_name="other_item article_item",
            control_type="ButtonControl",
        )
        window = _FakeControl(name="browser", children=[first, other])

        with patch("collectfire.wechat_profile._article_window", return_value=window):
            cards = _article_cards(100)

        self.assertEqual(cards, [
            ("Headline 阅读 25", "", "first_item article_item"),
            ("Secondary 阅读 10", "", "other_item article_item"),
        ])

    def test_article_cards_associate_preceding_publish_time_group(self):
        card = _FakeControl(
            name="Article A 阅读 25",
            class_name="js_article_card",
            control_type="ButtonControl",
        )
        date_text = _FakeControl(
            name="12月11日",
            control_type="TextControl",
        )
        publish_time = _FakeControl(
            class_name="publish_time",
            control_type="GroupControl",
            children=[date_text],
        )
        list_item = _FakeControl(
            class_name="list_item",
            control_type="GroupControl",
            children=[publish_time, card],
        )
        window = _FakeControl(name="browser", children=[list_item])

        with patch("collectfire.wechat_profile._article_window", return_value=window):
            cards = _article_cards(100)

        self.assertEqual(cards, [("Article A 阅读 25", "12月11日", "js_article_card")])

    def test_article_cards_associate_following_text_date_sibling(self):
        card = _FakeControl(
            name="Article B 阅读 18",
            class_name="js_article_card",
            control_type="ButtonControl",
        )
        date_text = _FakeControl(
            name="今天",
            control_type="TextControl",
        )
        container = _FakeControl(
            class_name="article-card-container",
            children=[card, date_text],
        )
        window = _FakeControl(name="browser", children=[container])

        with patch("collectfire.wechat_profile._article_window", return_value=window):
            cards = _article_cards(100)

        self.assertEqual(cards, [("Article B 阅读 18", "今天", "js_article_card")])

    def test_fresh_uia_children_associate_publish_time_group_with_card_sibling(self):
        card = _FreshChildrenControl(
            name="Article Fresh 阅读 25",
            class_name="js_article_card",
            control_type="ButtonControl",
        )
        date_text = _FreshChildrenControl(
            name="12月11日",
            control_type="TextControl",
        )
        publish_time = _FreshChildrenControl(
            class_name="publish_time",
            control_type="GroupControl",
            children=[date_text],
        )
        window = _FreshChildrenControl(
            name="browser",
            children=[publish_time, card],
        )

        first_children = window.GetChildren()
        second_children = window.GetChildren()
        self.assertIsNot(first_children[0], second_children[0])
        self.assertNotEqual(first_children[0], second_children[0])

        with patch("collectfire.wechat_profile._article_window", return_value=window):
            cards = _article_cards(100)

        self.assertEqual(cards, [("Article Fresh 阅读 25", "12月11日", "js_article_card")])

    def test_fresh_uia_children_inherit_list_item_date_through_wrapper(self):
        card = _FreshChildrenControl(
            name="Article Nested 阅读 18",
            class_name="js_article_card",
            control_type="ButtonControl",
        )
        wrapper = _FreshChildrenControl(
            class_name="article-card-wrapper",
            control_type="GroupControl",
            children=[card],
        )
        date_text = _FreshChildrenControl(
            name="12月11日",
            control_type="TextControl",
        )
        publish_time = _FreshChildrenControl(
            class_name="publish_time",
            control_type="GroupControl",
            children=[date_text],
        )
        list_item = _FreshChildrenControl(
            class_name="list_item",
            control_type="GroupControl",
            children=[publish_time, wrapper],
        )
        window = _FreshChildrenControl(name="browser", children=[list_item])

        with patch("collectfire.wechat_profile._article_window", return_value=window):
            cards = _article_cards(100)

        self.assertEqual(cards, [("Article Nested 阅读 18", "12月11日", "js_article_card")])


    def test_today_publish_date_and_elapsed_hours_are_persisted(self):
        card = parse_article_card(
            "Article Today 阅读 17",
            publish_time_hint="今天",
            now=datetime(2026, 12, 18, 9, 30),
        )
        captured_at = "2026-12-18T12:00:00+00:00"

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "profile.sqlite3"
            with patch(
                "collectfire.wechat_profile.utc_now_iso",
                return_value=captured_at,
            ):
                _save_cards(db_path, "Example Account", [card], None)

            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                publish_time = conn.execute(
                    "SELECT publish_time FROM articles"
                ).fetchone()[0]
                elapsed = conn.execute(
                    "SELECT elapsed_hours FROM metrics WHERE metric='views'"
                ).fetchone()[0]

        self.assertEqual(publish_time, "2026-12-18")
        self.assertEqual(elapsed, 12.0)



class ArticleSlotPositionTests(unittest.TestCase):
    def test_mult_article_push_assigns_headline_and_secondary_positions(self):
        cards = [
            parse_article_card(
                "Headline 阅读 100", publish_time_hint="今天", card_class="first_item",
            ),
            parse_article_card(
                "Secondary A 阅读 50", publish_time_hint="今天",
                card_class="other_item js_article_card",
            ),
            parse_article_card(
                "Secondary B 阅读 25", publish_time_hint="今天",
                card_class="other_item js_article_card",
            ),
        ]
        _assign_slot_positions(cards)
        self.assertEqual(
            [(card["slot_type"], card["slot_position"]) for card in cards],
            [("headline", 1), ("secondary", 2), ("secondary", 3)],
        )

    def test_multi_first_class_is_treated_as_headline(self):
        cards = [parse_article_card(
            "Headline 阅读 8", publish_time_hint="今天", card_class="multi-first__item",
        )]
        _assign_slot_positions(cards)
        self.assertEqual((cards[0]["slot_type"], cards[0]["slot_position"]), ("headline", 1))

    def test_single_standalone_card_gets_single_slot(self):
        cards = [parse_article_card(
            "Standalone 阅读 17", publish_time_hint="今天",
            card_class="article-item article-item__image-content",
        )]
        _assign_slot_positions(cards)
        self.assertEqual((cards[0]["slot_type"], cards[0]["slot_position"]), ("single", 1))
        self.assertEqual(cards[0]["card_class"], "article-item article-item__image-content")

    def test_unknown_multicard_layout_falls_back_to_top_down_order(self):
        cards = [
            parse_article_card("Top 阅读 9", publish_time_hint="12月11日"),
            parse_article_card("Middle 阅读 8", publish_time_hint="12月11日"),
            parse_article_card("Bottom 阅读 7", publish_time_hint="12月11日"),
        ]
        _assign_slot_positions(cards)
        self.assertEqual(
            [(card["slot_type"], card["slot_position"]) for card in cards],
            [("headline", 1), ("secondary", 2), ("secondary", 3)],
        )


class SearchFocusRegressionTests(unittest.TestCase):
    def test_inpage_search_prefers_document_edit_and_invoke_for_both_ui_variants(self):
        variants = (
            ("首页带名称", "公众号 / 视频号搜索", "InputView"),
            ("结果页无名称与类名", "", ""),
        )
        for variant, edit_name, edit_class in variants:
            with self.subTest(variant=variant):
                events = []
                account = "Example Account"
                value_pattern = SimpleNamespace(
                    SetValue=lambda value: events.append(("set_value", value))
                )
                edit = _FakeControl(
                    name=edit_name,
                    class_name=edit_class,
                    control_type="EditControl",
                    rect=_FakeRect(100, 180, 300, 220),
                )
                edit.GetValuePattern = lambda: value_pattern
                invoke_pattern = _FakeInvokePattern(
                    lambda: events.append(("invoke_search",))
                )
                search_button = _FakeControl(
                    name="搜索",
                    class_name="",
                    control_type="ButtonControl",
                    invoke_pattern=invoke_pattern,
                    rect=_FakeRect(320, 180, 380, 220),
                )
                document = _FakeControl(
                    class_name="Document",
                    control_type="DocumentControl",
                    children=[edit, search_button],
                )
                # This top-chrome edit must never be mistaken for the in-page input.
                omnibox = _FakeControl(
                    class_name="OmniboxViewViews",
                    control_type="EditControl",
                    rect=_FakeRect(400, 10, 700, 40),
                )
                window = _FakeControl(children=[omnibox, document])

                class FakeAuto:
                    def Click(self, x, y):
                        events.append(("click", x, y))

                    def SetClipboardText(self, value):
                        events.append(("clipboard", value))

                    def SendKeys(self, keys):
                        events.append(("keys", keys))

                auto = FakeAuto()
                window.SetActive = lambda: events.append(("activate",))

                found_edit, found_button = _inpage_search_controls(window)
                self.assertIs(found_edit, edit)
                self.assertIs(found_button, search_button)

                with (
                    patch("collectfire.wechat_profile._article_window", return_value=window),
                    patch("collectfire.wechat_profile._root_window_hwnd", return_value=99),
                    patch("collectfire.wechat_profile._require_uia", return_value=auto),
                    patch("collectfire.wechat_profile.focus_search") as focus,
                    patch("collectfire.wechat_profile.time.sleep"),
                    patch(
                        "ctypes.windll",
                        SimpleNamespace(user32=SimpleNamespace(IsIconic=lambda hwnd: 0)),
                        create=True,
                    ),
                ):
                    result = submit_account_search(100, account, background=False)

                self.assertTrue(result)
                focus.assert_not_called()
                self.assertEqual(
                    events,
                    [
                        ("activate",),
                        ("click", 200, 200),
                        ("clipboard", account),
                        ("keys", "{Ctrl}a{Ctrl}v"),
                        ("invoke_search",),
                    ],
                )
                self.assertTrue(invoke_pattern.invoked)
                self.assertFalse(any(item == ("keys", "{Enter}") for item in events))
                self.assertFalse(any(item and item[0] == "set_value" for item in events))

    def test_inpage_search_without_invoke_pattern_uses_safe_button_center_click(self):
        events = []
        edit = _FakeControl(
            control_type="EditControl",
            rect=_FakeRect(100, 180, 300, 220),
        )
        search_button = _FakeControl(
            name="搜索",
            control_type="ButtonControl",
            rect=_FakeRect(320, 180, 380, 220),
        )
        document = _FakeControl(
            control_type="DocumentControl",
            children=[edit, search_button],
        )
        window = _FakeControl(children=[document])
        window.SetActive = lambda: events.append(("activate",))

        class FakeAuto:
            def Click(self, x, y):
                events.append(("click", x, y))

            def SetClipboardText(self, value):
                events.append(("clipboard", value))

            def SendKeys(self, keys):
                events.append(("keys", keys))

        with (
            patch("collectfire.wechat_profile._article_window", return_value=window),
            patch("collectfire.wechat_profile._root_window_hwnd", return_value=99),
            patch("collectfire.wechat_profile._require_uia", return_value=FakeAuto()),
            patch("collectfire.wechat_profile.focus_search") as focus,
            patch("collectfire.wechat_profile.time.sleep"),
            patch(
                "ctypes.windll",
                SimpleNamespace(user32=SimpleNamespace(IsIconic=lambda hwnd: 0)),
                create=True,
            ),
        ):
            result = submit_account_search(100, "Example Account", background=False)

        self.assertTrue(result)
        focus.assert_not_called()
        self.assertEqual(
            events,
            [
                ("activate",),
                ("click", 200, 200),
                ("clipboard", "Example Account"),
                ("keys", "{Ctrl}a{Ctrl}v"),
                ("click", 350, 200),
            ],
        )

    def test_missing_document_search_controls_falls_back_to_legacy_omnibox(self):
        class FakeValuePattern:
            def __init__(self):
                self.value = None

            def SetValue(self, value):
                self.value = value

        pattern = FakeValuePattern()

        class FocusedEditor:
            ClassName = "OmniboxViewViews"
            ControlTypeName = "EditControl"

            def GetValuePattern(self):
                return pattern

        class FakeAuto:
            def __init__(self):
                self.keys = []

            def GetFocusedControl(self):
                return FocusedEditor()

            def SendKeys(self, keys):
                self.keys.append(keys)

        window = _FakeControl(name="browser")
        auto = FakeAuto()
        with (
            patch("collectfire.wechat_profile._article_window", return_value=window),
            patch("collectfire.wechat_profile.focus_search", return_value=True) as focus,
            patch("collectfire.wechat_profile._require_uia", return_value=auto),
            patch("collectfire.wechat_profile._submit_inpage_search") as submit_inpage,
            patch("collectfire.wechat_profile.time.sleep"),
        ):
            result = submit_account_search(100, "Example Account", background=False)

        self.assertTrue(result)
        focus.assert_called_once_with(100, background=False)
        submit_inpage.assert_not_called()
        self.assertEqual(pattern.value, "Example Account")
        self.assertEqual(auto.keys, ["{Enter}"])

    def test_expanded_search_editor_is_focused_without_clicking_location_magnifier(self):
        editor = _FakeControl(
            class_name="OmniboxViewViews",
            control_type="EditControl",
            rect=_FakeRect(150, 30, 410, 60),
        )
        location = _FakeControl(
            class_name="LocationBarView",
            control_type="PaneControl",
            children=[editor],
            rect=_FakeRect(120, 30, 420, 60),
        )
        window = _FakeControl(
            name="browser",
            children=[location],
            rect=_FakeRect(100, 10, 900, 700),
        )
        window.activated = False
        window.SetActive = lambda: setattr(window, "activated", True)

        class FakeAuto:
            def __init__(self):
                self.clicks = []
                self.focused = None

            def Click(self, x, y):
                self.clicks.append((x, y))

            def GetFocusedControl(self):
                return self.focused

        auto = FakeAuto()
        focus_calls = []

        def set_focus():
            focus_calls.append(True)
            auto.focused = editor

        editor.SetFocus = set_focus

        with (
            patch("collectfire.wechat_profile._article_window", return_value=window),
            patch("collectfire.wechat_profile._require_uia", return_value=auto),
            patch("collectfire.wechat_profile.time.sleep"),
        ):
            result = focus_search(100, background=False)

        self.assertTrue(result)
        self.assertTrue(window.activated)
        self.assertEqual(focus_calls, [True])
        self.assertEqual(auto.clicks, [])

    def test_newly_expanded_editor_is_focused_instead_of_blind_top_chrome_click(self):
        collapsed_editor = _FakeControl(
            class_name="OmniboxViewViews",
            control_type="PaneControl",
            rect=_FakeRect(0, 0, 0, 0),
        )
        location = _FakeControl(
            class_name="LocationBarView",
            control_type="PaneControl",
            children=[collapsed_editor],
            rect=_FakeRect(120, 30, 420, 60),
        )
        window = _FakeControl(
            name="browser",
            children=[location],
            rect=_FakeRect(100, 10, 900, 700),
        )
        window.SetActive = lambda: None
        document = _FakeControl(
            class_name="DocumentControl",
            control_type="DocumentControl",
        )

        class FakeAuto:
            def __init__(self):
                self.clicks = []
                self.focused = document

            def Click(self, x, y):
                self.clicks.append((x, y))
                if (x, y) == (
                    (location.BoundingRectangle.left + location.BoundingRectangle.right) // 2,
                    (location.BoundingRectangle.top + location.BoundingRectangle.bottom) // 2,
                ):
                    # The magnifier expands the editor, but Chromium leaves focus
                    # on the document until the newly visible editor is focused.
                    collapsed_editor.BoundingRectangle = _FakeRect(150, 30, 410, 60)

            def GetFocusedControl(self):
                return self.focused

        auto = FakeAuto()
        focus_calls = []

        def set_focus():
            focus_calls.append(True)
            auto.focused = collapsed_editor

        collapsed_editor.SetFocus = set_focus

        with (
            patch("collectfire.wechat_profile._article_window", return_value=window),
            patch("collectfire.wechat_profile._require_uia", return_value=auto),
            patch("collectfire.wechat_profile.time.sleep"),
        ):
            result = focus_search(100, background=False)

        self.assertTrue(result)
        self.assertEqual(focus_calls, [True])
        self.assertEqual(
            auto.clicks,
            [(
                (location.BoundingRectangle.left + location.BoundingRectangle.right) // 2,
                (location.BoundingRectangle.top + location.BoundingRectangle.bottom) // 2,
            )],
        )
        self.assertNotIn(
            (window.BoundingRectangle.left + 50, window.BoundingRectangle.top + 15),
            auto.clicks,
        )

    def test_expanded_but_unfocusable_editor_is_not_toggled_again(self):
        editor = _FakeControl(
            class_name="OmniboxViewViews",
            control_type="PaneControl",
            rect=_FakeRect(0, 0, 0, 0),
        )
        location = _FakeControl(
            class_name="LocationBarView",
            control_type="PaneControl",
            children=[editor],
            rect=_FakeRect(120, 30, 420, 60),
        )
        window = _FakeControl(
            name="browser",
            children=[location],
            rect=_FakeRect(100, 10, 900, 700),
        )
        window.SetActive = lambda: None
        document = _FakeControl(
            class_name="DocumentControl",
            control_type="DocumentControl",
        )

        class FakeAuto:
            def __init__(self):
                self.clicks = []

            def Click(self, x, y):
                self.clicks.append((x, y))
                if (x, y) == (
                    (location.BoundingRectangle.left + location.BoundingRectangle.right) // 2,
                    (location.BoundingRectangle.top + location.BoundingRectangle.bottom) // 2,
                ):
                    editor.BoundingRectangle = _FakeRect(150, 30, 410, 60)

            def GetFocusedControl(self):
                return document

        auto = FakeAuto()

        def fail_set_focus():
            raise RuntimeError("focus unavailable")

        editor.SetFocus = fail_set_focus

        with (
            patch("collectfire.wechat_profile._article_window", return_value=window),
            patch("collectfire.wechat_profile._require_uia", return_value=auto),
            patch("collectfire.wechat_profile.time.sleep"),
        ):
            result = focus_search(100, background=False)

        location_point = (
            (location.BoundingRectangle.left + location.BoundingRectangle.right) // 2,
            (location.BoundingRectangle.top + location.BoundingRectangle.bottom) // 2,
        )
        self.assertFalse(result)
        self.assertEqual(auto.clicks.count(location_point), 1)

    def test_expanded_search_editor_accepts_matching_browser_window_focus_after_center_click(self):
        editor = _FakeControl(
            class_name="OmniboxViewViews",
            control_type="EditControl",
            rect=_FakeRect(150, 30, 410, 60),
        )
        location = _FakeControl(
            class_name="LocationBarView",
            children=[editor],
            rect=_FakeRect(120, 30, 420, 60),
        )
        window = _FakeControl(
            name="browser",
            children=[location],
            rect=_FakeRect(100, 10, 900, 700),
        )
        window.ControlTypeName = "WindowControl"
        window.ClassName = "Chrome_WidgetWin_0"
        window.NativeWindowHandle = 200
        window.SetActive = lambda: None

        class FakeAuto:
            def __init__(self):
                self.clicks = []
                self.focused = None

            def Click(self, x, y):
                self.clicks.append((x, y))
                self.focused = window

            def GetFocusedControl(self):
                return self.focused

        auto = FakeAuto()
        editor.SetFocus = lambda: None

        with (
            patch("collectfire.wechat_profile._article_window", return_value=window),
            patch("collectfire.wechat_profile._root_window_hwnd", return_value=200),
            patch("collectfire.wechat_profile._require_uia", return_value=auto),
            patch("collectfire.wechat_profile.time.sleep") as sleep,
        ):
            result = focus_search(100, background=False)

        self.assertTrue(result)
        self.assertEqual(auto.clicks, [(280, 45)])
        sleep.assert_any_call(0.15)

    def test_browser_window_focus_without_native_handle_requires_current_window_match(self):
        window = _FakeControl()
        window.ControlTypeName = "WindowControl"
        window.ClassName = "Chrome_WidgetWin_0"
        window.NativeWindowHandle = 0
        other_window = _FakeControl()
        other_window.ControlTypeName = "WindowControl"
        other_window.ClassName = "Chrome_WidgetWin_0"
        other_window.NativeWindowHandle = 0

        with patch(
            "collectfire.wechat_profile._article_window",
            return_value=window,
        ):
            self.assertTrue(_is_browser_window_focused(window, 100))
            self.assertFalse(_is_browser_window_focused(other_window, 100))

    def test_expanded_editor_rejects_document_and_unmatched_browser_window_focus(self):
        for focused in (
            _FakeControl(class_name="Document", control_type="DocumentControl"),
            _FakeControl(class_name="Chrome_WidgetWin_0", control_type="WindowControl", hwnd=999),
        ):
            with self.subTest(focused_type=focused.ControlTypeName, hwnd=focused.NativeWindowHandle):
                editor = _FakeControl(
                    class_name="OmniboxViewViews",
                    control_type="EditControl",
                    rect=_FakeRect(150, 30, 410, 60),
                )
                location = _FakeControl(
                    class_name="LocationBarView",
                    children=[editor],
                    rect=_FakeRect(120, 30, 420, 60),
                )
                window = _FakeControl(
                    name="browser",
                    children=[location],
                    rect=_FakeRect(100, 10, 900, 700),
                )
                window.ControlTypeName = "WindowControl"
                window.ClassName = "Chrome_WidgetWin_0"
                window.NativeWindowHandle = 100
                window.SetActive = lambda: None

                class FakeAuto:
                    def __init__(self):
                        self.clicks = []

                    def Click(self, x, y):
                        self.clicks.append((x, y))

                    def GetFocusedControl(self):
                        return focused

                auto = FakeAuto()
                editor.SetFocus = lambda: None

                with (
                    patch("collectfire.wechat_profile._article_window", return_value=window),
                    patch("collectfire.wechat_profile._root_window_hwnd", return_value=200),
                    patch("collectfire.wechat_profile._require_uia", return_value=auto),
                    patch("collectfire.wechat_profile.time.sleep"),
                ):
                    result = focus_search(100, background=False)

                self.assertFalse(result)
                self.assertEqual(auto.clicks, [(280, 45)])

    def test_foreground_submit_does_not_precheck_collapsed_search_editor(self):
        class FakeValuePattern:
            def __init__(self):
                self.value = None

            def SetValue(self, value):
                self.value = value

        class FocusedEditor:
            def __init__(self):
                self.pattern = FakeValuePattern()
                self.ClassName = "OmniboxViewViews"
                self.ControlTypeName = "EditControl"

            def GetValuePattern(self):
                return self.pattern

        class FakeAuto:
            def __init__(self):
                self.focused = FocusedEditor()
                self.keys = []

            def GetFocusedControl(self):
                return self.focused

            def SendKeys(self, keys):
                self.keys.append(keys)

        auto = FakeAuto()
        window = _FakeControl(name="browser")
        with (
            patch("collectfire.wechat_profile._article_window", return_value=window),
            patch(
                "collectfire.wechat_profile._search_editor", return_value=None
            ) as search_editor,
            patch("collectfire.wechat_profile.focus_search", return_value=True),
            patch("collectfire.wechat_profile._require_uia", return_value=auto),
            patch("collectfire.wechat_profile.time.sleep"),
        ):
            result = submit_account_search(100, "Example Account", background=False)

        self.assertTrue(result)
        search_editor.assert_not_called()
        self.assertEqual(auto.focused.pattern.value, "Example Account")
        self.assertEqual(auto.keys, ["{Enter}"])

    def test_foreground_submit_falls_back_to_expanded_editor_when_window_has_focus(self):
        class FakeValuePattern:
            def __init__(self):
                self.value = None

            def SetValue(self, value):
                self.value = value

        editor = _FakeControl(
            class_name="OmniboxViewViews",
            control_type="EditControl",
            rect=_FakeRect(150, 30, 410, 60),
        )
        pattern = FakeValuePattern()
        editor.GetValuePattern = lambda: pattern
        location = _FakeControl(
            class_name="LocationBarView",
            children=[editor],
        )
        window = _FakeControl(
            name="browser",
            class_name="Chrome_WidgetWin_0",
            control_type="WindowControl",
            children=[location],
        )

        class FakeAuto:
            def __init__(self):
                self.keys = []

            def GetFocusedControl(self):
                return window

            def SendKeys(self, keys):
                self.keys.append(keys)

        auto = FakeAuto()
        self.assertFalse(hasattr(window, "GetValuePattern"))
        with (
            patch("collectfire.wechat_profile._article_window", return_value=window),
            patch("collectfire.wechat_profile.focus_search", return_value=True),
            patch("collectfire.wechat_profile._require_uia", return_value=auto),
            patch("collectfire.wechat_profile.time.sleep") as sleep,
        ):
            result = submit_account_search(
                100, "Example Account", background=False
            )

        self.assertTrue(result)
        self.assertEqual(pattern.value, "Example Account")
        self.assertEqual(auto.keys, ["{Enter}"])
        sleep.assert_any_call(0.3)


class AccountIdentityAndBackgroundTests(unittest.TestCase):
    def test_account_matching_is_exact_after_normalization(self):
        exact = _FakeControl(name="公众号：Example Account")
        partial = _FakeControl(name="Example Account Mirror")
        self.assertTrue(_control_matches_account(exact, "Example Account"))
        self.assertFalse(_control_matches_account(partial, "Example Account"))

    def test_header_detail_matches_exact_nested_text_control_only(self):
        def make_window(display_name):
            pattern = _FakeInvokePattern()
            account_text = _FakeControl(
                name=display_name,
                class_name="",
                control_type="TextControl",
            )
            highlight = _FakeControl(
                name="",
                class_name="highlight",
                control_type="TextControl",
                children=[account_text],
            )
            header = _FakeControl(
                name=f"{display_name} 公众号 账号简介与其他描述",
                class_name="header-detail",
                control_type="ButtonControl",
                children=[highlight],
                invoke_pattern=pattern,
            )
            return _FakeControl(children=[header]), pattern, header

        exact_window, exact_pattern, exact_header = make_window("Example Account")
        self.assertTrue(_header_matches_account(exact_header, "Example Account"))
        with (
            patch("collectfire.wechat_profile._article_window", return_value=exact_window),
            patch("collectfire.wechat_profile.detect_profile_safety_prompt", return_value=""),
            patch("collectfire.wechat_profile.time.sleep"),
        ):
            exact_status = open_account_profile(
                100, "Example Account", timeout_s=0.1, background=True
            )
        self.assertEqual(exact_status, "opened")
        self.assertTrue(exact_pattern.invoked)

        near_window, near_pattern, near_header = make_window("Example Account研究")
        self.assertFalse(_header_matches_account(near_header, "Example Account"))

        # Legacy layouts without an exact nested TextControl may use the header's
        # own name, but only when the independent 公众号 label follows the exact name.
        fallback_exact = _FakeControl(
            name="Example Account 公众号 简介内容",
            class_name="header-detail",
            control_type="ButtonControl",
        )
        fallback_partial = _FakeControl(
            name="Example AccountMirror 公众号 简介内容",
            class_name="header-detail",
            control_type="ButtonControl",
        )
        self.assertTrue(_header_matches_account(fallback_exact, "Example Account"))
        self.assertFalse(_header_matches_account(fallback_partial, "Example Account"))

        with (
            patch("collectfire.wechat_profile._article_window", return_value=near_window),
            patch("collectfire.wechat_profile.detect_profile_safety_prompt", return_value=""),
            patch("collectfire.wechat_profile.time.sleep"),
        ):
            near_status = open_account_profile(
                100, "Example Account", timeout_s=0.1, background=True
            )
        self.assertEqual(near_status, "account_mismatch")
        self.assertFalse(near_pattern.invoked)

    def test_duplicate_exact_account_headers_fail_closed(self):
        first_pattern = _FakeInvokePattern()
        second_pattern = _FakeInvokePattern()
        first = _FakeControl(
            name="Example Account",
            class_name="header-detail",
            control_type="ButtonControl",
            invoke_pattern=first_pattern,
        )
        second = _FakeControl(
            name="Example Account",
            class_name="header-detail",
            control_type="ButtonControl",
            invoke_pattern=second_pattern,
        )
        window = _FakeControl(children=[first, second])

        with (
            patch("collectfire.wechat_profile._article_window", return_value=window),
            patch("collectfire.wechat_profile.detect_profile_safety_prompt", return_value=""),
            patch("collectfire.wechat_profile.time.sleep"),
        ):
            status = open_account_profile(
                100, "Example Account", timeout_s=0.1, background=True
            )

        self.assertEqual(status, "account_mismatch")
        self.assertFalse(first_pattern.invoked)
        self.assertFalse(second_pattern.invoked)

    def test_background_action_fails_without_foreground_fallback(self):
        control = _FakeControl(name="not-invokable")
        with (
            patch("collectfire.wechat_profile._post_message", return_value=False),
            self.assertRaises(BackgroundActionUnsupported),
        ):
            _activate_control(control, background=True)


    def test_required_foreground_step_returns_background_action_unsupported(self):
        with (
            patch("collectfire.wechat_profile.snapshot_wechatappex_hwnds", return_value={100}),
            patch("collectfire.wechat_profile._article_window", return_value=_FakeControl()),
            patch("collectfire.wechat_profile.detect_profile_safety_prompt", return_value=""),
            patch(
                "collectfire.wechat_profile.submit_account_search",
                side_effect=BackgroundActionUnsupported(),
            ),
            patch(
                "collectfire.wechat_profile._close_new_wechatappex_windows",
                return_value={"closed_hwnds": [], "errors": []},
            ),
            patch("collectfire.wechat_profile.utc_now_iso", return_value="2026-12-18T12:00:00+00:00"),
        ):
            result = collect_account_profile(100, "Example Account", background=True)

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.save_error, "background_action_unsupported")

    def test_snapshot_failure_skips_potentially_unsafe_window_cleanup(self):
        with (
            patch(
                "collectfire.wechat_profile.snapshot_wechatappex_hwnds",
                side_effect=RuntimeError("window enumeration unavailable"),
            ),
            patch("collectfire.wechat_profile._article_window", return_value=_FakeControl()),
            patch("collectfire.wechat_profile.detect_profile_safety_prompt", return_value=""),
            patch(
                "collectfire.wechat_profile.submit_account_search",
                side_effect=BackgroundActionUnsupported(),
            ),
            patch("collectfire.wechat_profile._close_new_wechatappex_windows") as cleanup,
            patch("collectfire.wechat_profile.utc_now_iso", return_value="2026-12-18T12:00:00+00:00"),
        ):
            result = collect_account_profile(100, "Example Account", background=True)

        cleanup.assert_not_called()
        self.assertIn(
            "initial_window_snapshot_unavailable_cleanup_skipped",
            result.ui_variant["window_cleanup"]["errors"][0]["error"],
        )

    def test_profile_batch_circuit_breaker_trips_at_three_failures(self):
        self.assertFalse(profile_failure_limit_reached(0))
        self.assertFalse(profile_failure_limit_reached(2))
        self.assertTrue(profile_failure_limit_reached(3))
        self.assertTrue(profile_failure_limit_reached(4))


class RootWindowLifecycleTests(unittest.TestCase):
    def test_root_window_hwnd_uses_ga_root_and_falls_back_to_child(self):
        class FakeUser32:
            def __init__(self, root):
                self.root = root
                self.calls = []

            def GetAncestor(self, hwnd, flag):
                self.calls.append((hwnd.value, flag))
                return self.root

        user32 = FakeUser32(900)
        with patch("ctypes.windll", SimpleNamespace(user32=user32), create=True):
            self.assertEqual(_root_window_hwnd(123), 900)
        self.assertEqual(user32.calls, [(123, 2)])

        user32 = FakeUser32(0)
        with patch("ctypes.windll", SimpleNamespace(user32=user32), create=True):
            self.assertEqual(_root_window_hwnd(123), 123)

    def test_focus_search_restores_minimized_root_before_activating_window(self):
        editor = _FakeControl(
            class_name="OmniboxViewViews",
            control_type="EditControl",
            rect=_FakeRect(150, 30, 410, 60),
        )
        location = _FakeControl(
            class_name="LocationBarView",
            children=[editor],
            rect=_FakeRect(120, 30, 420, 60),
        )
        window = _FakeControl(children=[location])
        events = []

        class FakeUser32:
            def IsIconic(self, hwnd):
                events.append(("is_iconic", hwnd.value))
                return 1

            def ShowWindow(self, hwnd, command):
                events.append(("show", hwnd.value, command))

        class FakeAuto:
            focused = None

            def GetFocusedControl(self):
                return self.focused

        auto = FakeAuto()
        editor.SetFocus = lambda: setattr(auto, "focused", editor)
        window.SetActive = lambda: events.append(("activate",))

        with (
            patch("collectfire.wechat_profile._article_window", return_value=window),
            patch("collectfire.wechat_profile._root_window_hwnd", return_value=901),
            patch("collectfire.wechat_profile._require_uia", return_value=auto),
            patch("ctypes.windll", SimpleNamespace(user32=FakeUser32()), create=True),
            patch("collectfire.wechat_profile.time.sleep"),
        ):
            self.assertTrue(focus_search(123, background=False))

        self.assertEqual(events, [
            ("is_iconic", 901), ("show", 901, 9), ("activate",),
        ])

    def test_minimize_validated_wechatappex_hwnd_minimizes_root_ancestor(self):
        shown = []

        class FakeUser32:
            def ShowWindow(self, hwnd, command):
                shown.append((hwnd.value, command))

        with (
            patch(
                "collectfire.uia.verify_window",
                return_value={"process": "wechatappex.exe"},
            ),
            patch("collectfire.wechat_profile._root_window_hwnd", return_value=902),
            patch("ctypes.windll", SimpleNamespace(user32=FakeUser32()), create=True),
        ):
            self.assertTrue(minimize_wechatappex_window(123))

        self.assertEqual(shown, [(902, 6)])


class BrowserTabCleanupTests(unittest.TestCase):
    def test_safe_click_rejects_all_four_close_buttons_and_offscreen_points(self):
        window_close = _FakeControl(
            name="关闭", class_name="ImageButton", control_type="ButtonControl",
            rect=_FakeRect(10, 10, 30, 30),
        )
        sidebar_close = _FakeControl(
            name="关闭", class_name="ImageButton", control_type="ButtonControl",
            rect=_FakeRect(50, 10, 70, 30),
        )
        initial_tab_close = _FakeControl(
            name="关闭", class_name="ImageButton", control_type="ButtonControl",
            rect=_FakeRect(90, 10, 110, 30),
        )
        extra_tab_close = _FakeControl(
            name="关闭", class_name="ImageButton", control_type="ButtonControl",
            rect=_FakeRect(130, 10, 150, 30),
        )
        window = _FakeControl(children=[
            window_close, sidebar_close, initial_tab_close, extra_tab_close,
        ])

        class FakeAuto:
            def __init__(self):
                self.clicks = []

            def Click(self, x, y):
                self.clicks.append((x, y))

        auto = FakeAuto()
        for point in ((20, 20), (60, 20), (100, 20), (140, 20), (8, 20)):
            with self.subTest(point=point):
                self.assertFalse(_safe_click_point(window, *point, auto))
        self.assertFalse(_safe_click_point(window, -32000, -32000, auto))
        self.assertFalse(_safe_click_point(window, 100, -32000, auto))
        self.assertTrue(_safe_click_point(window, 300, 300, auto))
        self.assertEqual(auto.clicks, [(300, 300)])

    def test_tab_cleanup_only_invokes_new_tab_close_not_sidebar_or_window_close(self):
        root = _FakeControl()
        invoked = []

        window_close = _FakeControl(
            name="关闭", class_name="ImageButton", control_type="ButtonControl",
            invoke_pattern=_FakeInvokePattern(lambda: invoked.append("window")),
            rect=_FakeRect(5, 5, 25, 25),
        )
        sidebar_close = _FakeControl(
            name="关闭", class_name="ImageButton", control_type="ButtonControl",
            invoke_pattern=_FakeInvokePattern(lambda: invoked.append("sidebar")),
            rect=_FakeRect(35, 5, 55, 25),
        )

        def make_tab(name, left, key):
            def close_tab():
                invoked.append(key)
                root._children.remove(tab)

            close_button = _FakeControl(
                name="关闭", class_name="ImageButton", control_type="ButtonControl",
                invoke_pattern=_FakeInvokePattern(close_tab),
                rect=_FakeRect(left + 110, 5, left + 130, 25),
            )
            tab = _FakeControl(
                name=name, class_name="Tab", control_type="PaneControl",
                children=[close_button],
                rect=_FakeRect(left, 0, left + 140, 36),
            )
            return tab

        initial_tab = make_tab("Tab initial", 70, "initial_tab")
        new_tab = make_tab("Tab new", 220, "new_tab")
        root._children = [window_close, sidebar_close, initial_tab, new_tab]
        for child in root._children:
            child._parent = root

        with patch("collectfire.wechat_profile._article_window", return_value=root):
            cleanup = _close_extra_browser_tabs(100, baseline_tabs=1, background=True)

        self.assertEqual(invoked, ["new_tab"])
        self.assertEqual(cleanup["closed_tabs"], 1)
        self.assertEqual(cleanup["remaining_tabs"], 1)
        self.assertEqual(cleanup["errors"], [])
        self.assertIn(initial_tab, root._children)
        self.assertNotIn(new_tab, root._children)
        self.assertIn(window_close, root._children)
        self.assertIn(sidebar_close, root._children)

    def test_snapshot_ignores_dropdown_artifacts_and_closes_new_tabs_right_to_left(self):
        root = _FakeControl()
        closed_order = []
        tabs = {}

        def make_tab(number, left):
            def remove_tab():
                closed_order.append(number)
                root._children.remove(tabs[number])

            close_pattern = _FakeInvokePattern(remove_tab)
            close_button = _FakeControl(
                name="关闭",
                class_name="ImageButton",
                control_type="ButtonControl",
                invoke_pattern=close_pattern,
            )
            tab = _FakeControl(
                name=f"Tab {number}",
                class_name="Tab",
                control_type="PaneControl",
                children=[close_button],
                rect=_FakeRect(left, 0, left + 140, 36),
            )
            tabs[number] = tab
            return tab

        baseline_one = make_tab(1, 10)
        baseline_two = make_tab(2, 160)
        dropdown_zero_tab = _FakeControl(
            name="hidden dropdown tab",
            class_name="Tab",
            control_type="PaneControl",
            rect=_FakeRect(0, 0, 0, 0),
        )
        dropdown = _FakeControl(
            name="",
            class_name="DropDownTabRowView",
            control_type="PaneControl",
            children=[dropdown_zero_tab],
            rect=_FakeRect(0, 0, 0, 0),
        )
        root._children = [baseline_one, baseline_two, dropdown]
        for child in root._children:
            child._parent = root

        with patch("collectfire.wechat_profile._article_window", return_value=root):
            baseline = snapshot_browser_tab_count(100)
            self.assertEqual(baseline, 2)

            extra_three = make_tab(3, 310)
            extra_four = make_tab(4, 460)
            root._children[-1:-1] = [extra_three, extra_four]
            extra_three._parent = root
            extra_four._parent = root

            cleanup = _close_extra_browser_tabs(100, baseline, background=True)
            self.assertEqual(snapshot_browser_tab_count(100), 2)

        self.assertEqual(closed_order, [4, 3])
        self.assertEqual(cleanup["baseline_tabs"], 2)
        self.assertEqual(cleanup["closed_tabs"], 2)
        self.assertEqual(cleanup["remaining_tabs"], 2)
        self.assertEqual(cleanup["errors"], [])
        self.assertIn(baseline_one, root._children)
        self.assertIn(baseline_two, root._children)
        self.assertIn(dropdown, root._children)

    def test_close_uses_click_fallback_only_in_foreground_mode(self):
        class FailingInvokePattern:
            def Invoke(self):
                raise RuntimeError("InvokePattern rejected")

        def make_window():
            root = _FakeControl()
            clicks = []
            baseline = _FakeControl(
                name="original",
                class_name="Tab",
                control_type="PaneControl",
                rect=_FakeRect(10, 0, 150, 36),
            )
            extra_close = _FakeControl(
                name="关闭",
                class_name="ImageButton",
                control_type="ButtonControl",
                invoke_pattern=FailingInvokePattern(),
            )
            extra = _FakeControl(
                name="extra",
                class_name="Tab",
                control_type="PaneControl",
                children=[extra_close],
                rect=_FakeRect(200, 0, 340, 36),
            )
            root._children = [baseline, extra]
            baseline._parent = root
            extra._parent = root

            def click_close():
                clicks.append(True)
                root._children.remove(extra)

            extra_close.Click = click_close
            return root, extra_close, clicks

        foreground_root, foreground_button, foreground_clicks = make_window()
        with patch(
            "collectfire.wechat_profile._article_window",
            return_value=foreground_root,
        ):
            foreground = _close_extra_browser_tabs(
                100, baseline_tabs=1, background=False
            )
        self.assertEqual(foreground_clicks, [True])
        self.assertEqual(foreground["closed_tabs"], 1)
        self.assertEqual(foreground["remaining_tabs"], 1)
        self.assertEqual(foreground["errors"], [])

        background_root, background_button, background_clicks = make_window()
        with patch(
            "collectfire.wechat_profile._article_window",
            return_value=background_root,
        ):
            background = _close_extra_browser_tabs(
                100, baseline_tabs=1, background=True
            )
        self.assertEqual(background_clicks, [])
        self.assertEqual(background["closed_tabs"], 0)
        self.assertEqual(background["remaining_tabs"], 2)
        self.assertEqual(len(background["errors"]), 1)

    def test_cleanup_preserves_the_single_initial_tab(self):
        root = _FakeControl()
        tabs = {}
        closed = []

        def make_tab(number, left):
            def remove_tab():
                closed.append(number)
                root._children.remove(tabs[number])

            close_button = _FakeControl(
                name="关闭",
                class_name="ImageButton",
                control_type="ButtonControl",
                invoke_pattern=_FakeInvokePattern(remove_tab),
            )
            tab = _FakeControl(
                name=f"Tab {number}",
                class_name="Tab",
                control_type="PaneControl",
                children=[close_button],
                rect=_FakeRect(left, 0, left + 140, 36),
            )
            tabs[number] = tab
            return tab

        original = make_tab(1, 10)
        dropdown_zero_tab = _FakeControl(
            name="hidden",
            class_name="Tab",
            control_type="PaneControl",
            rect=_FakeRect(0, 0, 0, 0),
        )
        dropdown = _FakeControl(
            class_name="DropDownTabRowView",
            control_type="PaneControl",
            children=[dropdown_zero_tab],
            rect=_FakeRect(0, 0, 0, 0),
        )
        root._children = [original, dropdown]
        original._parent = root
        dropdown._parent = root

        with patch("collectfire.wechat_profile._article_window", return_value=root):
            baseline = snapshot_browser_tab_count(100)
            self.assertEqual(baseline, 1)

            extra = make_tab(2, 200)
            root._children.insert(1, extra)
            extra._parent = root

            cleanup = _close_extra_browser_tabs(100, baseline, background=True)

        self.assertEqual(closed, [2])
        self.assertEqual(cleanup["baseline_tabs"], 1)
        self.assertEqual(cleanup["closed_tabs"], 1)
        self.assertEqual(cleanup["remaining_tabs"], 1)
        self.assertEqual(cleanup["errors"], [])
        self.assertIn(original, root._children)



class ProfileCliOptionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cli_path = (
            Path(__file__).resolve().parents[1]
            / ".agents" / "skills" / "collect-fire" / "scripts" / "collectfire_cli.py"
        )
        spec = importlib.util.spec_from_file_location("collectfire_cli_for_tests", cli_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load CLI module from {cli_path}")
        cls.cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.cli)

    def test_profile_commands_default_to_foreground_and_minimize(self):
        parser = self.cli.build_parser()
        argument_sets = (
            ["profile-collect", "--hwnd", "123", "--account", "Example Account"],
            ["profile-batch"],
        )
        for argv in argument_sets:
            with self.subTest(command=argv[0]):
                args = parser.parse_args(argv)
                self.assertFalse(args.background)
                self.assertTrue(args.minimize_on_finish)

    def test_navigation_helpers_default_to_foreground_interaction(self):
        functions = (
            _activate_control,
            _scroll_container,
            focus_search,
            submit_account_search,
            open_account_profile,
            open_articles_tab,
            scroll_profile,
            collect_account_profile,
        )
        for function in functions:
            with self.subTest(function=function.__name__):
                self.assertFalse(inspect.signature(function).parameters["background"].default)

    def test_background_and_no_minimize_are_explicit_opt_ins(self):
        args = self.cli.build_parser().parse_args([
            "profile-collect", "--hwnd", "123", "--account", "Example Account",
            "--background", "--no-minimize",
        ])
        self.assertTrue(args.background)
        self.assertFalse(args.minimize_on_finish)

    def test_profile_browser_hwnd_falls_back_to_unique_embedded_browser(self):
        embedded = {
            "hwnd": 456,
            "pid": 789,
            "process": "wechatappex.exe",
            "class": "Chrome_WidgetWin_0",
            "parent_hwnd": 123,
            "embedded": True,
        }
        with (
            patch.object(self.cli, "enumerate_weixin_windows", return_value=[]),
            patch.object(self.cli, "enumerate_embedded_browser_windows", return_value=[embedded]),
            patch.object(
                self.cli, "verify_window",
                return_value={"process": "wechatappex.exe"},
            ) as verify,
        ):
            self.assertEqual(self.cli._profile_browser_hwnd(), 456)
        verify.assert_called_once_with(456)

    def test_profile_browser_hwnd_prefers_unique_top_level_window(self):
        top_level = {
            "hwnd": 222,
            "pid": 333,
            "process": "wechatappex.exe",
            "class": "TopLevelClass",
        }
        with (
            patch.object(self.cli, "enumerate_weixin_windows", return_value=[top_level]),
            patch.object(
                self.cli, "enumerate_embedded_browser_windows",
                side_effect=AssertionError("embedded fallback must not run"),
            ),
            patch.object(
                self.cli, "verify_window",
                return_value={"process": "wechatappex.exe"},
            ),
        ):
            self.assertEqual(self.cli._profile_browser_hwnd(), 222)

    def test_profile_browser_hwnd_rejects_multiple_embedded_candidates(self):
        embedded = [
            {
                "hwnd": hwnd, "process": "wechatappex.exe",
                "class": "Chrome_WidgetWin_0", "embedded": True,
            }
            for hwnd in (456, 457)
        ]
        with (
            patch.object(self.cli, "enumerate_weixin_windows", return_value=[]),
            patch.object(self.cli, "enumerate_embedded_browser_windows", return_value=embedded),
        ):
            with self.assertRaisesRegex(RuntimeError, "found 2 embedded"):
                self.cli._profile_browser_hwnd()

    def test_profile_batch_does_not_trip_on_three_account_mismatches(self):
        accounts = ["Missing Account A", "Missing Account B", "Missing Account C"]

        class FakeProfileResult:
            def __init__(self, account):
                self.account = account
                self.status = "account_mismatch"
                self.cards = []
                self.save_error = ""
                self.finished_at = "2026-12-21T00:00:00+00:00"

            def as_dict(self):
                return {
                    "account": self.account,
                    "hwnd": 123,
                    "status": self.status,
                    "cards": 0,
                    "with_views": 0,
                    "censored_views": 0,
                    "save_error": self.save_error,
                    "ui_variant": {},
                    "started_at": "",
                    "finished_at": self.finished_at,
                }

        fake_results = [FakeProfileResult(account) for account in accounts]
        args = self.cli.build_parser().parse_args([
            "profile-batch", "--no-minimize", "--delay", "0",
        ])

        with (
            patch.object(self.cli, "_load_whitelisted_accounts", return_value=accounts),
            patch.object(self.cli, "_load_profile_batch_state", return_value={"accounts": {}}),
            patch.object(self.cli, "snapshot_wechatappex_hwnds", return_value=set()),
            patch.object(self.cli, "_profile_browser_hwnd", return_value=123),
            patch.object(self.cli, "snapshot_browser_tab_count", return_value=1),
            patch.object(self.cli, "collect_account_profile", side_effect=fake_results) as collect,
            patch.object(self.cli, "_write_profile_batch_state") as save_state,
            patch.object(self.cli, "_print") as print_result,
            patch.object(self.cli.time, "sleep"),
        ):
            exit_code = self.cli.cmd_profile_batch(args)

        payload = print_result.call_args[0][0]
        self.assertEqual(collect.call_count, 3)
        self.assertEqual(save_state.call_count, 3)
        self.assertEqual([item["status"] for item in payload["results"]],
                         ["account_mismatch"] * 3)
        self.assertEqual(payload["stopped_reason"], "")
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["accounts_failed"], 0)
        self.assertEqual(exit_code, 0)


class WeChatAppExWindowLifecycleTests(unittest.TestCase):
    def test_snapshot_and_cleanup_never_touch_initial_or_weixin_windows(self):
        rows = [
            {"hwnd": 100, "process": "WeChatAppEx.exe"},
            {"hwnd": 200, "process": "WeChatAppEx.exe"},
            {"hwnd": 201, "process": "WeChatAppEx.exe"},
            {"hwnd": 300, "process": "Weixin.exe"},
        ]

        with patch("collectfire.uia.enumerate_weixin_windows", return_value=rows):
            snapshot = snapshot_wechatappex_hwnds()

        self.assertEqual(snapshot, {100, 200, 201})

        closed = []

        class WindowPattern:
            def __init__(self, hwnd):
                self.hwnd = hwnd

            def Close(self):
                closed.append(self.hwnd)

        class FakeWindow:
            def __init__(self, hwnd):
                self.hwnd = hwnd

            def GetWindowPattern(self):
                if self.hwnd == 201:
                    raise RuntimeError("WindowPattern unavailable")
                return WindowPattern(self.hwnd)

        class FakeAuto:
            @staticmethod
            def ControlFromHandle(hwnd):
                return FakeWindow(hwnd)

        def verify(hwnd):
            return {"process": "WeChatAppEx.exe" if hwnd in (200, 201) else "Weixin.exe"}

        with (
            patch("collectfire.uia.enumerate_weixin_windows", return_value=rows),
            patch("collectfire.uia.verify_window", side_effect=verify),
            patch("collectfire.wechat_profile._require_uia", return_value=FakeAuto),
            patch("collectfire.wechat_profile._post_message", return_value=True) as post,
        ):
            result = _close_new_wechatappex_windows({100}, keep_hwnd=100)

        self.assertEqual(result["closed_hwnds"], [200, 201])
        self.assertEqual(result["errors"], [])
        self.assertEqual(closed, [200])
        post.assert_called_once_with(201, 0x0010, 0, 0)
        self.assertNotIn(100, result["closed_hwnds"])
        self.assertNotIn(300, result["closed_hwnds"])




class DeepScrollProfileRegressionTests(unittest.TestCase):
    def _collect(self, card_rounds, **kwargs):
        window = _FakeControl(name="browser")
        round_index = {"value": 0}

        def article_cards(_hwnd):
            index = round_index["value"]
            round_index["value"] += 1
            rows = card_rounds[min(index, len(card_rounds) - 1)]
            return [
                (f"{title} 阅读 10", "", "js_article_card")
                for title in rows
            ]

        with (
            patch("collectfire.wechat_profile._article_window", return_value=window),
            patch("collectfire.wechat_profile.snapshot_browser_tab_count", return_value=1),
            patch("collectfire.wechat_profile.snapshot_wechatappex_hwnds", return_value={100}),
            patch("collectfire.wechat_profile.detect_profile_safety_prompt", return_value=""),
            patch("collectfire.wechat_profile.submit_account_search", return_value=True),
            patch("collectfire.wechat_profile.open_account_profile", return_value="opened"),
            patch("collectfire.wechat_profile.open_articles_tab", return_value=True),
            patch("collectfire.wechat_profile.wait_for_cards", return_value=True),
            patch("collectfire.wechat_profile._article_cards", side_effect=article_cards),
            patch(
                "collectfire.wechat_profile._close_new_wechatappex_windows",
                return_value={"closed_hwnds": [], "errors": []},
            ),
            patch(
                "collectfire.wechat_profile._close_extra_browser_tabs",
                return_value={
                    "baseline_tabs": 1, "closed_tabs": 0,
                    "remaining_tabs": 1, "errors": [],
                },
            ),
            patch("collectfire.wechat_profile.scroll_profile") as scroll,
        ):
            result = collect_account_profile(
                100,
                "Example Account",
                db_path=None,
                state_path=None,
                minimize_on_finish=False,
                **kwargs,
            )
        return result, scroll

    def test_foreground_end_clicks_article_content_and_sends_end_key(self):
        card = _FakeControl(
            name="Article A 阅读 10",
            class_name="js_article_card",
            control_type="ButtonControl",
            rect=_FakeRect(100, 220, 800, 360),
        )
        document = _FakeControl(
            class_name="DocumentControl",
            control_type="DocumentControl",
            children=[card],
            rect=_FakeRect(50, 100, 950, 700),
        )
        window = _FakeControl(
            name="browser",
            children=[document],
            rect=_FakeRect(0, 0, 1000, 720),
        )
        events = []

        class FakeAuto:
            def SetCursorPos(self, x, y):
                events.append(("cursor", x, y))

            def Click(self, x, y):
                events.append(("click", x, y))

            def SendKeys(self, keys):
                events.append(("keys", keys))

        auto = FakeAuto()
        window.SetActive = lambda: events.append(("activate",))
        with (
            patch("collectfire.wechat_profile._require_uia", return_value=auto),
            patch("collectfire.wechat_profile.time.sleep") as sleep,
        ):
            self.assertTrue(_scroll_container(
                window,
                background=False,
                times=1,
                scroll_method="end",
                scroll_delay=1.25,
            ))

        clicks = [event for event in events if event[0] == "click"]
        self.assertEqual(len(clicks), 1)
        _, x, y = clicks[0]
        self.assertGreaterEqual(x, 50)
        self.assertGreaterEqual(y, 100)
        self.assertFalse(100 <= x <= 800 and 220 <= y <= 360)
        self.assertIn(("keys", "{End}"), events)
        sleep.assert_called_once_with(1.25)
        self.assertNotIn("cursor", [event[0] for event in events])

    def test_end_without_growth_triggers_one_six_step_wheel_fallback(self):
        result, scroll = self._collect(
            [["Article A"], ["Article A"], ["Article A", "Article B"]],
            max_scrolls=3,
            stable_limit=3,
            scroll_method="end",
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(result.cards), 2)
        self.assertEqual(
            [
                (call.args[1], call.kwargs["scroll_method"])
                for call in scroll.call_args_list
            ],
            [(2, "end"), (6, "wheel"), (2, "end")],
        )
        self.assertEqual(scroll.call_args_list[1].kwargs["scroll_delay"], 1.5)

    def test_stable_limit_controls_early_stop(self):
        result, scroll = self._collect(
            [["Article A"], ["Article A"], ["Article A"]],
            max_scrolls=8,
            stable_limit=1,
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(result.cards), 1)
        self.assertEqual(scroll.call_count, 1)

    def test_target_cards_stops_at_exact_unique_card_limit(self):
        result, scroll = self._collect(
            [["Article A", "Article B", "Article C"]],
            max_scrolls=8,
            target_cards=2,
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(
            [card["title"] for card in result.cards],
            ["Article A", "Article B"],
        )
        scroll.assert_not_called()

    def test_profile_cli_exposes_deep_scroll_and_custom_batch_paths(self):
        cli_path = (
            Path(__file__).resolve().parents[1]
            / ".agents" / "skills" / "collect-fire" / "scripts" / "collectfire_cli.py"
        )
        spec = importlib.util.spec_from_file_location(
            "collectfire_cli_deep_scroll_tests", cli_path
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load CLI module from {cli_path}")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        parser = cli.build_parser()

        single = parser.parse_args([
            "profile-collect", "--hwnd", "123", "--account", "Example Account",
            "--stable-limit", "4", "--target-cards", "100",
            "--scroll-delay", "1.8", "--scroll-method", "wheel",
        ])
        self.assertEqual(single.stable_limit, 4)
        self.assertEqual(single.target_cards, 100)
        self.assertEqual(single.scroll_delay, 1.8)
        self.assertEqual(single.scroll_method, "wheel")

        batch = parser.parse_args([
            "profile-batch", "--accounts", "data/candidates.csv",
            "--state-file", "data/candidate_state.json",
            "--stable-limit", "5", "--target-cards", "80",
            "--scroll-delay", "1.7", "--scroll-method", "end",
        ])
        self.assertEqual(batch.accounts, Path("data/candidates.csv"))
        self.assertEqual(batch.state_file, Path("data/candidate_state.json"))
        self.assertEqual(batch.stable_limit, 5)
        self.assertEqual(batch.target_cards, 80)
        self.assertEqual(batch.scroll_delay, 1.7)
        self.assertEqual(batch.scroll_method, "end")

        with tempfile.TemporaryDirectory() as tmp:
            custom_state = Path(tmp) / "isolated_batch_state.json"
            cli._write_profile_batch_state(
                {"version": 1, "accounts": {"Candidate A": {"status": "completed"}}},
                custom_state,
            )
            loaded = cli._load_profile_batch_state(custom_state)
            self.assertEqual(
                loaded["accounts"]["Candidate A"]["status"],
                "completed",
            )

if __name__ == "__main__":
    unittest.main()

