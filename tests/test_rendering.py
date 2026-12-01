import asyncio
import base64
import importlib.machinery
import importlib.util
import io
import sys
import threading
import types
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image


rendering_path = Path(__file__).resolve().parents[1] / "nonebot_plugin_steam_game_status" / "rendering.py"
rendering_spec = importlib.util.spec_from_file_location("rendering", rendering_path)
assert rendering_spec and rendering_spec.loader
rendering = importlib.util.module_from_spec(rendering_spec)
rendering_spec.loader.exec_module(rendering)


def make_image_bytes(image_format="PNG", size=(2, 3), color=(12, 34, 56, 78)):
    image = Image.new("RGBA", size, color=color)
    output = io.BytesIO()
    if image_format == "JPEG":
        image = image.convert("RGB")
    image.save(output, format=image_format)
    return output.getvalue()


class TestRendering(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = []
        self.output = make_image_bytes()

    async def asyncTearDown(self):
        await rendering.shutdown_rendering()

    async def call_with_htmlkit(self, operation, *, htmlkit_result=None, htmlkit_side_effect=None):
        async def fake_html_to_pic(**kwargs):
            self.calls.append({**kwargs, "_worker_loop": asyncio.get_running_loop(), "_worker_thread": threading.get_ident()})
            if htmlkit_side_effect:
                return await htmlkit_side_effect(**kwargs)
            return htmlkit_result if htmlkit_result is not None else self.output

        htmlkit = types.ModuleType("nonebot_plugin_htmlkit")
        htmlkit.html_to_pic = fake_html_to_pic
        with patch.dict(sys.modules, {"nonebot_plugin_htmlkit": htmlkit}):
            return await operation()

    async def call_with_package_stubs(self, operation, submodules, extra_modules=None):
        package_name = "nonebot_plugin_steam_game_status"
        package = types.ModuleType(package_name)
        package.__path__ = []
        modules = {package_name: package}
        modules.update({f"{package_name}.{name}": module for name, module in submodules.items()})
        modules.update(extra_modules or {})
        with (
            patch.object(rendering, "__package__", package_name),
            patch.object(
                rendering,
                "__spec__",
                importlib.machinery.ModuleSpec(f"{package_name}.rendering", loader=None),
            ),
            patch.dict(sys.modules, modules),
        ):
            return await operation()

    async def test_htmlkit_contract_and_png_device_scale(self):
        async def render():
            return await rendering.html_to_image(
                "<html><head></head><body>card</body></html>",
                width=321,
                base_url="file:///tmp/render assets/",
                device_scale_factor=2,
            )

        result = await self.call_with_htmlkit(render)
        with Image.open(io.BytesIO(result)) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size, (4, 6))
        call = self.calls[0]
        self.assertEqual(call["base_url"], "file:///tmp/render assets/")
        self.assertEqual(call["dpi"], 96)
        self.assertEqual(call["max_width"], 321)
        self.assertIs(call["allow_refit"], False)
        self.assertEqual(call["image_format"], "png")
        self.assertEqual(call["jpeg_quality"], 90)
        self.assertTrue(callable(call["img_fetch_fn"]))
        self.assertTrue(callable(call["css_fetch_fn"]))

    async def test_jpeg_quality_and_scaled_output_format(self):
        jpeg_bytes = make_image_bytes("JPEG")

        async def render():
            return await rendering.html_to_image(
                "<body>content</body>", image_format="jpeg", quality=73, device_scale_factor=1.5
            )

        result = await self.call_with_htmlkit(render, htmlkit_result=jpeg_bytes)
        with Image.open(io.BytesIO(result)) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.size, (3, 4))
        self.assertEqual(self.calls[0]["image_format"], "jpeg")
        self.assertEqual(self.calls[0]["jpeg_quality"], 73)

    async def test_template_autoescapes_and_uses_resolved_directory_base(self):
        with TemporaryDirectory() as temp_dir:
            template_dir = Path(temp_dir)
            (template_dir / "card.html").write_text(
                "<html><head></head><body>{{ player }}</body></html>", encoding="utf8"
            )

            async def render():
                return await rendering.template_to_image(
                    template_dir,
                    "card.html",
                    {"player": "<script>nope</script>"},
                    width=240,
                    device_scale_factor=1,
                )

            await self.call_with_htmlkit(render)
            call_html = self.calls[0]["html"]
            self.assertIn("&lt;script&gt;nope&lt;/script&gt;", call_html)
            self.assertNotIn("<script>nope</script>", call_html)
            self.assertEqual(self.calls[0]["base_url"], template_dir.resolve().as_uri() + "/")

    async def test_data_uri_supports_base64_and_percent_encoding(self):
        payload = b"image payload"
        encoded = base64.b64encode(payload).decode("ascii")
        self.assertEqual(await rendering.fetch_image_bytes(f"data:image/png;base64,{encoded}"), payload)
        self.assertEqual(await rendering.fetch_image_bytes("data:text/plain,hello%20world"), b"hello world")
        self.assertIsNone(await rendering.fetch_image_bytes("data:image/png;base64,%%%"))

    async def test_file_uri_decodes_escaped_path(self):
        with TemporaryDirectory() as temp_dir:
            image_path = Path(temp_dir) / "image with space.bin"
            image_path.write_bytes(b"local image")
            self.assertEqual(await rendering.fetch_image_bytes(image_path.as_uri()), b"local image")

    async def test_http_fetch_uses_project_http_client_and_request_timeout(self):
        calls = []

        class Request:
            def __init__(self, method, url, **kwargs):
                calls.append((method, url, kwargs))

        class SafeResponse:
            def __init__(self, response):
                self.status_code = response.status_code
                self.content = response.content

        class Client:
            async def request(self, request):
                return types.SimpleNamespace(status_code=200, content=b"remote image")

        @asynccontextmanager
        async def http_client():
            calls.append("http_client")
            yield Client()

        nonebot = types.ModuleType("nonebot")
        nonebot_internal = types.ModuleType("nonebot.internal")
        driver = types.ModuleType("nonebot.internal.driver")
        driver.Request = Request
        model = types.ModuleType("nonebot_plugin_steam_game_status.model")
        model.SafeResponse = SafeResponse
        utils = types.ModuleType("nonebot_plugin_steam_game_status.utils")
        utils.http_client = http_client

        async def fetch():
            return await rendering.fetch_image_bytes("https://assets.example/image.png")

        absolute_modules = {
            "nonebot": nonebot,
            "nonebot.internal": nonebot_internal,
            "nonebot.internal.driver": driver,
        }
        result = await self.call_with_package_stubs(
            fetch, {"model": model, "utils": utils}, extra_modules=absolute_modules
        )
        self.assertEqual(result, b"remote image")
        self.assertEqual(calls[0], "http_client")
        self.assertEqual(calls[1], ("GET", "https://assets.example/image.png", {"timeout": 10}))

    async def test_http_failure_returns_none(self):
        class Request:
            def __init__(self, *args, **kwargs):
                pass

        class SafeResponse:
            def __init__(self, response):
                self.status_code = response.status_code
                self.content = response.content

        class Client:
            async def request(self, request):
                return types.SimpleNamespace(status_code=503, content=b"unavailable")

        @asynccontextmanager
        async def http_client():
            yield Client()

        driver = types.ModuleType("nonebot.internal.driver")
        driver.Request = Request
        model = types.ModuleType("nonebot_plugin_steam_game_status.model")
        model.SafeResponse = SafeResponse
        utils = types.ModuleType("nonebot_plugin_steam_game_status.utils")
        utils.http_client = http_client
        logger_module = types.ModuleType("nonebot.log")
        logger_module.logger = types.SimpleNamespace(debug=Mock())
        modules = {
            "nonebot": types.ModuleType("nonebot"),
            "nonebot.log": logger_module,
            "nonebot.internal": types.ModuleType("nonebot.internal"),
            "nonebot.internal.driver": driver,
        }

        async def fetch():
            return await rendering.fetch_image_bytes("https://assets.example/fail.png")

        result = await self.call_with_package_stubs(
            fetch,
            {"model": model, "utils": utils},
            extra_modules={
                "nonebot": types.ModuleType("nonebot"),
                "nonebot.log": logger_module,
                "nonebot.internal": types.ModuleType("nonebot.internal"),
                "nonebot.internal.driver": driver,
            },
        )
        self.assertIsNone(result)

    async def test_http_exception_returns_none(self):
        class Request:
            def __init__(self, *args, **kwargs):
                pass

        class Client:
            async def request(self, request):
                raise OSError("network unavailable")

        @asynccontextmanager
        async def http_client():
            yield Client()

        driver = types.ModuleType("nonebot.internal.driver")
        driver.Request = Request
        model = types.ModuleType("nonebot_plugin_steam_game_status.model")
        model.SafeResponse = lambda response: response
        utils = types.ModuleType("nonebot_plugin_steam_game_status.utils")
        utils.http_client = http_client
        logger_module = types.ModuleType("nonebot.log")
        logger_module.logger = types.SimpleNamespace(debug=Mock())

        async def fetch():
            return await rendering.fetch_image_bytes("https://assets.example/offline.png")

        result = await self.call_with_package_stubs(
            fetch,
            {"model": model, "utils": utils},
            extra_modules={
                "nonebot": types.ModuleType("nonebot"),
                "nonebot.log": logger_module,
                "nonebot.internal": types.ModuleType("nonebot.internal"),
                "nonebot.internal.driver": driver,
            },
        )
        self.assertIsNone(result)

    async def test_timeout_propagates(self):
        async def wait_forever(**kwargs):
            await asyncio.Event().wait()

        async def render():
            return await rendering.html_to_image("<body></body>", timeout_ms=10)

        with self.assertRaises(asyncio.TimeoutError):
            await self.call_with_htmlkit(render, htmlkit_side_effect=wait_forever)

    async def test_htmlkit_failure_propagates(self):
        async def fail(**kwargs):
            raise RuntimeError("render failed")

        async def render():
            return await rendering.html_to_image("<body></body>")

        with self.assertRaisesRegex(RuntimeError, "render failed"):
            await self.call_with_htmlkit(render, htmlkit_side_effect=fail)

    async def test_htmlkit_runs_on_dedicated_selector_loop_and_fetch_bridges_to_owner(self):
        owner_loop = asyncio.get_running_loop()
        owner_thread = threading.get_ident()
        fetch_context = []

        async def fake_fetch(url):
            fetch_context.append((asyncio.get_running_loop(), threading.get_ident(), url))
            if url.startswith("data:text/css,"):
                return b"body{color:red}"
            return b"bridged image"

        async def fake_html_to_pic(**kwargs):
            self.calls.append({**kwargs, "_worker_loop": asyncio.get_running_loop(), "_worker_thread": threading.get_ident()})
            self.assertEqual(await kwargs["img_fetch_fn"]("https://example.com/image.png"), b"bridged image")
            self.assertEqual(await kwargs["css_fetch_fn"]("data:text/css,body%7Bcolor%3Ared%7D"), "body{color:red}")
            return self.output

        htmlkit = types.ModuleType("nonebot_plugin_htmlkit")
        htmlkit.html_to_pic = fake_html_to_pic
        with patch.object(rendering, "fetch_image_bytes", fake_fetch), patch.dict(sys.modules, {"nonebot_plugin_htmlkit": htmlkit}):
            result = await rendering.html_to_image("<body></body>", device_scale_factor=1)

        self.assertEqual(result, self.output)
        worker_loop = self.calls[0]["_worker_loop"]
        self.assertIsInstance(worker_loop, asyncio.SelectorEventLoop)
        self.assertIsNot(worker_loop, owner_loop)
        self.assertNotEqual(self.calls[0]["_worker_thread"], owner_thread)
        self.assertEqual(fetch_context, [
            (owner_loop, owner_thread, "https://example.com/image.png"),
            (owner_loop, owner_thread, "data:text/css,body%7Bcolor%3Ared%7D"),
        ])

    async def test_timeout_cancels_worker_render_task(self):
        started = threading.Event()
        cancelled = threading.Event()

        async def wait_until_cancelled(**kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def render():
            return await rendering.html_to_image("<body></body>", timeout_ms=30)

        with self.assertRaises(asyncio.TimeoutError):
            await self.call_with_htmlkit(render, htmlkit_side_effect=wait_until_cancelled)
        self.assertTrue(await asyncio.to_thread(started.wait, 1))
        self.assertTrue(await asyncio.to_thread(cancelled.wait, 1))

    async def test_shutdown_closes_worker_and_next_render_restarts_it(self):
        async def render():
            return await rendering.html_to_image("<body></body>", device_scale_factor=1)

        await self.call_with_htmlkit(render)
        first_loop = rendering._render_loop
        first_thread = rendering._render_thread
        self.assertIsNotNone(first_loop)
        self.assertTrue(first_thread.is_alive())
        await rendering.shutdown_rendering()
        self.assertTrue(first_loop.is_closed())
        self.assertFalse(first_thread.is_alive())

        await self.call_with_htmlkit(render)
        self.assertIsNot(rendering._render_loop, first_loop)
        self.assertIsNot(rendering._render_thread, first_thread)

    async def test_worker_startup_exception_is_propagated_without_blocking_owner_loop(self):
        async def fail_initialization():
            raise RuntimeError("startup failed")

        async def tick():
            await asyncio.sleep(0)
            return "alive"

        with patch.object(rendering, "_initialize_render_loop", fail_initialization):
            startup = asyncio.create_task(asyncio.to_thread(rendering._ensure_render_loop))
            self.assertEqual(await tick(), "alive")
            with self.assertRaisesRegex(RuntimeError, "failed to start"):
                await asyncio.wait_for(startup, 1)

    async def test_render_concurrency_is_limited_to_two(self):
        active = 0
        peak = 0

        async def slow_render(**kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.03)
            active -= 1
            return self.output

        async def render_one():
            return await rendering.html_to_image("<body></body>", device_scale_factor=1)

        await self.call_with_htmlkit(
            lambda: asyncio.gather(*(render_one() for _ in range(6))),
            htmlkit_side_effect=slow_render,
        )
        self.assertEqual(peak, 2)

    async def test_cancelling_shutdown_does_not_abandon_worker_cleanup(self):
        started = threading.Event()
        cancelled = threading.Event()

        async def wait_until_cancelled(**kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def render_one():
            return await rendering.html_to_image("<body></body>", device_scale_factor=1)

        render_task = asyncio.create_task(
            self.call_with_htmlkit(render_one, htmlkit_side_effect=wait_until_cancelled)
        )
        self.assertTrue(await asyncio.to_thread(started.wait, 1))
        old_thread = rendering._render_thread
        old_loop = rendering._render_loop
        shutdown_task = asyncio.create_task(rendering.shutdown_rendering())
        await asyncio.sleep(0)
        shutdown_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await shutdown_task
        self.assertTrue(await asyncio.to_thread(cancelled.wait, 1))
        with self.assertRaises(asyncio.CancelledError):
            await render_task
        await asyncio.to_thread(old_thread.join, 2)
        self.assertFalse(old_thread.is_alive())
        self.assertTrue(old_loop.is_closed())
        self.assertIsNone(rendering._render_thread)

    async def test_shutdown_waiting_for_startup_lock_keeps_owner_loop_responsive(self):
        owner_loop = asyncio.get_running_loop()
        started = asyncio.Event()
        initialize = rendering._initialize_render_loop

        async def slow_initialization():
            owner_loop.call_soon_threadsafe(started.set)
            # _ensure_render_loop holds its lifecycle lock during this wait.
            await asyncio.sleep(.25)
            await initialize()

        with patch.object(rendering, "_initialize_render_loop", slow_initialization):
            startup = asyncio.create_task(asyncio.to_thread(rendering._ensure_render_loop))
            await asyncio.wait_for(started.wait(), 1)
            shutdown = asyncio.create_task(rendering.shutdown_rendering())
            began = owner_loop.time()
            for _ in range(3):
                await asyncio.sleep(.01)
            self.assertLess(owner_loop.time() - began, .15)
            self.assertFalse(startup.done())
            await asyncio.wait_for(asyncio.gather(startup, shutdown), 2)

        self.assertIsNone(rendering._render_thread)

    async def test_cancelled_shutdown_still_cleans_up_when_startup_held_lock(self):
        owner_loop = asyncio.get_running_loop()
        started = asyncio.Event()
        initialize = rendering._initialize_render_loop

        async def slow_initialization():
            owner_loop.call_soon_threadsafe(started.set)
            await asyncio.sleep(.15)
            await initialize()

        with patch.object(rendering, "_initialize_render_loop", slow_initialization):
            startup = asyncio.create_task(asyncio.to_thread(rendering._ensure_render_loop))
            await asyncio.wait_for(started.wait(), 1)
            old_thread = rendering._render_thread
            shutdown = asyncio.create_task(rendering.shutdown_rendering())
            await asyncio.sleep(.01)
            shutdown.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await shutdown
            await asyncio.wait_for(startup, 1)
            await asyncio.to_thread(old_thread.join, 2)

        self.assertFalse(old_thread.is_alive())
        self.assertIsNone(rendering._render_thread)


if __name__ == "__main__":
    unittest.main()
