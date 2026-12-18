import importlib.util
import importlib.machinery
import asyncio
import json
from pathlib import Path
import sys
import types
from urllib.parse import parse_qs, urlparse
from unittest.mock import AsyncMock, patch
import unittest


card_module_path = Path(__file__).resolve().parents[1] / "nonebot_plugin_steam_game_status" / "card.py"
card_spec = importlib.util.spec_from_file_location("card", card_module_path)
assert card_spec and card_spec.loader
card = importlib.util.module_from_spec(card_spec)
card_spec.loader.exec_module(card)


class TestSteamCardCache(unittest.TestCase):
    def test_cache_key_includes_player_name(self):
        base = {
            "avatar_url": "https://example.com/avatar.gif",
            "action_text": "开始玩",
            "game_name": "Game",
            "template_digest": "template",
        }

        key_a = card.build_steam_card_cache_key(player_name="Alice", **base)
        key_b = card.build_steam_card_cache_key(player_name="Bob", **base)

        self.assertNotEqual(key_a, key_b)

    def test_cache_key_includes_action_text(self):
        base = {
            "avatar_url": "https://example.com/avatar.gif",
            "player_name": "Alice",
            "game_name": "Game",
            "template_digest": "template",
        }

        start_key = card.build_steam_card_cache_key(action_text="开始玩", **base)
        stop_key = card.build_steam_card_cache_key(action_text="停止", **base)

        self.assertNotEqual(start_key, stop_key)

    def test_cache_key_includes_frame_duration(self):
        base = {
            "avatar_url": "https://example.com/avatar.gif",
            "player_name": "Alice",
            "action_text": "开始玩",
            "game_name": "Game",
            "template_digest": "template",
        }

        fast_key = card.build_steam_card_cache_key(frame_duration_ms=80, **base)
        slow_key = card.build_steam_card_cache_key(frame_duration_ms=120, **base)

        self.assertNotEqual(fast_key, slow_key)

    def test_cache_key_includes_capture_interval(self):
        base = {
            "avatar_url": "https://example.com/avatar.gif",
            "player_name": "Alice",
            "action_text": "开始玩",
            "game_name": "Game",
            "template_digest": "template",
        }

        dense_key = card.build_steam_card_cache_key(capture_interval_ms=80, **base)
        sparse_key = card.build_steam_card_cache_key(capture_interval_ms=150, **base)

        self.assertNotEqual(dense_key, sparse_key)

    def test_cache_key_includes_capture_duration(self):
        base = {
            "avatar_url": "https://example.com/avatar.gif",
            "player_name": "Alice",
            "action_text": "开始玩",
            "game_name": "Game",
            "template_digest": "template",
        }

        short_key = card.build_steam_card_cache_key(capture_duration_ms=1800, **base)
        full_key = card.build_steam_card_cache_key(capture_duration_ms=4000, **base)

        self.assertNotEqual(short_key, full_key)

    def test_cache_key_includes_card_class(self):
        base = {
            "avatar_url": "https://example.com/avatar.gif",
            "player_name": "Alice",
            "action_text": "开始玩",
            "game_name": "Game",
            "template_digest": "template",
        }

        normal_key = card.build_steam_card_cache_key(card_class="", **base)
        compact_key = card.build_steam_card_cache_key(card_class="compact", **base)

        self.assertNotEqual(normal_key, compact_key)

    def test_cache_key_includes_preserve_avatar_timing(self):
        base = {
            "avatar_url": "https://example.com/avatar.gif",
            "player_name": "Alice",
            "action_text": "开始玩",
            "game_name": "Game",
            "template_digest": "template",
        }

        sampled_key = card.build_steam_card_cache_key(preserve_avatar_timing=False, **base)
        preserved_key = card.build_steam_card_cache_key(preserve_avatar_timing=True, **base)

        self.assertNotEqual(sampled_key, preserved_key)

    def test_cache_key_includes_max_avatar_frames(self):
        base = {
            "avatar_url": "https://example.com/avatar.gif",
            "player_name": "Alice",
            "action_text": "开始玩",
            "game_name": "Game",
            "template_digest": "template",
            "preserve_avatar_timing": True,
        }

        small_key = card.build_steam_card_cache_key(max_avatar_frames=60, **base)
        large_key = card.build_steam_card_cache_key(max_avatar_frames=120, **base)

        self.assertNotEqual(small_key, large_key)

    def test_cache_key_includes_background_url(self):
        base = {
            "avatar_url": "https://example.com/avatar.gif",
            "player_name": "Alice",
            "action_text": "start",
            "game_name": "Game",
            "template_digest": "template",
        }

        plain_key = card.build_steam_card_cache_key(background_url="", **base)
        background_key = card.build_steam_card_cache_key(background_url="https://example.com/bg.jpg", **base)

        self.assertNotEqual(plain_key, background_key)

    def test_detects_gif_avatar_url(self):
        self.assertTrue(card.is_animated_image_url("https://example.com/avatar.GIF?size=small"))
        self.assertFalse(card.is_animated_image_url("https://example.com/avatar.jpg"))

    def test_builds_game_background_url(self):
        self.assertIn("/123/library_hero.jpg", card.build_steam_game_background_url("123"))
        self.assertEqual(card.build_steam_game_background_url(""), "")

    def test_dynamic_card_uses_compact_layout(self):
        card_class, width, height = card.get_steam_card_layout("Game", dynamic=True)

        self.assertEqual(card_class, "compact")
        self.assertEqual(width, card.STEAM_CARD_COMPACT_VIEWPORT_WIDTH)
        self.assertEqual(height, card.STEAM_CARD_COMPACT_VIEWPORT_HEIGHT)

    def test_long_static_game_uses_wide_layout(self):
        card_class, width, height = card.get_steam_card_layout("Very Very Long Game Name")

        self.assertEqual(card_class, "wide")
        self.assertEqual(width, card.STEAM_CARD_WIDE_VIEWPORT_WIDTH)
        self.assertEqual(height, card.STEAM_CARD_WIDE_VIEWPORT_HEIGHT)


class TestSteamBackgroundResolution(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        card._BACKGROUND_CACHE.clear()
        card._BACKGROUND_LAST_VALID.clear()
        card._BACKGROUND_LOCKS.clear()

    def test_parses_hashed_and_legacy_asset_formats(self):
        hero = "bd7b837949f6eac2f8c8f6825047563fe706fdc4/library_hero.jpg"
        hashed = {
            "response": {"store_items": [{"appid": 4731980, "success": 1, "assets": {
                "library_hero": hero,
                "asset_url_format": "steam/apps/4731980/${FILENAME}?t=1789492417",
            }}]}
        }
        self.assertEqual(
            card._parse_store_item_background(hashed, "4731980"),
            "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/4731980/"
            + hero + "?t=1789492417",
        )
        legacy = {"response": {"store_items": [{"appid": 123, "success": 1, "assets": {
            "library_hero_2x": "library_hero_2x.jpg",
            "asset_url_format": "steam/apps/123/${FILENAME}",
        }}]}}
        self.assertEqual(
            card._parse_store_item_background(legacy, "123"),
            "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/123/library_hero_2x.jpg",
        )

    def test_rejects_other_app_and_missing_fields(self):
        other_app = {"response": {"store_items": [{"appid": 456, "success": 1, "assets": {
            "library_hero": "hero.jpg", "asset_url_format": "${FILENAME}",
        }}]}}
        missing = {"response": {"store_items": [{"appid": 123, "success": 1, "assets": {
            "library_hero": "hero.jpg",
        }}]}}
        no_placeholder = {"response": {"store_items": [{"appid": 123, "success": 1, "assets": {
            "library_hero": "hero.jpg", "asset_url_format": "steam/apps/123/",
        }}]}}
        self.assertEqual(card._parse_store_item_background(other_app, "123"), "")
        self.assertEqual(card._parse_store_item_background(missing, "123"), "")
        self.assertEqual(card._parse_store_item_background(no_placeholder, "123"), "")
        self.assertEqual(card._parse_store_item_background([], "123"), "")
        self.assertEqual(card._parse_store_item_background({"response": []}, "123"), "")

    async def _run_fetch_with_response(self, status, content):
        request_calls = []

        class FakeRequest:
            def __init__(self, method, url, **kwargs):
                request_calls.append((method, url, kwargs))

        class FakeSafeResponse:
            def __init__(self, response):
                self.status_code = response.status_code
                self.content = response.content

        class FakeClient:
            async def request(self, request):
                return types.SimpleNamespace(status_code=status, content=content)

        class FakeClientContext:
            async def __aenter__(self):
                return FakeClient()

            async def __aexit__(self, *args):
                return None

        fake_package = types.ModuleType("nonebot_plugin_steam_game_status")
        fake_package.__path__ = []
        fake_nonebot = types.ModuleType("nonebot")
        fake_nonebot_internal = types.ModuleType("nonebot.internal")
        fake_driver = types.ModuleType("nonebot.internal.driver")
        fake_driver.Request = FakeRequest
        config = types.ModuleType("nonebot_plugin_steam_game_status.config")
        config.get_steam_api_domain = lambda: "api.example.test"
        model = types.ModuleType("nonebot_plugin_steam_game_status.model")
        model.SafeResponse = FakeSafeResponse
        utils = types.ModuleType("nonebot_plugin_steam_game_status.utils")
        utils.http_client = FakeClientContext
        modules = {
            "nonebot": fake_nonebot,
            "nonebot.internal": fake_nonebot_internal,
            "nonebot.internal.driver": fake_driver,
            "nonebot_plugin_steam_game_status": fake_package,
            "nonebot_plugin_steam_game_status.config": config,
            "nonebot_plugin_steam_game_status.model": model,
            "nonebot_plugin_steam_game_status.utils": utils,
        }
        with (
            patch.object(card, "__package__", "nonebot_plugin_steam_game_status"),
            patch.object(
                card,
                "__spec__",
                importlib.machinery.ModuleSpec("nonebot_plugin_steam_game_status.card", loader=None),
            ),
            patch.dict(sys.modules, modules),
        ):
                result = await card._fetch_steam_game_background_url("123")
        return result, request_calls

    async def test_fetch_accepts_json_string_and_bytes_and_builds_request(self):
        payload = {"response": {"store_items": [{"appid": 123, "success": 1, "assets": {
            "library_hero": "hash/library_hero.jpg", "asset_url_format": "steam/apps/123/${FILENAME}?t=1",
        }}]}}
        expected = "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/123/hash/library_hero.jpg?t=1"
        for content in (json.dumps(payload), json.dumps(payload).encode()):
            result, calls = await self._run_fetch_with_response(200, content)
            self.assertEqual(result, expected)
            self.assertEqual(calls[0][0], "GET")
            self.assertEqual(calls[0][2], {"timeout": 5})
            parsed_url = urlparse(calls[0][1])
            self.assertEqual(parsed_url.netloc, "api.example.test")
            request_data = json.loads(parse_qs(parsed_url.query)["input_json"][0])
            self.assertEqual(request_data["ids"], [{"appid": 123}])
            self.assertEqual(request_data["context"], {"language": "english", "country_code": "US"})
            self.assertEqual(request_data["data_request"], {"include_assets": True})

    async def test_fetch_handles_http_error_and_invalid_json(self):
        for status, content in ((503, b"{}"), (200, b"not json")):
            result, _ = await self._run_fetch_with_response(status, content)
            self.assertEqual(result, "")

    async def test_invalid_appid_does_not_fetch(self):
        with patch.object(card, "_fetch_steam_game_background_url", new_callable=AsyncMock) as fetch:
            self.assertEqual(await card.resolve_steam_game_background_url("0"), "")
            self.assertEqual(await card.resolve_steam_game_background_url("abc"), "")
            fetch.assert_not_awaited()

    async def test_appid_is_normalized_before_lookup_and_cache(self):
        resolved = "https://example.com/hero.jpg"
        with patch.object(card, "_fetch_steam_game_background_url", new_callable=AsyncMock, return_value=resolved) as fetch:
            self.assertEqual(await card.resolve_steam_game_background_url(123), resolved)
            self.assertEqual(await card.resolve_steam_game_background_url("00123"), resolved)
            fetch.assert_awaited_once_with("123")
        self.assertIn("123", card._BACKGROUND_CACHE)
        self.assertNotIn("00123", card._BACKGROUND_CACHE)

    async def test_fallback_on_missing_and_http_exception(self):
        with patch.object(card, "_fetch_steam_game_background_url", new_callable=AsyncMock, return_value=""):
            self.assertEqual(
                await card.resolve_steam_game_background_url("123"),
                card.build_steam_game_background_url("123"),
            )
        card._BACKGROUND_CACHE.clear()
        with patch.object(card, "_fetch_steam_game_background_url", new_callable=AsyncMock, side_effect=OSError("offline")):
            self.assertEqual(
                await card.resolve_steam_game_background_url("123"),
                card.build_steam_game_background_url("123"),
            )

    async def test_success_cache_and_expiry_retry(self):
        fake_time = [100.0]
        url = "https://example.com/hash/library_hero.jpg"
        with patch.object(card.time, "monotonic", side_effect=lambda: fake_time[0]), patch.object(
            card, "_fetch_steam_game_background_url", new_callable=AsyncMock, return_value=url
        ) as fetch:
            self.assertEqual(await card.resolve_steam_game_background_url("123"), url)
            self.assertEqual(await card.resolve_steam_game_background_url("123"), url)
            fetch.assert_awaited_once()
            fake_time[0] += card._BACKGROUND_SUCCESS_TTL + 1
            self.assertEqual(await card.resolve_steam_game_background_url("123"), url)
            self.assertEqual(fetch.await_count, 2)

    async def test_failure_cache_and_retry_after_expiry(self):
        fake_time = [100.0]
        with patch.object(card.time, "monotonic", side_effect=lambda: fake_time[0]), patch.object(
            card, "_fetch_steam_game_background_url", new_callable=AsyncMock, return_value=""
        ) as fetch:
            await card.resolve_steam_game_background_url("123")
            await card.resolve_steam_game_background_url("123")
            fetch.assert_awaited_once()
            fake_time[0] += card._BACKGROUND_FAILURE_TTL + 1
            await card.resolve_steam_game_background_url("123")
            self.assertEqual(fetch.await_count, 2)

    async def test_concurrent_requests_are_deduplicated(self):
        url = "https://example.com/hero.jpg"

        async def delayed_fetch(appid):
            await asyncio.sleep(0.01)
            return url

        with patch.object(card, "_fetch_steam_game_background_url", new_callable=AsyncMock, side_effect=delayed_fetch) as fetch:
            results = await asyncio.gather(*(card.resolve_steam_game_background_url("123") for _ in range(8)))
        self.assertEqual(results, [url] * 8)
        fetch.assert_awaited_once()

    async def test_refresh_failure_keeps_previous_valid_url(self):
        fake_time = [100.0]
        url = "https://example.com/hash/library_hero.jpg"
        with patch.object(card.time, "monotonic", side_effect=lambda: fake_time[0]), patch.object(
            card, "_fetch_steam_game_background_url", new_callable=AsyncMock, side_effect=[url, OSError("offline")]
        ) as fetch:
            self.assertEqual(await card.resolve_steam_game_background_url("123"), url)
            fake_time[0] += card._BACKGROUND_SUCCESS_TTL + 1
            self.assertEqual(await card.resolve_steam_game_background_url("123"), url)
            self.assertEqual(await card.resolve_steam_game_background_url("123"), url)
            self.assertEqual(fetch.await_count, 2)


class TestCardWatermark(unittest.IsolatedAsyncioTestCase):
    def test_avatar_templates_declare_intrinsic_dimensions(self):
        template_dir = Path(card.__file__).parent / "templates"
        status = (template_dir / "steam_card.html").read_text("utf8")
        binding = (template_dir / "steam_bind_card.html").read_text("utf8")
        self.assertRegex(status, r'class="avatar"\s+width="64"\s+height="64"')
        self.assertRegex(binding, r'class="avatar"\s+width="120"\s+height="120"')

    async def _run_with_stubs(self, modules, operation):
        package = types.ModuleType("nonebot_plugin_steam_game_status")
        package.__path__ = []
        modules["nonebot_plugin_steam_game_status"] = package
        with (
            patch.object(card, "__package__", "nonebot_plugin_steam_game_status"),
            patch.object(
                card,
                "__spec__",
                importlib.machinery.ModuleSpec("nonebot_plugin_steam_game_status.card", loader=None),
            ),
            patch.dict(sys.modules, modules),
        ):
            return await operation()

    @staticmethod
    def _logger_module():
        logger = types.SimpleNamespace(
            warning=lambda *args, **kwargs: None,
            debug=lambda *args, **kwargs: None,
            error=lambda *args, **kwargs: None,
        )
        module = types.ModuleType("nonebot.log")
        module.logger = logger
        return module

    async def test_static_renderer_toggles_watermark_class(self):
        captured_classes = []
        config = types.ModuleType("nonebot_plugin_steam_game_status.config")
        config.config_steam = types.SimpleNamespace(steam_card_watermark=False)

        cache = types.ModuleType("nonebot_plugin_steam_game_status.cache")

        async def get_cached_image_url(url, **kwargs):
            return url

        cache.get_cached_image_url = get_cached_image_url
        rendering = types.ModuleType("nonebot_plugin_steam_game_status.rendering")

        async def template_to_image(**kwargs):
            captured_classes.append(kwargs["templates"]["card_class"])
            return b"png"

        async def fetch_image_bytes(url):
            return None

        rendering.template_to_image = template_to_image
        rendering.fetch_image_bytes = fetch_image_bytes
        modules = {
            "nonebot": types.ModuleType("nonebot"),
            "nonebot.log": self._logger_module(),
            "nonebot_plugin_steam_game_status.rendering": rendering,
            "nonebot_plugin_steam_game_status.config": config,
            "nonebot_plugin_steam_game_status.cache": cache,
        }

        async def render_both():
            await card.render_steam_card("avatar", "player", "game", "playing", "background")
            config.config_steam.steam_card_watermark = True
            await card.render_steam_card("avatar", "player", "game", "playing", "background")

        with patch.object(card, "_prepare_background_style", new=AsyncMock(return_value="")) as prepare_background:
            await self._run_with_stubs(modules, render_both)
        self.assertEqual(
            [call.args[1:3] for call in prepare_background.await_args_list],
            [(card.STEAM_CARD_VIEWPORT_WIDTH * card.STEAM_CARD_OUTPUT_SCALE,
              card.STEAM_CARD_VIEWPORT_HEIGHT * card.STEAM_CARD_OUTPUT_SCALE)] * 2,
        )
        self.assertNotIn("show-watermark", captured_classes[0].split())
        self.assertIn("show-watermark", captured_classes[1].split())
        template = (Path(card.__file__).parent / "templates" / "steam_card.html").read_text("utf8")
        self.assertIn(".bg-watermark {\n            display: none;", template)

    async def test_static_renderer_uses_snapshotted_resolution_scale(self):
        config = types.ModuleType("nonebot_plugin_steam_game_status.config")
        config.config_steam = types.SimpleNamespace(
            steam_card_watermark=False, steam_card_high_resolution=True
        )
        cache = types.ModuleType("nonebot_plugin_steam_game_status.cache")
        async def get_cached_image_url(url, **kwargs): return url
        cache.get_cached_image_url = get_cached_image_url
        rendering = types.ModuleType("nonebot_plugin_steam_game_status.rendering")
        calls = []
        async def template_to_image(**kwargs):
            calls.append(kwargs)
            return b"png"
        async def fetch_image_bytes(url):
            return None
        rendering.template_to_image = template_to_image
        rendering.fetch_image_bytes = fetch_image_bytes
        logger = self._logger_module()
        errors = []
        logger.logger.error = errors.append
        modules = {
            "nonebot": types.ModuleType("nonebot"),
            "nonebot.log": logger,
            "nonebot_plugin_steam_game_status.config": config,
            "nonebot_plugin_steam_game_status.cache": cache,
            "nonebot_plugin_steam_game_status.rendering": rendering,
        }
        with patch.object(card, "_prepare_background_style", new=AsyncMock(return_value="")) as prepare:
            await self._run_with_stubs(
                modules,
                lambda: card.render_steam_card("avatar", "player", "game", "playing", "bg"),
            )
        self.assertEqual(errors, [])
        self.assertEqual(calls[0]["device_scale_factor"], 4)
        prepare.assert_awaited_once_with(
            "bg", card.STEAM_CARD_VIEWPORT_WIDTH * 4,
            card.STEAM_CARD_VIEWPORT_HEIGHT * 4, False,
        )

    async def test_binding_and_help_renderers_follow_resolution_setting(self):
        config = types.ModuleType("nonebot_plugin_steam_game_status.config")
        settings = types.SimpleNamespace(steam_card_high_resolution=False)
        config.config_steam = settings
        rendering = types.ModuleType("nonebot_plugin_steam_game_status.rendering")
        calls = []
        async def template_to_image(**kwargs):
            calls.append(kwargs)
            return b"png"
        rendering.template_to_image = template_to_image
        modules = {
            "nonebot": types.ModuleType("nonebot"),
            "nonebot.log": self._logger_module(),
            "nonebot_plugin_steam_game_status.config": config,
            "nonebot_plugin_steam_game_status.rendering": rendering,
        }
        avatar_sizes = []
        async def prepare_avatar(*args, **kwargs):
            avatar_sizes.append(kwargs["size"])
            return "data:image/png;base64,avatar"
        with patch.object(card, "_prepare_avatar_data_url", new=prepare_avatar):
            async def render_both_modes():
                await card.render_bind_card("avatar", "player", "steam-id")
                await card.render_help_card()
                settings.steam_card_high_resolution = True
                await card.render_bind_card("avatar", "player", "steam-id")
                await card.render_help_card()
            await self._run_with_stubs(modules, render_both_modes)
        self.assertEqual([call["device_scale_factor"] for call in calls], [2, 2, 4, 4])
        self.assertEqual([call["width"] for call in calls], [342, 760, 342, 760])
        self.assertEqual(avatar_sizes, [120 * 2, 120 * 4])

    async def test_dynamic_cache_separates_watermark_setting(self):
        cache_paths = []

        class FakeCacheFile:
            def __init__(self, path):
                self.path = path

            def exists(self):
                return True

            def touch(self):
                pass

            def read_bytes(self):
                return b"cached-gif"

        class FakeCacheDir:
            def __truediv__(self, name):
                cache_paths.append(name)
                return FakeCacheFile(name)

        config = types.ModuleType("nonebot_plugin_steam_game_status.config")
        settings = types.SimpleNamespace(
            steam_card_watermark=False,
            steam_card_high_resolution=False,
            steam_dynamic_avatar_card=True,
            steam_dynamic_card_capture_duration_ms=100,
            steam_dynamic_card_frame_count=2,
            steam_dynamic_card_capture_interval_ms=40,
            steam_dynamic_card_frame_duration_ms=50,
            steam_dynamic_card_preserve_avatar_gif_timing=True,
            steam_dynamic_card_max_avatar_frames=20,
            steam_dynamic_card_cache=True,
            steam_dynamic_card_timeout_ms=100,
        )
        config.config_steam = settings
        source = types.ModuleType("nonebot_plugin_steam_game_status.source")
        source.dynamic_card_cache_dir = FakeCacheDir()
        pil = types.ModuleType("PIL")
        pil.Image = object()
        modules = {
            "nonebot": types.ModuleType("nonebot"),
            "nonebot.log": self._logger_module(),
            "PIL": pil,
            "nonebot_plugin_steam_game_status.config": config,
            "nonebot_plugin_steam_game_status.source": source,
        }

        async def render_both():
            await card.render_dynamic_steam_card(
                "https://example.com/avatar.gif", "player", "game", "playing"
            )
            settings.steam_card_watermark = True
            await card.render_dynamic_steam_card(
                "https://example.com/avatar.gif", "player", "game", "playing"
            )
            settings.steam_card_watermark = False
            settings.steam_card_high_resolution = True
            await card.render_dynamic_steam_card(
                "https://example.com/avatar.gif", "player", "game", "playing"
            )

        old_build_key = card.build_steam_card_cache_key
        digests = []
        def capture_key(**kwargs):
            digests.append(kwargs["template_digest"])
            return old_build_key(**kwargs)
        with patch.object(card, "build_steam_card_cache_key", side_effect=capture_key):
            results = await self._run_with_stubs(modules, render_both)
        self.assertIsNone(results)
        self.assertEqual(len(cache_paths), 3)
        self.assertNotEqual(cache_paths[0], cache_paths[1])
        self.assertNotEqual(cache_paths[0], cache_paths[2])
        self.assertEqual([path.endswith(".gif") for path in cache_paths], [True, True, True])
        self.assertTrue(digests[0].startswith("htmlkit-native-2x-v2:"))
        self.assertTrue(digests[1].startswith("htmlkit-native-2x-v2:"))
        self.assertTrue(digests[2].startswith("htmlkit-native-4x-v2:"))

    async def test_dynamic_composition_preserves_timing_and_grayscale_without_browser(self):
        from PIL import Image
        import io
        calls = []
        rendering = types.ModuleType("nonebot_plugin_steam_game_status.rendering")
        async def template_to_image(**kwargs):
            calls.append(kwargs)
            output = io.BytesIO()
            scale = kwargs.get("device_scale_factor", card.STEAM_CARD_OUTPUT_SCALE)
            Image.new("RGBA", (260 * scale, 72 * scale), "#202020").save(output, "PNG")
            return output.getvalue()
        rendering.template_to_image = template_to_image
        cache = types.ModuleType("nonebot_plugin_steam_game_status.cache")
        async def get_cached_image_url(url, **kwargs): return url
        cache.get_cached_image_url = get_cached_image_url
        config = types.ModuleType("nonebot_plugin_steam_game_status.config")
        config.config_steam = types.SimpleNamespace(steam_dynamic_card_preserve_avatar_gif_timing=True)
        modules = {
            "nonebot_plugin_steam_game_status.rendering": rendering,
            "nonebot_plugin_steam_game_status.cache": cache,
            "nonebot_plugin_steam_game_status.config": config,
        }
        frames = [(Image.new("RGB", (32, 32), "red"), 80),
                  (Image.new("RGB", (32, 32), "blue"), 140)]
        async def compose():
            return await card._render_dynamic_steam_card_with_avatar_frames(
                template_html="unused", avatar_frames=frames, player_name="p", game_name="g",
                action_text="a", card_class="compact grayscale-avatar stopped",
                viewport_width=260, viewport_height=72, background_url="",
                timeout_ms=500,
            )
        with patch.object(card, "_prepare_background_style", new=AsyncMock(return_value="")) as prepare_background:
            data = await self._run_with_stubs(modules, compose)
        prepare_background.assert_awaited_once_with(
            "", 260 * card.STEAM_CARD_OUTPUT_SCALE,
            72 * card.STEAM_CARD_OUTPUT_SCALE, False,
        )
        self.assertEqual(len(calls), 1)
        self.assertNotIn("nonebot_plugin_htmlrender", sys.modules)
        gif = Image.open(io.BytesIO(data))
        self.assertEqual(gif.size, (520, 144))
        self.assertEqual(gif.n_frames, 2)
        self.assertEqual([gif.seek(i) or gif.info["duration"] for i in range(gif.n_frames)], [80, 140])
        gif.seek(0)
        r, g, b = gif.convert("RGB").getpixel((50, 50))
        self.assertEqual(r, g)
        self.assertEqual(g, b)

        async def compose_high_resolution():
            return await card._render_dynamic_steam_card_with_avatar_frames(
                template_html="unused", avatar_frames=frames, player_name="p", game_name="g",
                action_text="a", card_class="compact", viewport_width=260,
                viewport_height=72, background_url="", timeout_ms=500, output_scale=4,
            )
        data_4x = await self._run_with_stubs(modules, compose_high_resolution)
        gif_4x = Image.open(io.BytesIO(data_4x))
        self.assertEqual(gif_4x.size, (1040, 288))
        self.assertEqual(gif_4x.n_frames, gif.n_frames)
        self.assertEqual(
            [gif_4x.seek(i) or gif_4x.info["duration"] for i in range(gif_4x.n_frames)],
            [80, 140],
        )
        gif_4x.seek(0)
        self.assertEqual(gif_4x.convert("RGB").getpixel((50, 50)), (255, 0, 0))

    async def test_dynamic_transparent_frame_does_not_retain_first_avatar(self):
        from PIL import Image
        import io
        rendering = types.ModuleType("nonebot_plugin_steam_game_status.rendering")
        async def template_to_image(**kwargs):
            output = io.BytesIO()
            Image.new("RGBA", (520, 144), "#202020").save(output, "PNG")
            return output.getvalue()
        rendering.template_to_image = template_to_image
        cache = types.ModuleType("nonebot_plugin_steam_game_status.cache")
        async def get_cached_image_url(url, **kwargs): return url
        cache.get_cached_image_url = get_cached_image_url
        modules = {"nonebot_plugin_steam_game_status.rendering": rendering,
                   "nonebot_plugin_steam_game_status.cache": cache}
        opaque = Image.new("RGBA", (32, 32), "red")
        transparent = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
        async def compose():
            return await card._render_dynamic_steam_card_with_avatar_frames(
                template_html="unused", avatar_frames=[(opaque, 100), (transparent, 120)],
                player_name="p", game_name="g", action_text="a", card_class="compact",
                viewport_width=260, viewport_height=72, background_url="", timeout_ms=500,
            )
        data = await self._run_with_stubs(modules, compose)
        gif = Image.open(io.BytesIO(data))
        gif.seek(1)
        r, g, b = gif.convert("RGB").getpixel((50, 50))
        self.assertEqual((r, g, b), (32, 32, 32))

    async def test_dynamic_alpha_compositing_matches_original_paste_semantics(self):
        from PIL import Image, ImageOps, ImageDraw, ImageChops
        import io
        import random
        rng = random.Random(11)
        base = Image.new("RGBA", (520, 144))
        base.putdata([(rng.randrange(256), rng.randrange(256), rng.randrange(256), 255)
                      for _ in range(520 * 144)])
        base_bytes_io = io.BytesIO()
        base.save(base_bytes_io, "PNG")
        avatars = []
        for seed, duration in ((30, 70), (160, 130)):
            avatar = Image.new("RGBA", (52, 52))
            avatar.putdata([((seed + x * 3) % 256, (seed + y * 5) % 256,
                             (seed + x + y) % 256, (x * 255) // 51)
                            for y in range(52) for x in range(52)])
            avatars.append((avatar, duration))

        actual = card._compose_dynamic_gif(base_bytes_io.getvalue(), avatars, "compact")
        x = y = 20
        width = height = 104
        rounded = Image.new("L", (width, height), 0)
        ImageDraw.Draw(rounded).rounded_rectangle((0, 0, width - 1, height - 1), radius=8, fill=255)
        expected_frames = []
        for avatar, _ in avatars:
            avatar = ImageOps.fit(avatar.convert("RGBA"), (width, height))
            mask = ImageChops.multiply(avatar.getchannel("A"), rounded)
            frame = base.copy()
            frame.paste(avatar, (x, y), mask)
            ImageDraw.Draw(frame).rounded_rectangle(
                (x - 6, y - 6, x + width + 5, y + height + 5),
                radius=12, outline="#90ba3c", width=6,
            )
            expected_frames.append(frame)
        expected_io = io.BytesIO()
        expected_frames[0].save(
            expected_io, format="GIF", save_all=True, append_images=expected_frames[1:],
            duration=[duration for _, duration in avatars], loop=0, disposal=2,
        )
        self.assertEqual(actual, expected_io.getvalue())

    async def test_avatar_data_url_validates_bytes_and_falls_back(self):
        rendering = types.ModuleType("nonebot_plugin_steam_game_status.rendering")
        async def fetch_image_bytes(url): return b"not-an-image"
        rendering.fetch_image_bytes = fetch_image_bytes
        cache = types.ModuleType("nonebot_plugin_steam_game_status.cache")
        async def get_cached_image_url(url, **kwargs): return url
        cache.get_cached_image_url = get_cached_image_url
        modules = {"nonebot_plugin_steam_game_status.rendering": rendering,
                   "nonebot_plugin_steam_game_status.cache": cache}
        async def prepare():
            return await card._prepare_avatar_data_url("broken", grayscale=True)
        data_url = await self._run_with_stubs(modules, prepare)
        self.assertTrue(data_url.startswith("data:image/png;base64,"))

    async def test_grayscale_background_is_gray_after_overlay(self):
        from PIL import Image
        import io
        output = io.BytesIO()
        Image.new("RGB", (20, 10), "red").save(output, "PNG")
        rendering = types.ModuleType("nonebot_plugin_steam_game_status.rendering")
        async def fetch_image_bytes(url): return output.getvalue()
        rendering.fetch_image_bytes = fetch_image_bytes
        async def prepare():
            return await card._prepare_background_style("fake", 10, 8, grayscale=True)
        style = await self._run_with_stubs(
            {"nonebot_plugin_steam_game_status.rendering": rendering}, prepare
        )
        encoded = style.split("base64,", 1)[1].split("'", 1)[0]
        image = Image.open(io.BytesIO(__import__("base64").b64decode(encoded))).convert("RGB")
        r, g, b = image.getpixel((5, 4))
        self.assertEqual(r, g)
        self.assertEqual(g, b)

    async def test_binding_avatar_png_is_circular_with_transparent_corners(self):
        from PIL import Image
        import io
        source = io.BytesIO()
        Image.new("RGBA", (40, 20), (220, 30, 50, 255)).save(source, "PNG")
        rendering = types.ModuleType("nonebot_plugin_steam_game_status.rendering")
        async def fetch_image_bytes(url): return source.getvalue()
        rendering.fetch_image_bytes = fetch_image_bytes
        cache = types.ModuleType("nonebot_plugin_steam_game_status.cache")
        async def get_cached_image_url(url, **kwargs): return url
        cache.get_cached_image_url = get_cached_image_url
        modules = {"nonebot_plugin_steam_game_status.rendering": rendering,
                   "nonebot_plugin_steam_game_status.cache": cache}
        async def prepare():
            return await card._prepare_avatar_data_url("avatar", circular=True, size=240)
        data_url = await self._run_with_stubs(modules, prepare)
        image = Image.open(io.BytesIO(__import__("base64").b64decode(data_url.split(",", 1)[1])))
        self.assertEqual(image.size, (240, 240))
        self.assertEqual(image.getpixel((0, 0))[3], 0)
        self.assertGreater(image.getpixel((120, 120))[3], 0)

    async def test_cancelled_dynamic_cpu_job_keeps_slot_until_thread_finishes(self):
        import threading
        started = [asyncio.Event(), asyncio.Event()]
        third_started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def blocked(signal):
            loop.call_soon_threadsafe(signal.set)
            release.wait(2)
            return True

        first = asyncio.create_task(card._run_dynamic_cpu(blocked, started[0]))
        second = asyncio.create_task(card._run_dynamic_cpu(blocked, started[1]))
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started)), timeout=1)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        third = asyncio.create_task(card._run_dynamic_cpu(blocked, third_started))
        await asyncio.sleep(0.05)
        self.assertFalse(third_started.is_set())
        release.set()
        await asyncio.wait_for(third_started.wait(), timeout=1)
        self.assertTrue(await asyncio.wait_for(second, timeout=1))
        self.assertTrue(await asyncio.wait_for(third, timeout=1))

    async def test_cancelled_dynamic_cpu_waiter_is_not_submitted(self):
        import threading
        started = [asyncio.Event(), asyncio.Event()]
        release = threading.Event()
        loop = asyncio.get_running_loop()
        submitted = []

        def blocked(index):
            loop.call_soon_threadsafe(started[index].set)
            release.wait(2)

        def should_not_run():
            submitted.append(True)

        first = asyncio.create_task(card._run_dynamic_cpu(blocked, 0))
        second = asyncio.create_task(card._run_dynamic_cpu(blocked, 1))
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started)), timeout=1)
        waiter = asyncio.create_task(card._run_dynamic_cpu(should_not_run))
        await asyncio.sleep(0)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        release.set()
        await asyncio.gather(first, second)
        await asyncio.sleep(0.05)
        self.assertEqual(submitted, [])

    async def test_dynamic_cache_atomic_write_failure_preserves_old_file(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as directory:
            cache_file = Path(directory) / "card.gif"
            cache_file.write_bytes(b"complete-old-gif")
            with patch("os.replace", side_effect=OSError("simulated replace failure")):
                with self.assertRaises(OSError):
                    card._write_dynamic_cache(cache_file, b"new-gif")
            self.assertEqual(cache_file.read_bytes(), b"complete-old-gif")
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])
            self.assertEqual(list(Path(directory).glob(".*.tmp")), [])

if __name__ == "__main__":
    unittest.main()
