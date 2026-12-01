from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import io
import json
import math
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import quote, urlencode, unquote, urlsplit


PLAYTIME_API_BASE = "https://playtime-panorama.superserio.us/api/playtime/"
STEAM_HEADER_BASE = "https://cdn.akamai.steamstatic.com/steam/apps/{appid}/header.jpg"
STEAM_ITEM_ASSETS_BASE = "https://shared.fastly.steamstatic.com/store_item_assets/"
WALL_WIDTH = 1200
WALL_HEIGHT = 800
WALL_CONTENT_TOP = 120
WALL_CONTENT_HEIGHT = 630
MAX_WALL_GAMES = 60


class SteamPlaytimeUnavailableError(Exception):
    """Steam playtime data is missing or its public source is unavailable."""


@dataclass(frozen=True)
class PlaytimeGame:
    appid: int
    name: str
    minutes: float


def normalize_identifier(identifier: str) -> str:
    """Normalize a SteamID, vanity id, or Steam Community profile URL."""
    value = str(identifier).strip()
    if not value:
        raise SteamPlaytimeUnavailableError("请提供 SteamID 或 Steam 社区个人资料链接")

    if value.lower().startswith(("http://", "https://")):
        parsed = urlsplit(value)
        if parsed.hostname not in {"steamcommunity.com", "www.steamcommunity.com"}:
            raise SteamPlaytimeUnavailableError("仅支持 steamcommunity.com 的个人资料链接")
        parts = [unquote(part) for part in parsed.path.split("/") if part]
        if len(parts) != 2 or parts[0] not in {"id", "profiles"} or not parts[1]:
            raise SteamPlaytimeUnavailableError("Steam 个人资料链接格式无效")
        if parts[0] == "profiles" and not parts[1].isdecimal():
            raise SteamPlaytimeUnavailableError("SteamID64 格式无效")
        value = parts[1]

    if any(ord(char) < 32 for char in value):
        raise SteamPlaytimeUnavailableError("SteamID 格式无效")
    return value


def parse_playtime_games(payload: Any) -> list[PlaytimeGame]:
    if not isinstance(payload, dict) or not isinstance(payload.get("games"), list):
        raise SteamPlaytimeUnavailableError("拼图服务返回的数据格式无效")

    unique: dict[int, PlaytimeGame] = {}
    for item in payload["games"]:
        if not isinstance(item, dict):
            continue
        try:
            raw_appid = item.get("appid")
            if isinstance(raw_appid, bool):
                continue
            appid = int(raw_appid)
            if appid <= 0 or str(appid) != str(raw_appid).strip():
                continue
            raw_minutes = item.get("playtime_forever")
            if isinstance(raw_minutes, bool):
                continue
            minutes = float(raw_minutes)
            if not math.isfinite(minutes) or minutes <= 0:
                continue
        except (TypeError, ValueError, OverflowError):
            continue

        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            name = str(appid)
        game = PlaytimeGame(appid=appid, name=name.strip(), minutes=minutes)
        previous = unique.get(appid)
        if previous is None or game.minutes > previous.minutes:
            unique[appid] = game

    games = sorted(unique.values(), key=lambda game: (-game.minutes, game.appid))
    if not games:
        raise SteamPlaytimeUnavailableError("没有可展示的 Steam 游戏时长数据")
    return games


def layout_treemap(
    games: list[PlaytimeGame],
    width: int,
    height: int,
    *,
    x: int = 0,
    y: int = 0,
) -> list[tuple[int, int, int, int]]:
    """Return non-overlapping weighted rectangles using balanced recursive splits."""
    if width <= 0 or height <= 0:
        raise ValueError("treemap dimensions must be positive")
    if not games:
        return []

    if width * height < len(games):
        raise ValueError("treemap area must contain at least one pixel per game")

    weights = [math.sqrt(game.minutes) for game in games]
    rectangles: list[Optional[tuple[int, int, int, int]]] = [None] * len(games)

    def split_group(start: int, end: int, left: int, top: int, box_width: int, box_height: int) -> None:
        count = end - start
        if count == 1:
            rectangles[start] = (left, top, box_width, box_height)
            return
        if box_width * box_height < count:
            raise ValueError("treemap split produced insufficient area")

        total_weight = sum(weights[start:end])
        prefix_weights = []
        running = 0.0
        for index in range(start, end - 1):
            running += weights[index]
            prefix_weights.append(running)

        orientations = ["x", "y"] if box_width >= box_height else ["y", "x"]
        split_options = []
        for orientation in orientations:
            axis_length = box_width if orientation == "x" else box_height
            cross_length = box_height if orientation == "x" else box_width
            feasible = []
            for offset in range(1, count):
                first_min = max(1, math.ceil(offset / cross_length))
                second_count = count - offset
                second_min = max(1, math.ceil(second_count / cross_length))
                if first_min + second_min <= axis_length:
                    weight_fraction = prefix_weights[offset - 1] / total_weight if total_weight else offset / count
                    target_cut = round(axis_length * weight_fraction)
                    cut = max(first_min, min(target_cut, axis_length - second_min))
                    imbalance = abs(prefix_weights[offset - 1] * 2 - total_weight)
                    feasible.append((imbalance, offset, cut))
            if feasible:
                _, offset, cut = min(feasible)
                split_options.append((orientation, offset, cut))
                break
        if not split_options:
            raise ValueError("unable to partition treemap into positive rectangles")

        orientation, offset, cut = split_options[0]
        middle = start + offset
        if orientation == "x":
            split_group(start, middle, left, top, cut, box_height)
            split_group(middle, end, left + cut, top, box_width - cut, box_height)
        else:
            split_group(start, middle, left, top, box_width, cut)
            split_group(middle, end, left, top + cut, box_width, box_height - cut)

    split_group(0, len(games), x, y, width, height)
    return [rect for rect in rectangles if rect is not None]


def _raise_http_status(status_code: int) -> None:
    if status_code in {420, 429}:
        raise SteamPlaytimeUnavailableError("拼图服务请求过于频繁，请稍后再试")
    if status_code == 403:
        raise SteamPlaytimeUnavailableError("Steam 游戏时长数据不可见，请检查个人资料隐私设置")
    if status_code in {400, 404}:
        raise SteamPlaytimeUnavailableError("未找到对应的 Steam 用户或游戏时长数据")
    raise SteamPlaytimeUnavailableError(f"拼图服务暂时不可用（HTTP {status_code}）")


async def _fetch_playtime_payload(identifier: str, timeout_ms: int) -> dict:
    from nonebot.internal.driver import Request
    from .model import SafeResponse
    from .utils import http_client

    url = PLAYTIME_API_BASE + quote(identifier, safe="")
    try:
        async with http_client() as client:
            response = SafeResponse(
                await client.request(Request("GET", url, timeout=max(0.1, timeout_ms / 1000)))
            )
    except asyncio.TimeoutError as error:
        raise SteamPlaytimeUnavailableError("获取 Steam 游戏时长数据超时，请稍后再试") from error
    except Exception as error:
        raise SteamPlaytimeUnavailableError("连接 Steam 游戏时长数据源失败，请检查网络或代理") from error

    if response.status_code != 200:
        _raise_http_status(response.status_code)
    try:
        payload = response.json()
    except Exception as error:
        raise SteamPlaytimeUnavailableError("拼图服务返回了无效数据") from error
    if not isinstance(payload, dict):
        raise SteamPlaytimeUnavailableError("拼图服务返回的数据格式无效")
    return payload


def _legacy_header_url(appid: int) -> str:
    return STEAM_HEADER_BASE.format(appid=appid)


def _asset_header_url(assets: Any) -> Optional[str]:
    if not isinstance(assets, dict):
        return None
    header = assets.get("header")
    url_format = assets.get("asset_url_format")
    if not isinstance(header, str) or not header:
        return None
    if not isinstance(url_format, str) or "${FILENAME}" not in url_format:
        return None
    url = url_format.replace("${FILENAME}", header)
    if not urlsplit(url).scheme:
        url = STEAM_ITEM_ASSETS_BASE + url.lstrip("/")
    return url


async def _fetch_asset_header_urls(appids: list[int], timeout: float = 2.0) -> dict[int, str]:
    if not appids:
        return {}
    from nonebot.internal.driver import Request
    from .config import get_steam_api_domain
    from .model import SafeResponse
    from .utils import http_client

    query = {
        "ids": [{"appid": appid} for appid in appids],
        "context": {"language": "english", "country_code": "US"},
        "data_request": {"include_assets": True},
    }
    url = (
        f"https://{get_steam_api_domain()}/IStoreBrowseService/GetItems/v1/?"
        + urlencode({"input_json": json.dumps(query, separators=(",", ":"))})
    )
    try:
        async with http_client() as client:
            response = SafeResponse(await client.request(Request("GET", url, timeout=timeout)))
        if response.status_code != 200:
            return {}
        payload = response.json()
    except Exception:
        return {}

    items = payload.get("response", {}).get("store_items", []) if isinstance(payload, dict) else []
    found: dict[int, str] = {}
    if not isinstance(items, list):
        return found
    wanted = set(appids)
    for item in items:
        if not isinstance(item, dict) or item.get("success") not in (1, True, "1"):
            continue
        try:
            appid = int(item.get("appid", item.get("id")))
        except (TypeError, ValueError):
            continue
        if appid not in wanted:
            continue
        asset_url = _asset_header_url(item.get("assets"))
        if asset_url:
            found[appid] = asset_url
    return found


async def _resolve_cover_urls(games: list[PlaytimeGame], timeout: float = 2.0) -> dict[int, str]:
    appids = [game.appid for game in games]
    try:
        metadata = await asyncio.wait_for(_fetch_asset_header_urls(appids, timeout=timeout), timeout=timeout)
    except Exception:
        metadata = {}
    return {appid: metadata.get(appid) or _legacy_header_url(appid) for appid in appids}


async def _download_covers(
    games: list[PlaytimeGame],
    cover_urls: dict[int, str],
    timeout: float,
) -> dict[int, bytes]:
    from .rendering import fetch_image_bytes

    semaphore = asyncio.Semaphore(6)
    results: dict[int, bytes] = {}

    async def fetch_one(game: PlaytimeGame) -> None:
        async with semaphore:
            image = await fetch_image_bytes(cover_urls[game.appid])
        if image:
            results[game.appid] = image

    tasks = [asyncio.create_task(fetch_one(game)) for game in games]
    try:
        _, pending = await asyncio.wait(tasks, timeout=timeout)
    except asyncio.CancelledError:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    if pending:
        for task in pending:
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    return results


def _image_to_cover_canvas(
    games: list[PlaytimeGame],
    covers: dict[int, bytes],
    *,
    width: int = WALL_WIDTH,
    height: int = WALL_CONTENT_HEIGHT,
) -> bytes:
    from PIL import Image, ImageDraw, ImageOps

    canvas = Image.new("RGB", (width, height), (23, 26, 33))
    draw = ImageDraw.Draw(canvas)
    palette = [(48, 77, 100), (53, 82, 68), (92, 70, 59), (66, 66, 95), (82, 75, 57)]
    rectangles = layout_treemap(games, width, height)
    for index, (game, rect) in enumerate(zip(games, rectangles)):
        x, y, tile_width, tile_height = rect
        if tile_width <= 0 or tile_height <= 0:
            continue
        image_bytes = covers.get(game.appid)
        tile = None
        if image_bytes:
            try:
                with Image.open(io.BytesIO(image_bytes)) as source:
                    source.load()
                    tile = ImageOps.fit(
                        source.convert("RGB"),
                        (tile_width, tile_height),
                        method=Image.Resampling.LANCZOS,
                    )
            except Exception:
                tile = None
        if tile is None:
            color = palette[(game.appid + index) % len(palette)]
            tile = Image.new("RGB", (tile_width, tile_height), color)
            tile_draw = ImageDraw.Draw(tile)
            tile_draw.rectangle((0, 0, tile_width - 1, tile_height - 1), outline=(105, 124, 143), width=1)

        # A dark translucent mask keeps HTMLKit text legible without requiring
        # platform-specific fonts or Pillow text rendering.
        overlay = Image.new("RGBA", (tile_width, tile_height), (7, 11, 18, 116))
        canvas.paste(Image.alpha_composite(tile.convert("RGBA"), overlay).convert("RGB"), (x, y))
        draw.rectangle((x, y, x + tile_width - 1, y + tile_height - 1), outline=(37, 46, 58), width=2)

    output = io.BytesIO()
    canvas.save(output, format="PNG")
    return output.getvalue()


def build_wall_html(
    identifier: str,
    games: list[PlaytimeGame],
    all_games: list[PlaytimeGame],
    cover_canvas: bytes,
) -> str:
    displayed_games = games[:MAX_WALL_GAMES]
    rectangles = layout_treemap(displayed_games, WALL_WIDTH, WALL_CONTENT_HEIGHT)
    total_minutes = sum(game.minutes for game in all_games)
    total_hours = total_minutes / 60
    hours_text = f"{total_hours:,.1f} 小时"
    shown_text = f"展示 {len(displayed_games)} / 有游玩记录 {len(all_games)} 款"
    image_data = base64.b64encode(cover_canvas).decode("ascii")

    labels = []
    for game, (x, y, width, height) in zip(displayed_games, rectangles):
        hours = f"{game.minutes / 60:,.1f}h"
        name_html = ""
        if width >= 115 and height >= 44:
            name_html = (
                f'<div style="font-size:15px;font-weight:700;line-height:1.2;white-space:nowrap;'
                f'overflow:hidden;text-overflow:ellipsis">{html.escape(game.name)}</div>'
            )
        font_size = 13 if width >= 45 and height >= 28 else 10
        labels.append(
            f'<div style="position:absolute;left:{x + 5}px;top:{y + 4}px;max-width:{max(1, width - 10)}px;'
            f'color:#fff;font-family:Arial,sans-serif;font-size:{font_size}px;line-height:1.25;'
            f'overflow:hidden;white-space:nowrap">{name_html}'
            f'<div style="font-weight:600">{hours}</div></div>'
        )

    labels_html = "".join(labels)
    return (
        '<!doctype html><html><head><meta charset="utf-8"><style>'
        'html,body{margin:0;padding:0;background:#171a21;color:#fff;font-family:Arial,sans-serif}'
        '</style></head><body>'
        f'<div style="position:relative;width:{WALL_WIDTH}px;height:{WALL_HEIGHT}px;overflow:hidden;background:#171a21">'
        '<div style="position:absolute;left:28px;top:22px;font-size:28px;font-weight:700">Steam 游戏时长</div>'
        f'<div style="position:absolute;right:28px;top:29px;font-size:16px">{html.escape(identifier)}</div>'
        f'<div style="position:absolute;left:28px;top:68px;font-size:15px;color:#d7e2ed">总时长 {hours_text}　·　{shown_text}</div>'
        f'<div style="position:absolute;left:0;top:{WALL_CONTENT_TOP}px;width:{WALL_WIDTH}px;height:{WALL_CONTENT_HEIGHT}px;'
        f'background-color:#171a21;background-image:url(data:image/png;base64,{image_data});'
        'background-size:100% 100%;background-repeat:no-repeat;overflow:hidden">'
        + labels_html
        + '</div>'
        f'<div style="position:absolute;left:28px;bottom:15px;color:#aab7c4;font-size:13px">'
        f'按累计时长排序 · 数据来自公开 Steam 游戏时长</div></div></body></html>'
    )


async def _render_playtime_wall(
    identifier: str,
    all_games: list[PlaytimeGame],
    cover_bytes: dict[int, bytes],
    timeout_ms: int,
) -> bytes:
    from .rendering import html_to_image

    displayed_games = all_games[:MAX_WALL_GAMES]
    cover_canvas = await asyncio.to_thread(_image_to_cover_canvas, displayed_games, cover_bytes)
    html_content = build_wall_html(identifier, displayed_games, all_games, cover_canvas)
    return await html_to_image(
        html_content,
        width=WALL_WIDTH,
        device_scale_factor=1,
        timeout_ms=timeout_ms,
    )


async def build_playtime_wall(identifier: str, *, timeout_ms: int = 20000) -> bytes:
    if timeout_ms <= 0:
        raise ValueError("timeout_ms must be positive")
    normalized_identifier = normalize_identifier(identifier)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_ms / 1000

    def remaining_ms() -> int:
        return max(1, int((deadline - loop.time()) * 1000))

    async def workflow() -> bytes:
        payload = await _fetch_playtime_payload(normalized_identifier, remaining_ms())
        all_games = parse_playtime_games(payload)
        displayed = all_games[:MAX_WALL_GAMES]
        if not displayed:
            raise SteamPlaytimeUnavailableError("没有可展示的 Steam 游戏时长数据")

        cover_urls = await _resolve_cover_urls(displayed, timeout=min(2.0, remaining_ms() / 1000))
        cover_budget = min(8.0, max(0.05, remaining_ms() / 2000))
        covers = await _download_covers(displayed, cover_urls, timeout=cover_budget)
        return await _render_playtime_wall(
            normalized_identifier,
            all_games,
            covers,
            timeout_ms=remaining_ms(),
        )

    try:
        return await asyncio.wait_for(workflow(), timeout=timeout_ms / 1000)
    except asyncio.TimeoutError as error:
        raise SteamPlaytimeUnavailableError("获取或生成 Steam 游戏时长拼图超时，请稍后再试") from error
