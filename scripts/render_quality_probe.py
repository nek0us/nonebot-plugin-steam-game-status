"""Verify true high-density rendering, not just larger output dimensions.

Run from an isolated directory in an installed plugin environment:
    python -X faulthandler render_quality_probe.py --loop uvloop
"""

import argparse
import asyncio
import gc
import importlib.util
import io
import json
import tempfile
from pathlib import Path

import nonebot
from PIL import Image, ImageChops

try:
    import resource
except ImportError:
    resource = None


async def main(output_dir):
    nonebot.init(
        driver="~httpx", log_level="WARNING",
        localstore_data_dir=output_dir / "data", localstore_cache_dir=output_dir / "cache",
        localstore_config_dir=output_dir / "config", steam_dynamic_avatar_card=True,
    )
    assert nonebot.load_plugin("nonebot_plugin_steam_game_status")
    import nonebot_plugin_htmlkit
    from nonebot_plugin_steam_game_status.rendering import html_to_image, shutdown_rendering

    nonebot_plugin_htmlkit.init_fontconfig()
    html = '''<!doctype html><html><head><style>
        html,body{margin:0;padding:0;background:#000;color:#fff}
        .card{width:260px;height:72px;position:relative;overflow:hidden}
        .bar{position:absolute;left:20px;top:10px;width:1px;height:40px;background:#fff}
        .text{position:absolute;left:30px;top:10px;font:16px Arial,sans-serif;line-height:20px}
        </style></head><body><div class="card"><div class="bar"></div>
        <div class="text">猫尾小兔子<br>中文清晰度 ABC 123</div></div></body></html>'''
    try:
        low = await html_to_image(html, width=260, device_scale_factor=1)
        native = await html_to_image(html, width=260, device_scale_factor=2)
        gc.collect()
        with Image.open(io.BytesIO(low)) as image:
            assert image.size == (260, 72), image.size
            interpolated = image.convert("RGB").resize((520, 144), Image.Resampling.LANCZOS)
        with Image.open(io.BytesIO(native)) as image:
            assert image.size == (520, 144), image.size
            high = image.convert("RGB")
        # Keep diagnostic artifacts even when testing an older, blurry build.
        (output_dir / "native-2x.png").write_bytes(native)
        interpolated.save(output_dir / "old-interpolated-2x.png")
        edge = [high.getpixel((x, 50))[0] for x in range(38, 44)]
        reference_edge = [interpolated.getpixel((x, 50))[0] for x in range(38, 44)]
        assert edge == [0, 0, 255, 255, 0, 0], edge
        assert edge != reference_edge, (edge, reference_edge)
        assert ImageChops.difference(high, interpolated).getbbox(), "Still interpolating a low-resolution image"
        print(json.dumps({"output_dir": str(output_dir), "loop": type(asyncio.get_running_loop()).__module__,
                          "native_size": high.size, "native_edge": edge,
                          "old_interpolated_edge": reference_edge}, ensure_ascii=False), flush=True)
    finally:
        await shutdown_rendering()


if __name__ == "__main__":
    if resource is not None:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loop", choices=("asyncio", "uvloop"), default="asyncio")
    args = parser.parse_args()
    output_dir = Path(tempfile.mkdtemp(prefix="steam-native-quality-"))
    print("OUTPUT_DIR", output_dir, flush=True)
    if args.loop == "uvloop":
        assert importlib.util.find_spec("uvloop"), "uvloop must be installed for this mode"
        import uvloop

        uvloop.run(main(output_dir))
    else:
        asyncio.run(main(output_dir))
