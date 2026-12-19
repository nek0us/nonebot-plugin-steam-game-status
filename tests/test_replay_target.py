import re
import importlib.util
import unittest
from datetime import date
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "nonebot_plugin_steam_game_status" / "replay_target.py"
SPEC = importlib.util.spec_from_file_location("replay_target", MODULE_PATH)
assert SPEC and SPEC.loader
replay_target = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(replay_target)
REPLAY_LINK_PATTERN = replay_target.REPLAY_LINK_PATTERN
parse_replay_target = replay_target.parse_replay_target


STEAM_ID = "76561197960265746"  # 76561197960265728 + int("012", 16)
GROUP = {
    "user_list": [STEAM_ID],
    "steam_bind_initiators": {STEAM_ID: "sender"},
}


class TestReplayTarget(unittest.TestCase):
    def test_empty_and_year_only_use_senders_unique_existing_binding(self):
        self.assertEqual(
            parse_replay_target("", GROUP, "sender", today=date(2026, 12, 1)),
            (STEAM_ID, 2026),
        )
        self.assertEqual(
            parse_replay_target("2024", GROUP, "sender", today=date(2026, 5, 1)),
            (STEAM_ID, 2024),
        )

    def test_default_year_is_current_year_in_december_otherwise_previous_year(self):
        self.assertEqual(parse_replay_target(STEAM_ID, {}, "sender", today=date(2026, 12, 1)), (STEAM_ID, 2026))
        self.assertEqual(parse_replay_target(STEAM_ID, {}, "sender", today=date(2026, 11, 30)), (STEAM_ID, 2025))

    def test_missing_or_ambiguous_sender_binding_requires_explicit_id(self):
        with self.assertRaisesRegex(ValueError, "未找到"):
            parse_replay_target("", {}, "sender", today=date(2026, 12, 1))
        multiple = {
            "user_list": [STEAM_ID, "76561197960265747"],
            "steam_bind_initiators": {STEAM_ID: "sender", "76561197960265747": "sender"},
        }
        with self.assertRaisesRegex(ValueError, "多个"):
            parse_replay_target("2025", multiple, "sender", today=date(2026, 12, 1))

    def test_binding_initiated_by_another_user_is_not_implicit_target(self):
        group = {
            "user_list": [STEAM_ID],
            "steam_bind_initiators": {STEAM_ID: "someone-else"},
        }
        with self.assertRaisesRegex(ValueError, "未找到"):
            parse_replay_target("", group, "sender", today=date(2026, 12, 1))

    def test_explicit_id_with_or_without_year(self):
        self.assertEqual(
            parse_replay_target(f"{STEAM_ID} 2023", {}, "sender", today=date(2026, 8, 1)),
            (STEAM_ID, 2023),
        )
        self.assertEqual(
            parse_replay_target(STEAM_ID, {}, "sender", today=date(2026, 2, 1)),
            (STEAM_ID, 2025),
        )

    def test_numeric_friend_codes_with_year_ambiguity_and_uint32_bounds(self):
        base = 76561197960265728
        today = date(2026, 12, 1)
        self.assertEqual(parse_replay_target("12345", {}, "sender", today=today), (str(base + 12345), 2026))
        self.assertEqual(parse_replay_target("1234 2025", {}, "sender", today=today), (str(base + 1234), 2025))
        self.assertEqual(
            parse_replay_target(str(2**32 - 1) + " 2025", {}, "sender", today=today),
            (str(base + 2**32 - 1), 2025),
        )
        # A lone four-digit number is always interpreted as a year first.
        self.assertEqual(parse_replay_target("2024", GROUP, "sender", today=today), (STEAM_ID, 2024))
        with self.assertRaisesRegex(ValueError, "年份"):
            parse_replay_target("1234", GROUP, "sender", today=today)
        for value in ("0", "4294967296", "12345678901", "１２３４５"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_replay_target(value, {}, "sender", today=today)
        with self.assertRaises(ValueError):
            parse_replay_target("4294967296 2025", {}, "sender", today=today)

    def test_full_official_replay_url_and_query(self):
        url = f"https://store.steampowered.com/replay/{STEAM_ID}/2026/?l=schinese"
        self.assertEqual(parse_replay_target(url, {}, "sender", today=date(2026, 12, 1)), (STEAM_ID, 2026))

    def test_short_link_decodes_to_example_steam_id(self):
        url = "https://s.team/y26/bcd?l=schinese"
        self.assertEqual(parse_replay_target(url, {}, "sender", today=date(2026, 12, 1)), (STEAM_ID, 2026))

    def test_links_ignore_query_but_reject_other_hosts_paths_and_schemes(self):
        bad_urls = [
            "http://store.steampowered.com/replay/76561197960265746/2026/",
            "https://store.steampowered.com.evil.example/replay/76561197960265746/2026/",
            "https://evil.example/replay/76561197960265746/2026/",
            "https://s.team.evil.example/y26/bcd",
            "https://s.team/y26/bcd/extra",
            "https://s.team/y26/abcdefgh",
            "https://s.team/y26/bcd#fragment",
            "https://store.steampowered.com/replay/７６５６１１９７９６０２６５７４６/2026/",
            "https://store.steampowered.com/replay/76561197960265746/2026/ extra",
        ]
        for value in bad_urls:
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_replay_target(value, {}, "sender", today=date(2026, 12, 1))

    def test_argument_count_and_year_range(self):
        for value in ("76561197960265746 2024 extra",):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_replay_target(value, {}, "sender", today=date(2026, 12, 1))
        for value in ("2021", "2027"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_replay_target(f"{STEAM_ID} {value}", {}, "sender", today=date(2026, 12, 1))

    def test_matcher_search_accepts_only_full_supported_links_with_optional_query(self):
        matcher = re.compile(REPLAY_LINK_PATTERN)
        self.assertIsNotNone(matcher.search(f"  https://store.steampowered.com/replay/{STEAM_ID}/2026/?l=schinese  "))
        self.assertIsNotNone(matcher.search("https://s.team/y26/bcd?l=schinese"))
        self.assertIsNotNone(matcher.search("https://s.team/y26/BCD"))
        self.assertIsNone(matcher.search(f"before https://s.team/y26/bcd {STEAM_ID}"))
        self.assertIsNone(matcher.search("https://evil.example/replay/76561197960265746/2026/"))


if __name__ == "__main__":
    unittest.main()
