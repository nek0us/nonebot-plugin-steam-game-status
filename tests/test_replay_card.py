import base64
import importlib.util
import io
import unittest
from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader
from PIL import Image


PACKAGE = Path(__file__).resolve().parents[1] / "nonebot_plugin_steam_game_status"
SPEC = importlib.util.spec_from_file_location("replay_card", PACKAGE / "replay_card.py")
assert SPEC and SPEC.loader
card = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(card)


def details(count=1):
    games = [
        SimpleNamespace(appid=i+1, name=f"<Test> {i}", share=125, kind="新玩", sessions=3, seconds=7200,
                        months=[7200] + [0] * 11, cover="cover", hero="hero", portrait="", achievements=None)
        for i in range(count)
    ]
    return SimpleNamespace(name="名字", year=2026, games=games, months=[7200 * count] + [0] * 11,
                           sessions=3 * count, achievements=0, rare=0, avatar="", tags=[], tag_weights=[], community={},
                           previous={}, achievement_games=None, release_shares=[], steam_shares=[], devices=[], streak_days=None)


class TestReplayCard(unittest.TestCase):
    def test_summary_year_over_year_demo_filter_and_scaled_community_bars(self):
        player = details(0)
        player.games = [
            SimpleNamespace(kind="新玩"),
            SimpleNamespace(kind=""),
            SimpleNamespace(kind="试用版"),
            SimpleNamespace(kind="游戏测试"),
        ]
        player.achievements = 8
        player.achievement_games = 3
        player.rare = 1
        player.sessions = 6
        player.previous = {"games_played": 1, "unlocked_achievements": 5}
        player.community = {
            "games_played_avg": 4,
            "achievements_avg": 4,
        }

        summary = card._summary(player)

        self.assertEqual(summary["totals"][0], (
            2, "玩过的游戏", "新玩 1 款 · 游玩 6 次 · 试用版 1 款", "比去年多 1 款"
        ))
        self.assertEqual(summary["totals"][1], (
            8, "解锁的成就", "来自 3 款游戏 · 稀有成就 1 项", "比去年多 3 项"
        ))
        self.assertEqual(summary["comparisons"], [
            ("玩过的游戏", "2 款", "4 款", 238, 476),
            ("解锁的成就", "8 项", "4 项", 476, 238),
        ])

    def test_summary_omits_comparisons_when_community_and_previous_data_missing(self):
        player = details(2)

        summary = card._summary(player)

        self.assertEqual(summary["comparisons"], [])
        self.assertEqual(summary["totals"][0][3], "")
        self.assertEqual(summary["totals"][1][3], "")

    def test_limit_missing_art_and_escaped_titles(self):
        player = details(30)
        context = card._poster_context(player, {"hero": b"not an image"})
        self.assertEqual(len(context["rows"]), card.MAX_GAMES)
        self.assertEqual(context["total_time"], "60.0 小时")
        self.assertEqual(context["peak_month"], 1)
        template = Environment(loader=FileSystemLoader(PACKAGE / "templates"), autoescape=True)
        html = template.get_template("steam_replay.html").render(**context)
        self.assertIn("&lt;Test&gt; 19", html)
        self.assertNotIn("&lt;Test&gt; 20", html)
        self.assertNotIn("<Test>", html)
        self.assertIn("1.25%", html)
        self.assertEqual(html.count('class="game feature"'), 10)
        self.assertEqual(html.count('class="game compact"'), 10)

    def test_featured_notes_prefer_official_and_keep_personal_fallback(self):
        rows = card._poster_context(details(2), {}, {2: "分秒必争。"})["rows"]
        self.assertFalse(rows[0]["official"])
        self.assertIn("1 月", rows[0]["note"])
        self.assertTrue(rows[1]["official"])
        self.assertEqual(rows[1]["note"], "分秒必争。")
        self.assertEqual(rows[1]["trend"], [48] + [0] * 11)

    def test_chart_stacks_games_and_other_in_order(self):
        player = details(4)
        chart = card._chart(player)
        with Image.open(io.BytesIO(base64.b64decode(chart.split(",")[1]))) as image:
            for i, color in enumerate(card.COLORS):
                self.assertEqual(image.getpixel((30, 175 - i * 50)), tuple(bytes.fromhex(color[1:])))
        player.months = [0] * 12
        self.assertEqual(card._chart(player), "")

    def test_banner_is_darker_on_the_text_side(self):
        raw = io.BytesIO()
        Image.new("RGB", (80, 30), "white").save(raw, format="PNG")
        url = card._photo(raw.getvalue(), (120, 40), shade=True)
        with Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))) as image:
            self.assertEqual(image.size, (120, 40))
            self.assertLess(image.getpixel((0, 20))[0], image.getpixel((119, 20))[0])

    def test_radar_requires_six_weights_and_handles_empty_profiles(self):
        self.assertFalse(card._radar([]))
        self.assertFalse(card._radar([0] * 6))
        self.assertFalse(card._radar([12.2, 3.4]))
        radar = card._radar([12.2, 10.5, 8.8, 8.5, 6.2, 3.4])
        with Image.open(io.BytesIO(base64.b64decode(radar.split(",")[1]))) as image:
            self.assertEqual(image.size, (300, 300))
