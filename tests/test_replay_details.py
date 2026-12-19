import importlib.util
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[1] / "nonebot_plugin_steam_game_status" / "replay.py"
SPEC = importlib.util.spec_from_file_location("replay_details_test_package.replay", MODULE_PATH)
assert SPEC and SPEC.loader
replay = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(replay)

STEAM_ID = "76561197960265746"
AVATAR_HASH = "a" * 40


def query(key, value):
    return {"queryKey": key, "state": {"data": value}}


def replay_page(stats, extra_queries=(), main_fields=None):
    page_data = {
        "eStatus": "page",
        "bShareable": True,
        "strPersonaName": "玩家",
        "pageData": {"steamid": STEAM_ID, "nYear": 2025, "eResult": 1},
    }
    data = {
        "loaderData": [json.dumps(page_data)],
        "renderContext": {
            "queryData": json.dumps({
                "queries": [
                    query(["YIR", "Get", STEAM_ID, 2025], {
                        "privacy_state": 3, "stats": {"playtime_stats": stats}, **(main_fields or {})
                    }),
                    *extra_queries,
                ]
            })
        },
    }
    return f'<script id="valve-ssr-data">{json.dumps(data)}</script>'


class TestReplayDetails(unittest.TestCase):
    def test_device_counts_rank_one_achievement_games_and_previous_summary(self):
        release = lambda year: int(datetime(year, 1, 1, tzinfo=timezone.utc).timestamp())
        games = [
            {"appid": 101, "name": "New Game", "total_playtime_percentagex100": 5852,
             "rtime_release_date": release(2025), "played_controller": True,
             "played_deck": True, "played_windows": True},
            {"appid": 102, "name": "Recent Game", "total_playtime_percentagex100": 3445,
             "rtime_release_date": release(2022), "played_vr": True, "played_mac": True},
            {"appid": 103, "name": "Classic Game", "total_playtime_percentagex100": 697,
             "rtime_release_date": release(2010), "played_linux": True, "played_steam_machine": True},
            {"appid": 104, "name": "Demo", "demo": True, "played_controller": True,
             "played_vr": True, "played_deck": True, "played_windows": True},
            {"appid": 105, "name": "Playtest", "playtest": True, "played_controller": True,
             "played_vr": True, "played_deck": True, "played_windows": True},
        ]
        stats = {
            "game_summary": games,
            "game_rankings": {
                "controller_ranking": {"rankings": [{"appid": 101, "rank": 1}]},
                "deck_ranking": {"rankings": [{"appid": 101, "rank": 1}]},
                "vr_ranking": {"rankings": [{"appid": 102, "rank": 1}]},
                "windows_ranking": {"rankings": [{"appid": 101, "rank": 1}]},
                "mac_ranking": {"rankings": [{"appid": 102, "rank": 1}]},
                "linux_ranking": {"rankings": [{"appid": 103, "rank": 1}]},
                "steam_machine_ranking": {"rankings": [{"appid": 103, "rank": 1}]},
            },
            "total_stats": {
                "controller_sessions": 7, "controller_playtime_percentagex100": 1234,
                "deck_sessions": 2, "deck_playtime_percentagex100": 500,
                "vr_sessions": 3, "vr_playtime_percentagex100": 250,
                "windows_sessions": 10, "windows_playtime_percentagex100": 7000,
                "macos_sessions": 1, "macos_playtime_percentagex100": 100,
                "linux_sessions": 1, "linux_playtime_percentagex100": 200,
                "steam_machine_sessions": 1, "steam_machine_playtime_percentagex100": 300,
            },
            "summary_stats": {"total_games_with_achievements": 2},
        }
        store_queries = [
            query(["StoreItem", f"app_{appid}", "default_info"], {"id": appid, "name": name})
            for appid, name in ((101, "New Game"), (102, "Recent Game"), (103, "Classic Game"))
        ]
        details = replay.parse_replay_page(
            replay_page(stats, store_queries, {"previous_year_summary": {"sessions": 4, "games": 2},
                                               "distribution": {"new_releases": 60,
                                                                "recent_releases": 30,
                                                                "classic_releases": 10}}),
            STEAM_ID, 2025,
        ).details

        self.assertEqual(details.release_shares, [59, 34, 7])
        self.assertEqual(details.achievement_games, 2)
        self.assertEqual(details.previous, {"sessions": 4, "games": 2})
        self.assertEqual(
            [(d.name, d.games, d.sessions, d.share, d.favorite) for d in details.devices],
            [
                ("控制器", 1, 7, 1234, "New Game"),
                ("Steam Deck", 1, 2, 500, "New Game"),
                ("VR", 1, 3, 250, "Recent Game"),
                ("Steam Machine", 1, 1, 300, "Classic Game"),
                ("Windows", 1, 10, 7000, "New Game"),
                ("macOS", 1, 1, 100, "Recent Game"),
                ("Linux", 1, 1, 200, "Classic Game"),
            ],
        )

    def test_radar_uses_server_order_and_preselection_rank_not_tag_weight(self):
        stats = {"tag_stats": {"stats": [
            {"tag_id": i, "tag_weight": 90 - i, "tag_weight_pre_selection": weight}
            for i, weight in enumerate([.02136, .02339, .02259, .02909, .02571, .02428], 1)
        ]}}
        labels = query(["LocalizedTagNames", "schinese"], {str(i): str(i) for i in range(1, 7)})
        result = replay.parse_replay_page(replay_page(stats, [labels]), STEAM_ID, 2025)
        self.assertEqual(result.details.tags, list("123456"))
        self.assertEqual(result.details.tag_weights, [10.5, 32.5, 24.5, 66.5, 58.5, 50.5])

    def test_radar_prefers_unrelated_tags_and_filters_exclusions(self):
        ids = [12095, 1663, 1774, 1, 2, 3, 4, 5]
        stats = {"tag_stats": {"stats": [{"tag_id": i} for i in ids]}}
        labels = query(["LocalizedTagNames", "schinese"], {str(i): str(i) for i in ids})
        result = replay.parse_replay_page(replay_page(stats, [labels]), STEAM_ID, 2025)
        self.assertEqual(result.details.tags, ["1663", "1", "2", "3", "4", "5"])

    def test_extracts_games_months_assets_avatar_tags_achievements_and_community(self):
        stats = {
            "game_summary": [
                {"appid": 12, "total_playtime_percentagex100": 2500, "total_sessions": 3,
                 "total_playtime_seconds": 600, "new_this_year": True},
                {"appid": 34, "total_playtime_percentagex100": 7500, "total_sessions": 5,
                 "total_playtime_seconds": 900, "demo": True},
            ],
            "months": [
                {"rtime_month": int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp()),
                 "stats": {"total_playtime_seconds": 400},
                 "appid": [{"appid": 12, "stats": {"total_playtime_seconds": 300}},
                           {"appid": 34, "stats": {"total_playtime_seconds": 100}}]},
                {"rtime_month": int(datetime(2025, 2, 1, tzinfo=timezone.utc).timestamp()),
                 "stats": {"total_playtime_seconds": 700},
                 "appid": [{"appid": 12, "stats": {"total_playtime_seconds": 250}},
                           {"appid": 34, "stats": {"total_playtime_seconds": 450}}]},
            ],
            "total_stats": {"total_sessions": 8},
            "summary_stats": {"total_achievements": 10, "total_rare_achievements": 2},
            "tag_stats": {"stats": [
                {"tag_id": 2, "tag_weight": 90}, {"tag_id": 1, "tag_weight": 40},
            ]},
            "by_numbers": {"achievements": 10, "hours": 25},
        }
        asset_format_12 = "steam/apps/12/" + "$" + "{FILENAME}?t=123"
        asset_format_34 = "steam/apps/34/" + "$" + "{FILENAME}"
        queries = [
            query(["StoreItem", "app_12", "default_info"], {"id": 12, "name": " Game Twelve "}),
            query(["StoreItem", "app_12", "include_assets_without_overrides"], {
                "asset_url_format": asset_format_12,
                "main_capsule": "hash12/main_capsule.jpg",
                "library_hero": "hash12/library_hero.jpg",
                "library_capsule": "hash12/library_capsule.jpg",
            }),
            query(["StoreItem", "app_34", "default_info"], {"id": 34, "name": "Game Thirty Four"}),
            query(["StoreItem", "app_34", "include_assets_without_overrides"], {
                "asset_url_format": asset_format_34, "main_capsule": "hash34/capsule.jpg",
            }),
            query(["avatarandpersonas", STEAM_ID], {"steamid": STEAM_ID, "avatar_url": AVATAR_HASH}),
            query(["LocalizedTagNames", "schinese"], {"1": "动作", "2": "独立"}),
            query(["YIR", "achievements", "apps", STEAM_ID, 2025, 12], {"achievements": [1, 2, 3]}),
        ]
        details = replay.parse_replay_page(replay_page(stats, queries), STEAM_ID, 2025).details

        self.assertIsInstance(details, replay.ReplayDetails)
        self.assertEqual((details.name, details.year), ("玩家", 2025))
        self.assertEqual((details.sessions, details.achievements, details.rare), (8, 10, 2))
        self.assertEqual(details.months, [400, 700] + [0] * 10)
        self.assertEqual(details.avatar, f"https://avatars.akamai.steamstatic.com/{AVATAR_HASH}_full.jpg")
        self.assertEqual(details.tags, ["独立", "动作"])
        self.assertEqual(details.community, {"achievements": 10, "hours": 25})
        self.assertEqual([game.appid for game in details.games], [34, 12])
        first, second = details.games
        self.assertEqual((first.name, first.share, first.kind), ("Game Thirty Four", 7500, "试用版"))
        self.assertEqual((first.sessions, first.seconds, first.months), (5, 900, [100, 450] + [0] * 10))
        self.assertIsNone(first.achievements)
        self.assertEqual(first.cover, "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/34/hash34/capsule.jpg")
        self.assertEqual(second.name, "Game Twelve")
        self.assertEqual((second.share, second.kind, second.achievements), (2500, "新玩", 3))
        self.assertEqual(second.months, [300, 250] + [0] * 10)
        self.assertEqual(second.hero, "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/12/hash12/library_hero.jpg?t=123")
        self.assertTrue(second.portrait.endswith("/hash12/library_capsule.jpg?t=123"))

    def test_missing_optional_data_defaults_to_zero_and_empty_values(self):
        stats = {
            "game_summary": [{"appid": 99, "total_playtime_percentagex100": 100}],
            "total_stats": {},
            "summary_stats": {},
        }
        details = replay.parse_replay_page(replay_page(stats), STEAM_ID, 2025).details
        self.assertEqual(details.months, [0] * 12)
        self.assertEqual(details.games[0].months, [0] * 12)
        self.assertEqual(details.games[0].kind, "")
        self.assertIsNone(details.games[0].achievements)
        self.assertEqual((details.sessions, details.achievements, details.rare), (0, 0, 0))
        self.assertEqual((details.avatar, details.tags, details.community), ("", [], {}))
        self.assertEqual((details.devices, details.release_shares, details.steam_shares), ([], [], []))
        self.assertEqual((details.achievement_games, details.previous), (None, {}))

    def test_assets_are_limited_to_https_steamstatic_hosts(self):
        stats = {"game_summary": [{"appid": 12, "total_playtime_percentagex100": 1}]}
        query_data = query(["StoreItem", "app_12", "include_assets_without_overrides"], {
            "asset_url_format": "https://evil.example/" + "$" + "{FILENAME}",
            "main_capsule": "hash/capsule.jpg", "library_hero": "hash/hero.jpg",
            "library_capsule": "hash/portrait.jpg",
        })
        details = replay.parse_replay_page(replay_page(stats, [query_data]), STEAM_ID, 2025).details
        self.assertEqual((details.games[0].cover, details.games[0].hero, details.games[0].portrait), ("", "", ""))

    def test_private_details_still_reject_the_replay(self):
        page = replay_page({"game_summary": []})
        outer_json = page.split(">", 1)[1].split("<", 1)[0]
        outer = json.loads(outer_json)
        cache = json.loads(outer["renderContext"]["queryData"])
        cache["queries"][0]["state"]["data"]["privacy_state"] = 2
        outer["renderContext"]["queryData"] = json.dumps(cache)
        private = f'<script id="valve-ssr-data">{json.dumps(outer)}</script>'
        with self.assertRaises(replay.ReplayUnavailable):
            replay.parse_replay_page(private, STEAM_ID, 2025)


if __name__ == "__main__":
    unittest.main()
