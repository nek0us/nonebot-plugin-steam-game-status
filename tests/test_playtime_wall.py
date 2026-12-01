import asyncio
import base64
import importlib.machinery
import importlib.util
import io
import json
import sys
import threading
import types
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

from PIL import Image


MODULE_PATH = Path(__file__).resolve().parents[1] / "nonebot_plugin_steam_game_status" / "playtime_wall.py"
SPEC = importlib.util.spec_from_file_location("playtime_wall", MODULE_PATH)
assert SPEC and SPEC.loader
playtime_wall = importlib.util.module_from_spec(SPEC)
with patch.dict(sys.modules, {SPEC.name: playtime_wall}):
    SPEC.loader.exec_module(playtime_wall)


def png_bytes(size=(1, 1), color=(20, 30, 40, 255)):
    image = Image.new("RGBA", size, color)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class TestPlaytimeWall(unittest.IsolatedAsyncioTestCase):
    async def call_with_package_stubs(self, operation, submodules, extra_modules=None):
        package_name = "nonebot_plugin_steam_game_status"
        package = types.ModuleType(package_name)
        package.__path__ = []
        modules = {package_name: package}
        modules.update({f"{package_name}.{name}": module for name, module in submodules.items()})
        modules.update(extra_modules or {})
        with (
            patch.object(playtime_wall, "__package__", package_name),
            patch.object(
                playtime_wall,
                "__spec__",
                importlib.machinery.ModuleSpec(f"{package_name}.playtime_wall", loader=None),
            ),
            patch.dict(sys.modules, modules),
        ):
            return await operation()

    def test_identifier_normalization(self):
        self.assertEqual(playtime_wall.normalize_identifier("76561198000000000"), "76561198000000000")
        self.assertEqual(playtime_wall.normalize_identifier("my vanity"), "my vanity")
        self.assertEqual(
            playtime_wall.normalize_identifier("https://steamcommunity.com/id/my-vanity/"),
            "my-vanity",
        )
        self.assertEqual(
            playtime_wall.normalize_identifier("https://steamcommunity.com/profiles/76561198000000000/"),
            "76561198000000000",
        )
        with self.assertRaises(playtime_wall.SteamPlaytimeUnavailableError):
            playtime_wall.normalize_identifier("https://evil.example/id/name")

    def test_parse_games_validates_deduplicates_and_sorts(self):
        games = playtime_wall.parse_playtime_games({"games": [
            {"appid": 20, "name": "Second", "playtime_forever": 60},
            {"appid": "10", "name": "First", "playtime_forever": "180"},
            {"appid": 20, "name": "Second copy", "playtime_forever": 80},
            {"appid": 30, "name": "Zero", "playtime_forever": 0},
            {"appid": 40, "name": "Infinity", "playtime_forever": float("inf")},
            {"appid": 50, "name": "NaN", "playtime_forever": float("nan")},
            {"appid": -1, "name": "Bad app", "playtime_forever": 50},
            {"appid": 60, "name": "Invalid", "playtime_forever": "many"},
        ]})
        self.assertEqual([(game.appid, game.name, game.minutes) for game in games], [
            (10, "First", 180.0),
            (20, "Second copy", 80.0),
        ])
        with self.assertRaisesRegex(playtime_wall.SteamPlaytimeUnavailableError, "没有可展示"):
            playtime_wall.parse_playtime_games({"games": [{"appid": 10, "playtime_forever": 0}]})
        with self.assertRaises(playtime_wall.SteamPlaytimeUnavailableError):
            playtime_wall.parse_playtime_games({"games": "not-list"})

    def test_http_status_errors_have_specific_messages(self):
        expected = {
            420: "过于频繁",
            429: "过于频繁",
            403: "隐私",
            400: "未找到",
            404: "未找到",
            500: "不可用",
        }
        for status, message in expected.items():
            with self.subTest(status=status), self.assertRaises(playtime_wall.SteamPlaytimeUnavailableError) as ctx:
                playtime_wall._raise_http_status(status)
            self.assertIn(message, str(ctx.exception))

    def test_asset_header_url_requires_explicit_filename_template(self):
        self.assertEqual(
            playtime_wall._asset_header_url({
                "header": "hash/header.jpg",
                "asset_url_format": "steam/apps/123/${FILENAME}?t=2",
            }),
            "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/123/hash/header.jpg?t=2",
        )
        self.assertIsNone(playtime_wall._asset_header_url({"header": "header.jpg"}))

    async def test_playtime_request_uses_fixed_host_and_project_http_client(self):
        recorded = []
        payload = {"game_count": 1, "games": [{"appid": 10, "name": "Game", "playtime_forever": 60}]}

        class Request:
            def __init__(self, method, url, **kwargs):
                recorded.append((method, url, kwargs))

        class SafeResponse:
            def __init__(self, response):
                self.status_code = response.status_code

            def json(self):
                return payload

        class RawResponse:
            status_code = 200

        class Client:
            async def request(self, request):
                return RawResponse()

        @asynccontextmanager
        async def http_client():
            recorded.append("project-http-client")
            yield Client()

        driver = types.ModuleType("nonebot.internal.driver")
        driver.Request = Request
        model = types.ModuleType("nonebot_plugin_steam_game_status.model")
        model.SafeResponse = SafeResponse
        utils = types.ModuleType("nonebot_plugin_steam_game_status.utils")
        utils.http_client = http_client

        async def fetch():
            return await playtime_wall._fetch_playtime_payload("vanity name", timeout_ms=2500)

        result = await self.call_with_package_stubs(
            fetch,
            {"model": model, "utils": utils},
            extra_modules={
                "nonebot": types.ModuleType("nonebot"),
                "nonebot.internal": types.ModuleType("nonebot.internal"),
                "nonebot.internal.driver": driver,
            },
        )
        self.assertEqual(result, payload)
        self.assertEqual(recorded[0], "project-http-client")
        method, url, kwargs = recorded[1]
        self.assertEqual(method, "GET")
        self.assertEqual(urlparse(url).netloc, "playtime-panorama.superserio.us")
        self.assertTrue(url.endswith("/api/playtime/vanity%20name"))
        self.assertEqual(kwargs, {"timeout": 2.5})
        self.assertNotIn("key=", url)

    async def test_download_failure_keeps_local_wall_and_htmlkit_only(self):
        all_games = playtime_wall.parse_playtime_games({"games": [
            {"appid": 42, "name": "<script>alert(1)</script>", "playtime_forever": 180},
            {"appid": 43, "name": "Another game", "playtime_forever": 60},
        ]})
        html_calls = []
        render_module = types.ModuleType("nonebot_plugin_steam_game_status.rendering")

        async def fetch_image_bytes(url):
            return None

        async def html_to_image(html_text, **kwargs):
            html_calls.append((html_text, kwargs))
            return png_bytes()

        render_module.fetch_image_bytes = fetch_image_bytes
        render_module.html_to_image = html_to_image

        async def run():
            with patch.object(playtime_wall, "_fetch_playtime_payload", new=AsyncMock(return_value={"games": [
                {"appid": 42, "name": "<script>alert(1)</script>", "playtime_forever": 180},
                {"appid": 43, "name": "Another game", "playtime_forever": 60},
            ]})), patch.object(
                playtime_wall, "_resolve_cover_urls", new=AsyncMock(return_value={
                    42: "https://example.invalid/42.jpg", 43: "https://example.invalid/43.jpg",
                })
            ):
                return await playtime_wall.build_playtime_wall("76561198998658991", timeout_ms=2000)

        result = await self.call_with_package_stubs(
            run,
            {"rendering": render_module},
            extra_modules={"playwright": None, "playwright.async_api": None},
        )
        with Image.open(io.BytesIO(result)) as image:
            self.assertEqual(image.format, "PNG")
        html_text, options = html_calls[0]
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_text)
        self.assertNotIn("<script>alert(1)</script>", html_text)
        self.assertIn("Steam 游戏时长", html_text)
        self.assertEqual(options["width"], 1200)
        self.assertEqual(options["device_scale_factor"], 1)

    async def test_pillow_cover_canvas_runs_off_owner_loop(self):
        games = playtime_wall.parse_playtime_games({"games": [
            {"appid": 42, "name": "Game", "playtime_forever": 60},
        ]})
        owner_thread = threading.get_ident()
        pillow_threads = []
        original = playtime_wall._image_to_cover_canvas

        def tracked_cover_canvas(*args, **kwargs):
            pillow_threads.append(threading.get_ident())
            return original(*args, **kwargs)

        render_module = types.ModuleType("nonebot_plugin_steam_game_status.rendering")

        async def html_to_image(html_text, **kwargs):
            return b"wall bytes"

        render_module.html_to_image = html_to_image

        async def render():
            with patch.object(playtime_wall, "_image_to_cover_canvas", tracked_cover_canvas):
                return await playtime_wall._render_playtime_wall("7656", games, {}, timeout_ms=1000)

        result = await self.call_with_package_stubs(render, {"rendering": render_module})
        self.assertEqual(result, b"wall bytes")
        self.assertEqual(len(pillow_threads), 1)
        self.assertNotEqual(pillow_threads[0], owner_thread)

    async def test_wall_summary_counts_all_games_and_caps_tiles(self):
        payload = {"games": [
            {"appid": appid, "name": f"Game {appid}", "playtime_forever": appid}
            for appid in range(1, 66)
        ]}
        games = playtime_wall.parse_playtime_games(payload)
        displayed = games[:playtime_wall.MAX_WALL_GAMES]
        canvas = playtime_wall._image_to_cover_canvas(displayed, {})
        wall_html = playtime_wall.build_wall_html("7656", displayed, games, canvas)
        self.assertIn("展示 60 / 有游玩记录 65 款", wall_html)
        self.assertIn("总时长 35.8 小时", wall_html)
        self.assertIn("Game 65", wall_html)
        self.assertNotIn(">Game 1</div>", wall_html)
        self.assertIn("background-image:url(data:image/png;base64,", wall_html)
        self.assertIn("background-size:100% 100%", wall_html)

    def test_balanced_layout_handles_extreme_weights_without_overlap_or_bounds_errors(self):
        games = [
            playtime_wall.PlaytimeGame(appid=index + 1, name=f"Game {index}", minutes=10.0 ** (index * 3))
            for index in range(60)
        ]
        x0, y0, width, height = 7, 11, 1200, 630
        rectangles = playtime_wall.layout_treemap(games, width, height, x=x0, y=y0)
        self.assertEqual(len(rectangles), len(games))
        for x, y, rect_width, rect_height in rectangles:
            self.assertGreater(rect_width, 0)
            self.assertGreater(rect_height, 0)
            self.assertGreaterEqual(x, x0)
            self.assertGreaterEqual(y, y0)
            self.assertLessEqual(x + rect_width, x0 + width)
            self.assertLessEqual(y + rect_height, y0 + height)
        for index, first in enumerate(rectangles):
            x1, y1, w1, h1 = first
            for second in rectangles[index + 1:]:
                x2, y2, w2, h2 = second
                self.assertTrue(x1 + w1 <= x2 or x2 + w2 <= x1 or y1 + h1 <= y2 or y2 + h2 <= y1)

    async def test_total_timeout_is_reported(self):
        async def delayed_payload(identifier, timeout_ms):
            await asyncio.sleep(1)

        with patch.object(playtime_wall, "_fetch_playtime_payload", side_effect=delayed_payload):
            with self.assertRaisesRegex(playtime_wall.SteamPlaytimeUnavailableError, "超时"):
                await playtime_wall.build_playtime_wall("76561198000000000", timeout_ms=5)


if __name__ == "__main__":
    unittest.main()
