"""Render real HTMLKit/Pillow samples without a running bot or Steam API key.

Run in an installed plugin environment with the HTTPX client driver:
    python scripts/render_smoke.py --require-no-browser
"""

import argparse
import asyncio
import importlib.util
import io
import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import nonebot
from PIL import Image, ImageDraw, ImageSequence


def image_bytes(image, image_format="PNG", **kwargs):
    output = io.BytesIO()
    image.save(output, format=image_format, **kwargs)
    return output.getvalue()


async def check_rendering(output_dir, require_no_browser, wall_user=None, high_resolution=False):
    if require_no_browser:
        assert importlib.util.find_spec("playwright") is None, "Use an environment without Playwright"
        assert importlib.util.find_spec("nonebot_plugin_htmlrender") is None, "HTMLRender must not be installed"
    nonebot.init(
        driver="~httpx", log_level="WARNING",
        localstore_data_dir=output_dir / "data", localstore_cache_dir=output_dir / "cache",
        localstore_config_dir=output_dir / "config", steam_dynamic_avatar_card=True,
        steam_card_high_resolution=high_resolution,
    )
    assert nonebot.load_plugin("nonebot_plugin_steam_game_status") is not None
    import nonebot_plugin_htmlkit
    from nonebot_plugin_steam_game_status import api, card
    from nonebot_plugin_steam_game_status.config import config_steam
    from nonebot_plugin_steam_game_status.rendering import shutdown_rendering

    # No application startup loop is run in this standalone smoke test.
    nonebot_plugin_htmlkit.init_fontconfig()
    frames = []
    for color in ("#d88848", "#508bba", "#829e47"):
        frame = Image.new("RGBA", (96, 96), color)
        draw = ImageDraw.Draw(frame)
        draw.ellipse((16, 12, 80, 76), fill="#eedba0")
        frames.append(frame)
    hero = Image.new("RGB", (900, 300), "#125579")
    ImageDraw.Draw(hero).ellipse((250, -100, 850, 400), fill="#ac3e8a")
    resources = {
        "/avatar.png": ("image/png", image_bytes(frames[0])),
        "/hero.png": ("image/png", image_bytes(hero)),
        "/avatar.gif": ("image/gif", image_bytes(frames[0], "GIF", save_all=True,
            append_images=frames[1:], duration=[80, 120, 200], loop=0, disposal=2)),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in resources:
                self.send_error(404)
                return
            content_type, body = resources[self.path]
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    reports = []
    scale = 4 if high_resolution else 2

    def save(name, data, expected_format, expected_size=None, expected_width=None):
        assert data, f"No image returned for {name}"
        path = output_dir / name
        path.write_bytes(data)
        with Image.open(io.BytesIO(data)) as image:
            assert image.format == expected_format, (name, image.format)
            if expected_size is not None:
                assert image.size == expected_size, (name, image.size, expected_size)
            if expected_width is not None:
                assert image.width == expected_width, (name, image.width, expected_width)
                assert image.height > 0, (name, image.size)
            durations = [frame.info.get("duration", 0) for frame in ImageSequence.Iterator(image)]
            reports.append({"file": str(path), "size": image.size,
                "frames": getattr(image, "n_frames", 1), "duration_ms": sum(durations)})
        return data

    try:
        save("status.png", await card.render_steam_card(base + "/avatar.png", "测试玩家 Alice",
            "星引擎 Party", "开始玩", base + "/hero.png"), "PNG",
            (356 * scale, 88 * scale))
        gray = save("stopped-gray.png", await card.render_steam_card(base + "/avatar.png", "测试玩家 Alice",
            "星引擎 Party", "玩了 1小时 后停止", base + "/hero.png",
            avatar_grayscale=True, background_grayscale=True, stopped=True), "PNG",
            (356 * scale, 88 * scale))
        with Image.open(io.BytesIO(gray)) as image:
            pixel = image.convert("RGB").getpixel((image.width - 20, image.height // 2))
            assert pixel[0] == pixel[1] == pixel[2], pixel
        save("bind.png", await card.render_bind_card(base + "/avatar.png", "测试玩家 Alice", "76561198998658991"),
            "PNG", expected_width=342 * scale)
        save("help.png", await card.render_help_card(), "PNG", expected_width=760 * scale)
        description = save("description.jpg", await api.generate_image(
            '<h1>中文商店介绍</h1><p>正常显示中文、列表和本地 HTTP 图片。</p>'
            f'<img class="bb_img" src="{base}/hero.png"><ul class="bb_ul"><li>功能验证</li></ul>',
            width=400), "JPEG")
        with Image.open(io.BytesIO(description)) as image:
            assert image.width == 800, ("description.jpg", image.size)
        save("missing-avatar.png", await card.render_steam_card(base + "/missing.png", "加载失败占位",
            "示例游戏", "开始玩"), "PNG", (356 * scale, 88 * scale))
        preserved = save("dynamic-original.gif", await card.render_dynamic_steam_card(base + "/avatar.gif",
            "动态头像", "星引擎 Party", "开始玩", base + "/hero.png"), "GIF",
            (260 * scale, 72 * scale))
        with Image.open(io.BytesIO(preserved)) as image:
            assert [frame.info["duration"] for frame in ImageSequence.Iterator(image)] == [80, 120, 200]
        config_steam.steam_dynamic_card_preserve_avatar_gif_timing = False
        save("dynamic-sampled.gif", await card.render_dynamic_steam_card(base + "/avatar.gif",
            "动态头像", "星引擎 Party", "开始玩", base + "/hero.png"), "GIF",
            (260 * scale, 72 * scale))
        assert reports[-1]["duration_ms"] == config_steam.steam_dynamic_card_capture_duration_ms
        config_steam.steam_card_watermark = True
        save("watermark.png", await card.render_steam_card(base + "/avatar.png", "测试玩家 Alice",
            "星引擎 Party", "开始玩", base + "/hero.png"), "PNG",
            (356 * scale, 88 * scale))
        if wall_user:
            save("playtime-wall.png", await api.get_steam_playtime(wall_user), "PNG")
    finally:
        try:
            await shutdown_rendering()
        finally:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            await asyncio.to_thread(thread.join, timeout=2)
    print(json.dumps(reports, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--require-no-browser", action="store_true")
    parser.add_argument("--wall-user", help="Optionally render the Steam playtime wall for this user")
    parser.add_argument("--high-resolution", action="store_true", help="Render native 4x card images")
    args = parser.parse_args()
    directory = args.output or Path(tempfile.mkdtemp(prefix="steam-render-smoke-"))
    directory.mkdir(parents=True, exist_ok=True)
    asyncio.run(check_rendering(
        directory.resolve(), args.require_no_browser, args.wall_user, args.high_resolution
    ))
