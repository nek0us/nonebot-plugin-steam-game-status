from __future__ import annotations

import hashlib
import html
import io
import json
import base64
import asyncio
import time
import weakref
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode, urlparse


STEAM_CARD_ANIMATION_FRAME_COUNT = 12
STEAM_CARD_ANIMATION_FRAME_DURATION_MS = 120
STEAM_CARD_ANIMATION_CAPTURE_INTERVAL_MS = 80
STEAM_CARD_ANIMATION_CAPTURE_DURATION_MS = 4000
STEAM_CARD_OUTPUT_SCALE = 2
STEAM_CARD_HIGH_RESOLUTION_SCALE = 4
STEAM_CARD_VIEWPORT_WIDTH = 356
STEAM_CARD_VIEWPORT_HEIGHT = 88
STEAM_CARD_COMPACT_VIEWPORT_WIDTH = 260
STEAM_CARD_COMPACT_VIEWPORT_HEIGHT = 72
STEAM_CARD_WIDE_VIEWPORT_WIDTH = 406
STEAM_CARD_WIDE_VIEWPORT_HEIGHT = 88
STEAM_CARD_LONG_GAME_NAME_LENGTH = 16
STEAM_GAME_BACKGROUND_URL_TEMPLATE = "https://cdn.akamai.steamstatic.com/steam/apps/{appid}/library_hero.jpg"
STEAM_STORE_ITEM_ASSETS_BASE_URL = "https://shared.fastly.steamstatic.com/store_item_assets/"
_BACKGROUND_CACHE: dict[str, tuple[float, str]] = {}
_BACKGROUND_LAST_VALID: dict[str, str] = {}
_BACKGROUND_LOCKS: dict[str, asyncio.Lock] = {}
_BACKGROUND_SUCCESS_TTL = 24 * 60 * 60
_BACKGROUND_FAILURE_TTL = 5 * 60
_DYNAMIC_CPU_SEMAPHORES = weakref.WeakKeyDictionary()


def _release_dynamic_cpu_slot(task: asyncio.Task, semaphore: asyncio.Semaphore) -> None:
    if not task.cancelled():
        task.exception()
    semaphore.release()


async def _run_dynamic_cpu(func, *args):
    """Run Pillow work in a thread while retaining capacity through cancellation."""
    loop = asyncio.get_running_loop()
    semaphore = _DYNAMIC_CPU_SEMAPHORES.setdefault(loop, asyncio.Semaphore(2))
    await semaphore.acquire()
    task = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        result = await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(lambda completed: _release_dynamic_cpu_slot(completed, semaphore))
        raise
    except BaseException:
        semaphore.release()
        raise
    else:
        semaphore.release()
        return result


def get_steam_card_layout(game_name: str, *, dynamic: bool = False) -> tuple[str, int, int]:
    if dynamic:
        return "compact", STEAM_CARD_COMPACT_VIEWPORT_WIDTH, STEAM_CARD_COMPACT_VIEWPORT_HEIGHT
    if len(game_name) > STEAM_CARD_LONG_GAME_NAME_LENGTH:
        return "wide", STEAM_CARD_WIDE_VIEWPORT_WIDTH, STEAM_CARD_WIDE_VIEWPORT_HEIGHT
    return "", STEAM_CARD_VIEWPORT_WIDTH, STEAM_CARD_VIEWPORT_HEIGHT


def get_steam_card_output_scale() -> int:
    """Return the per-render output scale, retaining compatibility with older configs."""
    from .config import config_steam

    if getattr(config_steam, "steam_card_high_resolution", False):
        return STEAM_CARD_HIGH_RESOLUTION_SCALE
    return STEAM_CARD_OUTPUT_SCALE


def is_animated_image_url(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".gif")


def build_steam_game_background_url(appid: str) -> str:
    if not appid:
        return ""
    return STEAM_GAME_BACKGROUND_URL_TEMPLATE.format(appid=appid)


def _parse_store_item_background(payload: dict, appid: str) -> str:
    """Extract a library hero URL for the requested app from GetItems response."""
    if not isinstance(payload, dict):
        return ""
    response = payload.get("response", {})
    if not isinstance(response, dict):
        return ""
    items = response.get("store_items", [])
    if not isinstance(items, list):
        return ""
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = item.get("appid", item.get("id"))
        if str(item_id) != appid or item.get("success") not in (1, True, "1"):
            continue
        assets = item.get("assets")
        if not isinstance(assets, dict):
            continue
        filename = assets.get("library_hero") or assets.get("library_hero_2x")
        url_format = assets.get("asset_url_format")
        if (
            not isinstance(filename, str)
            or not filename
            or not isinstance(url_format, str)
            or not url_format
            or "${FILENAME}" not in url_format
        ):
            continue
        # Steam formats can contain either an explicit filename slot or a
        # relative asset path. Prefix only relative paths; preserve query tokens.
        url = url_format.replace("${FILENAME}", filename)
        if not urlparse(url).scheme:
            url = STEAM_STORE_ITEM_ASSETS_BASE_URL + url.lstrip("/")
        return url
    return ""


async def _fetch_steam_game_background_url(appid: str) -> str:
    from nonebot.internal.driver import Request
    from .config import get_steam_api_domain
    from .model import SafeResponse
    from .utils import http_client

    request_data = {
        "ids": [{"appid": int(appid)}],
        "context": {"language": "english", "country_code": "US"},
        "data_request": {"include_assets": True},
    }
    url = f"https://{get_steam_api_domain()}/IStoreBrowseService/GetItems/v1/?{urlencode({'input_json': json.dumps(request_data, separators=(',', ':'))})}"
    async with http_client() as client:
        response = SafeResponse(await client.request(Request("GET", url, timeout=5)))
    if response.status_code != 200:
        return ""
    content = response.content
    if not isinstance(content, (str, bytes)):
        return ""
    try:
        payload = json.loads(content)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        return ""
    return _parse_store_item_background(payload, appid)


async def resolve_steam_game_background_url(appid: str) -> str:
    """Resolve the current Steam hero asset, falling back to the legacy URL."""
    appid = str(appid).strip()
    if not appid.isdecimal() or int(appid) <= 0:
        return ""
    appid = str(int(appid))
    now = time.monotonic()
    cached = _BACKGROUND_CACHE.get(appid)
    if cached and cached[0] > now:
        return cached[1]

    lock = _BACKGROUND_LOCKS.setdefault(appid, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        cached = _BACKGROUND_CACHE.get(appid)
        if cached and cached[0] > now:
            return cached[1]
        try:
            resolved = await _fetch_steam_game_background_url(appid)
        except Exception:
            resolved = ""
        if resolved:
            _BACKGROUND_LAST_VALID[appid] = resolved
            result = resolved
            ttl = _BACKGROUND_SUCCESS_TTL
        else:
            result = _BACKGROUND_LAST_VALID.get(appid) or build_steam_game_background_url(appid)
            ttl = _BACKGROUND_FAILURE_TTL
        _BACKGROUND_CACHE[appid] = (time.monotonic() + ttl, result)
        return result


def _append_card_class(card_class: str, extra_class: str) -> str:
    return f"{card_class} {extra_class}".strip()


def build_steam_card_cache_key(
    *,
    avatar_url: str,
    player_name: str,
    action_text: str,
    game_name: str,
    template_digest: str,
    card_class: str = "",
    frame_count: int = STEAM_CARD_ANIMATION_FRAME_COUNT,
    frame_duration_ms: int = STEAM_CARD_ANIMATION_FRAME_DURATION_MS,
    capture_interval_ms: int = STEAM_CARD_ANIMATION_CAPTURE_INTERVAL_MS,
    capture_duration_ms: int = STEAM_CARD_ANIMATION_CAPTURE_DURATION_MS,
    preserve_avatar_timing: bool = False,
    max_avatar_frames: int = 120,
    background_url: str = "",
) -> str:
    cache_data = {
        "avatar_url": avatar_url,
        "player_name": player_name,
        "action_text": action_text,
        "game_name": game_name,
        "template_digest": template_digest,
        "card_class": card_class,
        "frame_count": frame_count,
        "frame_duration_ms": frame_duration_ms,
        "capture_interval_ms": capture_interval_ms,
        "capture_duration_ms": capture_duration_ms,
        "preserve_avatar_timing": preserve_avatar_timing,
        "max_avatar_frames": max_avatar_frames,
        "background_url": background_url,
    }
    cache_json = json.dumps(cache_data, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(cache_json.encode("utf8")).hexdigest()


def render_steam_card_template(
    *,
    template_html: str,
    avatar_url: str,
    player_name: str,
    action_text: str,
    game_name: str,
    card_class: str = "",
    background_url: str = "",
) -> str:
    background_style = ""
    if background_url:
        background_style = f"background-image: url('{html.escape(background_url, quote=True)}');"

    return (
        template_html
        .replace("{{ card_class }}", html.escape(card_class))
        .replace("{{ background_style }}", background_style)
        .replace("{{ avatar_url }}", html.escape(avatar_url, quote=True))
        .replace("{{ player_name }}", html.escape(player_name))
        .replace("{{ action_text }}", html.escape(action_text))
        .replace("{{ game_name }}", html.escape(game_name))
    )


async def render_steam_card(
    avatar_url: str,
    player_name: str,
    game_name: str,
    action_text: str,
    background_url: str = "",
    avatar_grayscale: bool = False,
    background_grayscale: bool = False,
    stopped: bool = False,
) -> Optional[bytes]:
    from nonebot.log import logger
    from .rendering import template_to_image
    from .config import config_steam

    try:
        output_scale = get_steam_card_output_scale()
        avatar_url = await _prepare_avatar_data_url(avatar_url, grayscale=avatar_grayscale)
        from .cache import get_cached_image_url
        if background_url:
            background_url = await get_cached_image_url(
                background_url, grayscale=background_grayscale
            )
        template_path = str(Path(__file__).parent / "templates")

        if not (Path(__file__).parent / "templates" / "steam_card.html").exists():
            logger.warning("Steam卡片模板文件 steam_card.html 不存在，跳过渲染")
            return None

        card_class, viewport_width, viewport_height = get_steam_card_layout(game_name)
        if config_steam.steam_card_watermark:
            card_class = _append_card_class(card_class, "show-watermark")
        if background_url:
            card_class = _append_card_class(card_class, "game-bg")
            if background_grayscale:
                card_class = _append_card_class(card_class, "grayscale-background")
        if stopped:
            card_class = _append_card_class(card_class, "stopped")
        if avatar_grayscale:
            card_class = _append_card_class(card_class, "grayscale-avatar")
        background_style = await _prepare_background_style(
            background_url,
            viewport_width * output_scale,
            viewport_height * output_scale,
            background_grayscale,
        )
        pic_data = await template_to_image(
            template_path=template_path,
            template_name="steam_card.html",
            templates={
                "card_class": card_class,
                "avatar_url": avatar_url,
                "player_name": player_name,
                "action_text": action_text,
                "game_name": game_name,
                "background_style": background_style,
            },
            width=viewport_width,
            device_scale_factor=output_scale,
        )
        return pic_data
    except Exception as e:
        logger.error(f"渲染 Steam 卡片失败: {e}")
        return None


def _placeholder_avatar_data_url(grayscale: bool = False) -> str:
    from PIL import Image as PILImage, ImageDraw, ImageOps
    image = PILImage.new("RGB", (64, 64), "#303943")
    draw = ImageDraw.Draw(image)
    draw.ellipse((20, 9, 44, 33), fill="#8b969f")
    draw.ellipse((10, 35, 54, 77), fill="#8b969f")
    if grayscale:
        image = ImageOps.grayscale(image).convert("RGB")
    return _image_to_png_data_url(image)


async def _prepare_avatar_data_url(
    avatar_url: str, *, grayscale: bool = False, circular: bool = False,
    size: int = 64,
) -> str:
    from .cache import get_cached_image_url
    from .rendering import fetch_image_bytes
    from PIL import Image as PILImage, ImageOps
    try:
        cached_url = await get_cached_image_url(avatar_url, grayscale=grayscale)
        raw = await fetch_image_bytes(cached_url)
        if raw:
            image = PILImage.open(io.BytesIO(raw)).convert("RGBA")
            if grayscale:
                image = ImageOps.grayscale(image).convert("RGBA")
            if circular:
                image = _apply_circular_avatar_mask(image, size=size)
            return _image_to_png_data_url(image)
    except Exception:
        pass
    image = PILImage.open(io.BytesIO(base64.b64decode(_placeholder_avatar_data_url(grayscale).split(",", 1)[1]))).convert("RGBA")
    if circular:
        image = _apply_circular_avatar_mask(image, size=size)
    return _image_to_png_data_url(image)


def _apply_circular_avatar_mask(image: PILImage.Image, *, size: int = 64) -> PILImage.Image:
    from PIL import Image as PILImage, ImageDraw, ImageOps
    image = ImageOps.fit(image.convert("RGBA"), (size, size))
    circle = PILImage.new("L", image.size, 0)
    ImageDraw.Draw(circle).ellipse((0, 0, size - 1, size - 1), fill=255)
    alpha = image.getchannel("A")
    image.putalpha(PILImage.frombytes("L", image.size, bytes(
        round(a * b / 255) for a, b in zip(alpha.tobytes(), circle.tobytes())
    )))
    return image


async def _prepare_background_style(
    background_url: str, width: int, height: int, grayscale: bool = False
) -> str:
    """Download and precompose the hero image; CSS filter/background support varies by backend."""
    if not background_url:
        return ""
    from .rendering import fetch_image_bytes
    try:
        raw = await fetch_image_bytes(background_url)
        if not raw:
            return ""
        return await _run_dynamic_cpu(_background_image_data_uri, raw, width, height, grayscale)
    except Exception:
        from nonebot.log import logger
        logger.debug("Steam 卡片背景预处理失败，使用纯底色")
        return ""


def _background_image_data_uri(raw: bytes, width: int, height: int, grayscale: bool) -> str:
    from PIL import Image as PILImage, ImageOps
    image = PILImage.open(io.BytesIO(raw)).convert("RGBA")
    image = ImageOps.fit(image, (width, height), centering=(1.0, 0.5))
    alpha_strip = PILImage.new("L", (width, 1))
    values = []
    for x in range(width):
        t = x / max(1, width - 1)
        if t < .42:
            alpha = round(240 + (204 - 240) * t / .42)
        elif t < .78:
            alpha = round(204 + (87 - 204) * (t - .42) / .36)
        else:
            alpha = round(87 + (20 - 87) * (t - .78) / .22)
        values.append(alpha)
    alpha_strip.putdata(values)
    overlay = PILImage.new("RGBA", (width, height), (23, 26, 33, 255))
    overlay.putalpha(alpha_strip.resize((width, height), PILImage.Resampling.NEAREST))
    image = PILImage.alpha_composite(image, overlay)
    if grayscale:
        image = ImageOps.grayscale(image).convert("RGBA")
    return f"background-image: url('{_image_to_png_data_url(image)}');"


def _image_to_png_data_url(image: PILImage.Image) -> str:
    output = io.BytesIO()
    image.save(output, format="PNG")
    encoded = base64.b64encode(output.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _limit_avatar_gif_frames(
    frames: list[tuple[PILImage.Image, int]],
    max_frames: int,
) -> list[tuple[PILImage.Image, int]]:
    if max_frames <= 0 or len(frames) <= max_frames:
        return frames

    limited_frames = []
    for index in range(max_frames):
        start = round(index * len(frames) / max_frames)
        end = round((index + 1) * len(frames) / max_frames)
        if end <= start:
            end = start + 1
        duration = sum(frame_duration for _, frame_duration in frames[start:end])
        limited_frames.append((frames[start][0], duration))
    return limited_frames


async def _download_avatar_gif_frames(avatar_url: str) -> Optional[list[tuple[PILImage.Image, int]]]:
    from nonebot.internal.driver import Request
    from nonebot.log import logger
    from .config import config_steam
    from .model import SafeResponse
    from .utils import http_client

    download_started = time.perf_counter()
    try:
        async with http_client() as client:
            res = SafeResponse(await client.request(Request("GET", avatar_url, timeout=30)))
    except Exception as e:
        logger.debug(f"Steam 动态头像 GIF 下载异常，跳过保留原时序模式：{e.args}")
        return None

    if res.status_code != 200 or not isinstance(res.content, bytes):
        logger.debug(f"Steam 动态头像 GIF 下载失败，状态码:{res.status_code}")
        return None
    logger.debug(
        f"Steam 动态头像下载完成: {(time.perf_counter() - download_started) * 1000:.1f}ms, "
        f"bytes={len(res.content)}"
    )

    decode_started = time.perf_counter()
    try:
        frames = await _run_dynamic_cpu(
            _decode_avatar_gif_frames, res.content,
            config_steam.steam_dynamic_card_max_avatar_frames,
        )
    except Exception as e:
        logger.debug(f"Steam 动态头像 GIF 解码失败，跳过保留原时序模式：{e.args}")
        return None
    logger.debug(
        f"Steam 动态头像解码完成: {(time.perf_counter() - decode_started) * 1000:.1f}ms, "
        f"frames={len(frames or [])}"
    )
    return frames


def _decode_avatar_gif_frames(
    content: bytes, max_frames: int
) -> Optional[list[tuple[PILImage.Image, int]]]:
    from PIL import Image as PILImage, ImageSequence
    avatar_gif = PILImage.open(io.BytesIO(content))
    if not getattr(avatar_gif, "is_animated", False):
        return None
    frames = []
    for frame in ImageSequence.Iterator(avatar_gif):
        duration = int(frame.info.get("duration") or 100)
        frames.append((frame.copy().convert("RGBA"), max(20, duration)))
    if not frames:
        return None
    return _limit_avatar_gif_frames(frames, max_frames)


def _sample_avatar_gif_frames(
    avatar_frames: list[tuple[PILImage.Image, int]],
    frame_count: int,
    capture_interval_ms: int,
    frame_duration_ms: int,
) -> list[tuple[PILImage.Image, int]]:
    cycle = sum(duration for _, duration in avatar_frames)
    sampled = []
    for index in range(frame_count):
        timestamp = (index * capture_interval_ms) % max(1, cycle)
        elapsed = 0
        chosen = avatar_frames[-1][0]
        for source_frame, duration in avatar_frames:
            elapsed += duration
            if timestamp < elapsed:
                chosen = source_frame
                break
        sampled.append((chosen.copy(), frame_duration_ms))
    return sampled


def _compose_dynamic_gif(
    base_bytes: bytes,
    avatar_frames: list[tuple[PILImage.Image, int]],
    card_class: str,
    output_scale: int = STEAM_CARD_OUTPUT_SCALE,
) -> bytes:
    from PIL import Image as PILImage, ImageOps, ImageDraw, ImageChops
    base = PILImage.open(io.BytesIO(base_bytes)).convert("RGBA")
    scale = output_scale
    x, y, width, height = 10 * scale, 10 * scale, 52 * scale, 52 * scale
    rounded_mask = PILImage.new("L", (width, height), 0)
    ImageDraw.Draw(rounded_mask).rounded_rectangle(
        (0, 0, width - 1, height - 1), radius=4 * scale, fill=255
    )
    grayscale_avatar = "grayscale-avatar" in card_class.split()
    border_color = "#66c0f4" if "stopped" in card_class.split() else "#90ba3c"
    frames = []
    for avatar_frame, _ in avatar_frames:
        avatar = ImageOps.fit(avatar_frame.convert("RGBA"), (width, height))
        if grayscale_avatar:
            avatar = ImageOps.grayscale(avatar).convert("RGBA")
        mask = ImageChops.multiply(avatar.getchannel("A"), rounded_mask)
        frame = base.copy()
        frame.paste(avatar, (x, y), mask)
        ImageDraw.Draw(frame).rounded_rectangle(
            (x - 3 * scale, y - 3 * scale,
             x + width + 3 * scale - 1, y + height + 3 * scale - 1),
            radius=6 * scale, outline=border_color, width=3 * scale,
        )
        frames.append(frame)
    output = io.BytesIO()
    frames[0].save(
        output, format="GIF", save_all=True, append_images=frames[1:],
        duration=[duration for _, duration in avatar_frames], loop=0, disposal=2,
    )
    return output.getvalue()


def _read_dynamic_cache(cache_file: Path) -> Optional[bytes]:
    if not cache_file.exists():
        return None
    cache_file.touch()
    return cache_file.read_bytes()


def _write_dynamic_cache(cache_file: Path, gif_data: bytes) -> None:
    import os
    import tempfile
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=cache_file.parent,
            prefix=f".{cache_file.name}.", suffix=".tmp", delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(gif_data)
            temporary_file.flush()
        os.replace(temporary_path, cache_file)
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


async def _render_dynamic_steam_card_with_avatar_frames(
    *,
    template_html: str,
    avatar_frames: list[tuple[PILImage.Image, int]],
    player_name: str,
    game_name: str,
    action_text: str,
    card_class: str,
    viewport_width: int,
    viewport_height: int,
    background_url: str,
    timeout_ms: int,
    output_scale: int = STEAM_CARD_OUTPUT_SCALE,
) -> Optional[bytes]:
    from PIL import Image as PILImage
    from .rendering import template_to_image
    from .cache import get_cached_image_url
    from nonebot.log import logger
    started = time.perf_counter()
    template_path = Path(__file__).parent / "templates"
    transparent_avatar = PILImage.new("RGBA", (64, 64), (0, 0, 0, 0))
    avatar_url = _image_to_png_data_url(transparent_avatar)
    grayscale_background = "grayscale-background" in card_class.split()
    if background_url:
        background_url = await get_cached_image_url(background_url, grayscale=grayscale_background)
    background_style = await _prepare_background_style(
        background_url,
        viewport_width * output_scale,
        viewport_height * output_scale,
        grayscale_background,
    )
    base_started = time.perf_counter()
    base_bytes = await template_to_image(
        template_path=str(template_path), template_name="steam_card.html",
        templates={"card_class": card_class, "avatar_url": avatar_url,
                   "player_name": player_name, "action_text": action_text,
                   "game_name": game_name, "background_style": background_style},
        width=viewport_width, device_scale_factor=output_scale, timeout_ms=timeout_ms,
    )
    base_ms = (time.perf_counter() - base_started) * 1000
    compose_started = time.perf_counter()
    gif_data = await _run_dynamic_cpu(
        _compose_dynamic_gif, base_bytes, avatar_frames, card_class, output_scale
    )
    compose_ms = (time.perf_counter() - compose_started) * 1000
    logger.debug(
        f"Steam 动态卡片渲染分段: base={base_ms:.1f}ms "
        f"compose+encode={compose_ms:.1f}ms frames={len(avatar_frames)} "
        f"bytes={len(gif_data)} total={(time.perf_counter() - started) * 1000:.1f}ms"
    )
    return gif_data


async def render_dynamic_steam_card(
    avatar_url: str,
    player_name: str,
    game_name: str,
    action_text: str,
    background_url: str = "",
    avatar_grayscale: bool = False,
    background_grayscale: bool = False,
    stopped: bool = False,
) -> Optional[bytes]:
    from nonebot.log import logger

    render_started = time.perf_counter()
    from .config import config_steam
    from .source import dynamic_card_cache_dir

    if not config_steam.steam_dynamic_avatar_card or not is_animated_image_url(avatar_url):
        return None

    try:
        output_scale = get_steam_card_output_scale()
        template_path = Path(__file__).parent / "templates"
        template_file = template_path / "steam_card.html"
        if not template_file.exists():
            logger.warning("Steam卡片模板文件 steam_card.html 不存在，跳过动态渲染")
            return None

        template_html = template_file.read_text("utf8")
        template_digest = f"htmlkit-native-{output_scale}x-v2:" + hashlib.sha256(template_html.encode("utf8")).hexdigest()
        card_class, viewport_width, viewport_height = get_steam_card_layout(game_name, dynamic=True)
        if config_steam.steam_card_watermark:
            card_class = _append_card_class(card_class, "show-watermark")
        if background_url:
            card_class = _append_card_class(card_class, "game-bg")
            if background_grayscale:
                card_class = _append_card_class(card_class, "grayscale-background")
        if stopped:
            card_class = _append_card_class(card_class, "stopped")
        if avatar_grayscale:
            card_class = _append_card_class(card_class, "grayscale-avatar")
        if config_steam.steam_dynamic_card_capture_duration_ms > 0:
            frame_count = max(
                config_steam.steam_dynamic_card_frame_count,
                (
                    config_steam.steam_dynamic_card_capture_duration_ms
                    + config_steam.steam_dynamic_card_capture_interval_ms
                    - 1
                )
                // config_steam.steam_dynamic_card_capture_interval_ms,
            )
            frame_duration_ms = max(
                20,
                round(config_steam.steam_dynamic_card_capture_duration_ms / frame_count),
            )
            capture_interval_ms = frame_duration_ms
        else:
            frame_count = config_steam.steam_dynamic_card_frame_count
            frame_duration_ms = config_steam.steam_dynamic_card_frame_duration_ms
            capture_interval_ms = config_steam.steam_dynamic_card_capture_interval_ms
        preserve_avatar_timing = config_steam.steam_dynamic_card_preserve_avatar_gif_timing
        cache_key = build_steam_card_cache_key(
            avatar_url=avatar_url,
            player_name=player_name,
            action_text=action_text,
            game_name=game_name,
            template_digest=template_digest,
            card_class=card_class,
            frame_count=frame_count,
            frame_duration_ms=frame_duration_ms,
            capture_interval_ms=capture_interval_ms,
            capture_duration_ms=config_steam.steam_dynamic_card_capture_duration_ms,
            preserve_avatar_timing=preserve_avatar_timing,
            max_avatar_frames=config_steam.steam_dynamic_card_max_avatar_frames,
            background_url=background_url,
        )
        cache_file = dynamic_card_cache_dir / f"{cache_key}.gif"
        if config_steam.steam_dynamic_card_cache:
            cached_data = await _run_dynamic_cpu(_read_dynamic_cache, cache_file)
        else:
            cached_data = None
        if cached_data is not None:
            logger.debug(
                f"Steam 动态卡片缓存命中: key={cache_key} "
                f"read={(time.perf_counter() - render_started) * 1000:.1f}ms "
                f"bytes={len(cached_data)}"
            )
            return cached_data

        avatar_frames = await _download_avatar_gif_frames(avatar_url)
        if not avatar_frames:
            logger.debug("Steam 动态头像下载/解码失败，回退静态卡片")
            return None
        if not preserve_avatar_timing:
            avatar_frames = await _run_dynamic_cpu(
                _sample_avatar_gif_frames, avatar_frames, frame_count,
                capture_interval_ms, frame_duration_ms,
            )
        gif_data = await _render_dynamic_steam_card_with_avatar_frames(
            template_html=template_html, avatar_frames=avatar_frames,
            player_name=player_name, game_name=game_name, action_text=action_text,
            card_class=card_class, viewport_width=viewport_width,
            viewport_height=viewport_height, background_url=background_url,
            timeout_ms=config_steam.steam_dynamic_card_timeout_ms,
            output_scale=output_scale,
        )
        if gif_data and config_steam.steam_dynamic_card_cache:
            await _run_dynamic_cpu(_write_dynamic_cache, cache_file, gif_data)
            logger.debug(f"Steam 动态卡片缓存写入: {cache_key}")
        logger.debug(
            f"Steam 动态卡片总耗时: {(time.perf_counter() - render_started) * 1000:.1f}ms "
            f"frames={len(avatar_frames)} bytes={len(gif_data or b'')}"
        )
        return gif_data
    except Exception as e:
        logger.error(f"渲染 Steam 动态卡片失败: {e}")
        return None


async def render_bind_card(avatar_url: str, player_name: str, steam_id: str) -> Optional[bytes]:
    from nonebot.log import logger
    from .rendering import template_to_image
    output_scale = get_steam_card_output_scale()

    try:
        avatar_url = await _prepare_avatar_data_url(
            avatar_url, circular=True, size=120 * output_scale
        )
        template_path = str(Path(__file__).parent / "templates")

        if not (Path(__file__).parent / "templates" / "steam_bind_card.html").exists():
            logger.warning("Steam绑定模板文件 steam_bind_card.html 不存在，跳过渲染")
            return None

        pic_data = await template_to_image(
            template_path=template_path,
            template_name="steam_bind_card.html",
            templates={
                "avatar_url": avatar_url,
                "player_name": player_name,
                "steam_id": steam_id,
            },
            width=342,
            device_scale_factor=output_scale,
        )
        return pic_data
    except Exception as e:
        logger.error(f"渲染 Steam 绑定卡片失败: {e}")
        return None


async def render_help_card() -> Optional[bytes]:
    from nonebot.log import logger
    from .rendering import template_to_image
    output_scale = get_steam_card_output_scale()

    try:
        template_path = str(Path(__file__).parent / "templates")

        if not (Path(__file__).parent / "templates" / "steam_help_card.html").exists():
            logger.warning("Steam帮助模板文件 steam_help_card.html 不存在，跳过渲染")
            return None

        return await template_to_image(
            template_path=template_path,
            template_name="steam_help_card.html",
            templates={},
            width=760,
            device_scale_factor=output_scale,
        )
    except Exception as e:
        logger.error(f"渲染 Steam 帮助卡片失败: {e}")
        return None
