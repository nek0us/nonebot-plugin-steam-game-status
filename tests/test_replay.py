import asyncio
import importlib.util
import json
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


PATH = Path(__file__).resolve().parents[1] / "nonebot_plugin_steam_game_status" / "replay.py"
SPEC = importlib.util.spec_from_file_location("replay_test_package.replay", PATH)
assert SPEC and SPEC.loader
replay = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(replay)

ID = "76561198000000000"
URL = f"https://store.steampowered.com/replay/{ID}/2025?l=schinese"
IMAGE = "https://shared.akamai.steamstatic.com/social_sharing/replay2025/abc123.png"


def page(queries=(), **overrides):
    item = {
        "eStatus": "page", "bShareable": True, "strPersonaName": "玩家",
        "pageData": {"steamid": ID, "nYear": 2025, "eResult": 1},
        "strShareImageURL": IMAGE, **overrides,
    }
    data = {
        "loaderData": ["{}", json.dumps(item)],
        "renderContext": {"queryData": json.dumps({"queries": queries})},
    }
    return f'<script id="valve-ssr-data" type="application/json">{json.dumps(data)}</script>'


class TestReplay(unittest.IsolatedAsyncioTestCase):
    def test_localized_top_three_and_demo_counts(self):
        stats = {
            "total_stats": {"total_sessions": 100},
            "summary_stats": {"total_achievements": 0},
            "game_summary": [
                {"appid": 100 + i, "total_playtime_percentagex100": share, "demo": i == 0}
                for i, share in enumerate([100, 2542, 5000, 2358])
            ],
            "demos_played": 1,
        }
        queries = [{
            "queryKey": ["YIR", "Get", ID, 2025],
            "state": {"data": {"privacy_state": 3, "stats": {"playtime_stats": stats}}},
        }]
        for i in range(4):
            queries.append({
                "queryKey": ["StoreItem", f"app_{100 + i}", "default_info"],
                "state": {"data": {"id": 100 + i, "name": f"游戏{i}"}},
            })
        result = replay.parse_replay_page(page(queries), ID, 2025)
        self.assertEqual(result.image_url, IMAGE)
        self.assertIn("玩过 3 款游戏 · 1 款试用版 · 游玩 100 次 · 解锁 0 项成就", result.text)
        self.assertIn("游戏2 50%\n游戏1 25.42%\n游戏3 23.58%", result.text)
        self.assertNotIn("游戏0", result.text)
        self.assertTrue(result.text.endswith(URL))

    def test_unavailable_login_mismatch_or_private(self):
        for content in [
            "<title>Sign In</title>", page(bShareable=False), page(eStatus="error"),
            page([{"queryKey": ["YIR", "Get", ID, 2025], "state": {"data": {"privacy_state": 2}}}]),
            page(pageData={"steamid": ID, "nYear": 2025, "eResult": 1, "bPreviewNotPermitted": True}),
            page(pageData={"steamid": ID, "nYear": 2024, "eResult": 1}),
            page(pageData={"steamid": "76561198000000001", "nYear": 2025, "eResult": 1}),
            '<script id="valve-ssr-data">{</script>',
        ]:
            with self.assertRaises(replay.ReplayUnavailable):
                replay.parse_replay_page(content, ID, 2025)

    def test_optional_stats_and_untrusted_image(self):
        for image in [IMAGE.replace(".com/", ".com.example.org/"), IMAGE.replace("2025", "2024"), None]:
            result = replay.parse_replay_page(page([None], strShareImageURL=image), ID, 2025)
            self.assertEqual(result.image_url, "")
            self.assertEqual(result.text, f"玩家 的 2025 年 Steam 回顾\n{URL}")

    async def fetch(self, *responses):
        self.request = AsyncMock(side_effect=responses)

        @asynccontextmanager
        async def client():
            yield SimpleNamespace(request=self.request)

        modules = {
            "replay_test_package.config": SimpleNamespace(
                config_steam=SimpleNamespace(steam_link_timeout_seconds=15),
                get_steam_store_domain=lambda: "store.steampowered.com",
            ),
            "replay_test_package.utils": SimpleNamespace(http_client=client),
            "replay_test_package.model": SimpleNamespace(SafeResponse=lambda r: r),
        }
        with patch.dict(sys.modules, modules):
            return await replay.fetch_replay(ID, 2025)

    async def test_share_image_and_link(self):
        png = b"\x89PNG\r\n\x1a\n..."
        text, image = await self.fetch(
            SimpleNamespace(status_code=200, text=page()), SimpleNamespace(status_code=200, content=png)
        )
        self.assertEqual([str(call.args[0].url) for call in self.request.await_args_list], [URL, IMAGE])
        self.assertEqual(image, png)
        self.assertIn(URL, text)

    async def test_prefer_poster_and_fall_back_to_official_picture(self):
        response = SimpleNamespace(status_code=200, text=page())
        details = SimpleNamespace(games=[object()])
        parsed = replay.Replay(f"摘要\n{URL}", IMAGE, details)
        render = AsyncMock(return_value=b"poster")
        module = SimpleNamespace(render_replay_card=render)
        with (
            patch.object(replay, "parse_replay_page", return_value=parsed),
            patch.dict(sys.modules, {"replay_test_package.replay_card": module}),
        ):
            self.assertEqual(await self.fetch(response), (URL, b"poster"))
            self.request.assert_awaited_once()
            render.assert_awaited_once_with(details, 15)
            render.side_effect = RuntimeError("unavailable")
            png = b"\x89PNG\r\n\x1a\n..."
            fallback = await self.fetch(response, SimpleNamespace(status_code=200, content=png))
            self.assertEqual(fallback, (parsed.text, png))

    async def test_image_failure_still_shares_text(self):
        for failure in (asyncio.TimeoutError(), SimpleNamespace(status_code=200, content=b"login")):
            text, image = await self.fetch(SimpleNamespace(status_code=200, text=page()), failure)
            self.assertIn(URL, text)
            self.assertIsNone(image)

    async def test_failure_never_fetches_image(self):
        for failure in (
            asyncio.TimeoutError(), SimpleNamespace(status_code=429),
            SimpleNamespace(status_code=200, text=page(bShareable=False)),
        ):
            with self.assertRaises(replay.ReplayUnavailable):
                await self.fetch(failure)
            self.request.assert_awaited_once()
