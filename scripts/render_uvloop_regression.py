"""Exercise the installed renderer under the Bot's actual event loop.

Run in an isolated working directory, never with the Bot's production data:
    python -X faulthandler render_uvloop_regression.py --loop uvloop --iterations 5

Optional --avatar-url arguments fetch public GIFs once before benchmarking.
No messaging adapters, API keys, Bot connections, or scheduler are started.
"""

import argparse
import asyncio
import gc
import importlib.util
import io
import json
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw, ImageSequence

from render_smoke import check_rendering, image_bytes

try:
    import resource
except ImportError:
    resource = None


def gif_info(data):
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "GIF"
        durations = [frame.info.get("duration", 0) for frame in ImageSequence.Iterator(image)]
        return {"bytes": len(data), "size": image.size, "frames": len(durations),
                "duration_ms": sum(durations)}


def synthetic_avatar():
    # Many frames and a detailed background reproduce allocation/GC pressure
    # absent from the original three-frame smoke fixture.
    background = Image.effect_noise((184, 184), 40).convert("RGB")
    frames = []
    for index in range(145):
        frame = background.copy()
        x = index % 120
        ImageDraw.Draw(frame).ellipse((x, 40, x + 60, 100), fill="#e5a544")
        frames.append(frame)
    return image_bytes(frames[0], "GIF", save_all=True, append_images=frames[1:],
                       duration=30, loop=0, disposal=2)


async def check_stress(output_dir, iterations, avatar_urls, max_loop_lag):
    from nonebot_plugin_steam_game_status import card
    from nonebot_plugin_steam_game_status.config import config_steam
    from nonebot_plugin_steam_game_status.rendering import fetch_image_bytes

    config_steam.steam_dynamic_card_preserve_avatar_gif_timing = True
    config_steam.steam_dynamic_card_max_avatar_frames = 0
    config_steam.steam_card_watermark = False
    avatars = []
    for url in avatar_urls:
        data = await fetch_image_bytes(url)
        assert data and len(data) <= 15 * 1024 * 1024, "Avatar unavailable or exceeds 15 MiB"
        avatars.append(data)
    if not avatars:
        avatars.append(await asyncio.to_thread(synthetic_avatar))
    infos = [await asyncio.to_thread(gif_info, data) for data in avatars]
    assert all(info["frames"] > 1 for info in infos), infos
    hero = Image.effect_noise((780, 216), 30).convert("RGB")
    resources = {f"/avatar-{index}.gif": ("image/gif", data)
                 for index, data in enumerate(avatars)}
    resources["/hero.png"] = ("image/png", image_bytes(hero))
    resources["/avatar.png"] = ("image/png", image_bytes(Image.new("RGB", (64, 64), "#557799")))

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
    stop = asyncio.Event()
    lags = []

    async def heartbeat():
        while not stop.is_set():
            started = time.perf_counter()
            await asyncio.sleep(.01)
            lags.append(max(0, time.perf_counter() - started - .01))

    async def dynamic(index, iteration):
        kwargs = dict(avatar_url=f"{base}/avatar-{index}.gif",
                      player_name=f"回归测试 {iteration}", game_name="中文游戏测试",
                      action_text="开始玩", background_url=base + "/hero.png")
        started = time.perf_counter()
        data = await card.render_dynamic_steam_card(**kwargs)
        cold = time.perf_counter() - started
        assert data, "Dynamic render failed"
        # Collection immediately after rendering was a reliable old-code crash
        # trigger on Python 3.13.5 + uvloop 0.22.1.
        gc.collect()
        started = time.perf_counter()
        warm = await card.render_dynamic_steam_card(**kwargs)
        warm_seconds = time.perf_counter() - started
        assert warm == data, "Expected an identical cache hit"
        info = await asyncio.to_thread(gif_info, data)
        assert tuple(info["size"]) == (520, 144), info
        assert info["duration_ms"] == infos[index]["duration_ms"], (info, infos[index])
        if iteration == 0:
            await asyncio.to_thread((output_dir / f"real-avatar-{index}.gif").write_bytes, data)
        return dict(avatar=index, iteration=iteration, cold_seconds=round(cold, 4),
                    cache_seconds=round(warm_seconds, 4), **info)

    async def static(iteration):
        data = await card.render_steam_card(base + "/avatar.png", "静态回归测试",
                                           "中文游戏测试", "开始玩", base + "/hero.png")
        assert data, "Static render failed"
        gc.collect()

    ticker = asyncio.create_task(heartbeat())
    reports = []
    try:
        for iteration in range(iterations):
            results = await asyncio.gather(static(iteration),
                *(dynamic(index, iteration) for index in range(len(avatars))))
            reports.extend(results[1:])
        await asyncio.sleep(.02)
    finally:
        stop.set()
        await ticker
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        await asyncio.to_thread(thread.join, 2)
    report = dict(event_loop=type(asyncio.get_running_loop()).__module__,
                  source_avatars=infos, max_event_loop_lag_seconds=round(max(lags, default=0), 4),
                  renders=reports)
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    assert max(lags, default=0) < max_loop_lag, report["max_event_loop_lag_seconds"]


async def main(args, output_dir):
    smoke_dir = output_dir / "smoke"
    smoke_dir.mkdir()
    try:
        await check_rendering(smoke_dir, False)
        await check_stress(output_dir, args.iterations, args.avatar_url, args.max_loop_lag)
    finally:
        from nonebot_plugin_steam_game_status.rendering import shutdown_rendering

        await shutdown_rendering()


if __name__ == "__main__":
    # A regression must not leave huge/sensitive core files on the server.
    if resource is not None:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loop", choices=("asyncio", "uvloop"), default="asyncio")
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument("--avatar-url", action="append", default=[])
    parser.add_argument("--max-loop-lag", type=float, default=.5)
    args = parser.parse_args()
    assert args.iterations > 0
    output_dir = Path(tempfile.mkdtemp(prefix="steam-uvloop-regression-"))
    print("OUTPUT_DIR", output_dir, flush=True)
    if args.loop == "uvloop":
        assert importlib.util.find_spec("uvloop"), "uvloop is required for this mode"
        import uvloop

        uvloop.run(main(args, output_dir))
    else:
        asyncio.run(main(args, output_dir))
