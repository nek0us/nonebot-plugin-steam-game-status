import asyncio
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import asynccontextmanager
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from urllib.request import url2pathname

from PIL import Image


cache_module_path = Path(__file__).resolve().parents[1] / "nonebot_plugin_steam_game_status" / "cache.py"
cache_spec = importlib.util.spec_from_file_location("cache", cache_module_path)
assert cache_spec and cache_spec.loader
cache = importlib.util.module_from_spec(cache_spec)
cache_spec.loader.exec_module(cache)


class TestCacheCleanup(unittest.TestCase):
    def test_image_resource_variants_use_distinct_deterministic_paths(self):
        cache_dir = Path("image-cache")
        url = "https://example.com/avatar.jpg?size=full"

        original = cache.build_image_resource_cache_file(cache_dir, url, False)
        grayscale = cache.build_image_resource_cache_file(cache_dir, url, True)

        self.assertNotEqual(original, grayscale)
        self.assertEqual(original.suffix, ".jpg")
        self.assertEqual(grayscale.suffix, ".png")

    def test_removes_only_expired_files(self):
        with tempfile.TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            expired = cache_dir / "expired.gif"
            retained = cache_dir / "retained.gif"
            nested_dir = cache_dir / "nested"
            expired.write_bytes(b"expired")
            retained.write_bytes(b"retained")
            nested_dir.mkdir()
            old_time = time.time() - 2 * 24 * 60 * 60
            os.utime(expired, (old_time, old_time))

            self.assertEqual(cache.cleanup_expired_cache_files(cache_dir, 1), 1)
            self.assertFalse(expired.exists())
            self.assertTrue(retained.exists())
            self.assertTrue(nested_dir.exists())

    def test_zero_retention_disables_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            cache_file = Path(directory) / "cached.gif"
            cache_file.write_bytes(b"cached")
            old_time = time.time() - 2 * 24 * 60 * 60
            os.utime(cache_file, (old_time, old_time))

            self.assertEqual(cache.cleanup_expired_cache_files(Path(directory), 0), 0)
            self.assertTrue(cache_file.exists())


class TestCachePillowOffload(unittest.IsolatedAsyncioTestCase):
    async def call_with_stubs(self, operation, modules):
        package_name = "nonebot_plugin_steam_game_status"
        package = types.ModuleType(package_name)
        package.__path__ = []
        with (
            patch.object(cache, "__package__", package_name),
            patch.object(cache, "__spec__", importlib.machinery.ModuleSpec(f"{package_name}.cache", loader=None)),
            patch.dict(sys.modules, {package_name: package, **modules}),
        ):
            return await operation()

    async def _exercise_gray_cache_path(self, statuses, expected_source_type):
        with tempfile.TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            image_output = io.BytesIO()
            Image.new("RGB", (3, 2), (220, 20, 40)).save(image_output, format="PNG")
            image_bytes = image_output.getvalue()
            recorded_statuses = iter(statuses)
            helper_threads = []
            helper_sources = []
            original_helper = cache._save_grayscale_png

            def tracked_helper(source, target):
                helper_threads.append(threading.get_ident())
                helper_sources.append(source)
                return original_helper(source, target)

            class Request:
                def __init__(self, *args, **kwargs):
                    pass

            class Client:
                async def request(self, request):
                    status = next(recorded_statuses)
                    return types.SimpleNamespace(
                        status_code=status,
                        content=image_bytes,
                        headers={"content-type": "image/png"},
                    )

            @asynccontextmanager
            async def http_client():
                yield Client()

            driver = types.ModuleType("nonebot.internal.driver")
            driver.Request = Request
            logger_module = types.ModuleType("nonebot.log")
            logger_module.logger = types.SimpleNamespace(debug=Mock())
            model = types.ModuleType("nonebot_plugin_steam_game_status.model")
            model.SafeResponse = lambda response: response
            source = types.ModuleType("nonebot_plugin_steam_game_status.source")
            source.image_resource_cache_dir = cache_dir
            utils = types.ModuleType("nonebot_plugin_steam_game_status.utils")
            utils.http_client = http_client
            modules = {
                "nonebot": types.ModuleType("nonebot"),
                "nonebot.log": logger_module,
                "nonebot.internal": types.ModuleType("nonebot.internal"),
                "nonebot.internal.driver": driver,
                "nonebot_plugin_steam_game_status.model": model,
                "nonebot_plugin_steam_game_status.source": source,
                "nonebot_plugin_steam_game_status.utils": utils,
            }
            owner_thread = threading.get_ident()

            async def fetch():
                with patch.object(cache, "_save_grayscale_png", tracked_helper):
                    return await cache.get_cached_image_url("https://example.com/avatar.png", grayscale=True)

            result = await self.call_with_stubs(fetch, modules)
            target = Path(url2pathname(urlsplit(result).path))
            self.assertTrue(target.exists())
            with Image.open(target) as image:
                self.assertEqual(image.mode, "L")
                self.assertEqual(image.size, (3, 2))
            self.assertEqual(len(helper_threads), 1)
            self.assertNotEqual(helper_threads[0], owner_thread)
            self.assertIsInstance(helper_sources[0], expected_source_type)

    async def test_grayscale_from_original_file_is_offloaded(self):
        await self._exercise_gray_cache_path((200,), Path)

    async def test_grayscale_from_http_content_is_offloaded(self):
        await self._exercise_gray_cache_path((503, 200), bytes)

    async def test_failed_atomic_replace_leaves_no_partial_cache_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "gray.png"
            source = io.BytesIO()
            Image.new("RGB", (3, 2), (220, 20, 40)).save(source, format="PNG")
            with patch.object(cache.os, "replace", side_effect=OSError("replace failed")):
                with self.assertRaisesRegex(OSError, "replace failed"):
                    await asyncio.to_thread(cache._save_grayscale_png, source.getvalue(), target)
            self.assertFalse(target.exists())
            self.assertEqual(list(Path(directory).iterdir()), [])
