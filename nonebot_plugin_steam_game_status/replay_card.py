"""Portrait Steam Replay poster. All statistics come from the public Replay page."""

from __future__ import annotations

import asyncio
import base64
import io
import math
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw, ImageOps

if TYPE_CHECKING:
    from .replay import ReplayDetails


# Bound the number of downloads and the size of a single chat image.
MAX_GAMES = 20
FEATURED = 10
COLORS = ("#c6f578", "#58dfcf", "#95abff", "#617685")
WIDTH = 1000


def _hours(seconds: float) -> str:
    if not seconds:
        return "—"
    if seconds < 60:
        return f"{max(1, round(seconds))} 秒"
    if seconds < 3600:
        return f"{max(1, round(seconds / 60))} 分钟"
    return f"{seconds / 3600:,.1f} 小时"


def _resize(raw: bytes | None, size: tuple[int, int]) -> Image.Image | None:
    if not raw:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as src:
            if src.width * src.height > 12_000_000:
                return None
            return ImageOps.fit(src.convert("RGB"), size, method=Image.Resampling.LANCZOS)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def _jpeg(photo: Image.Image) -> str:
    out = io.BytesIO()
    photo.save(out, format="JPEG", quality=94)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode("ascii")


def _photo(raw: bytes | None, size: tuple[int, int], *, shade: bool = False) -> str:
    photo = _resize(raw, size)
    if photo is None:
        return ""
    if shade:
        # Darken just the text area, preserving the colours of the game art on the right.
        strip = Image.new("L", (6, 1))
        strip.putdata([248, 231, 190, 160, 61, 4])
        photo.paste("#0b2028", (0, 0, *size), strip.resize(size, Image.Resampling.BILINEAR))
    return _jpeg(photo)


def _banner(games, images: dict[str, bytes]) -> str:
    size = (WIDTH, 395)
    best = games[0]
    art = images.get(best.hero) or images.get(best.cover)
    covers = [_resize(images.get(g.portrait), (180, 270)) for g in games[:3]]
    if not all(covers):
        return _photo(art, size, shade=True)
    banner = _resize(art, size) or Image.new("RGB", size, "#316955")
    banner = Image.blend(banner, Image.new("RGB", size, "#10372f"), 0.82)
    # Fan out the most played games with the favourite on top.
    offsets = {1: [(732, 0)], 2: [(642, 5), (803, -5)], 3: [(735, 0), (584, 9), (876, -9)]}
    for cover, (x, angle) in reversed(list(zip(covers, offsets[len(covers)]))):
        frame = ImageOps.expand(cover, 3, "#b1d8c7").convert("RGBA")
        frame = frame.rotate(angle, Image.Resampling.BICUBIC, expand=True)
        banner.paste(frame, (x - frame.width // 2, (201 if angle else 185) - frame.height // 2), frame)
    return _jpeg(banner)


def _chart(details: ReplayDetails) -> str:
    """Stack the three featured games and the remaining playtime for each month."""
    peak = max(details.months, default=0)
    if not peak:
        return ""
    chart = Image.new("RGB", (912, 204), "#142d38")
    draw = ImageDraw.Draw(chart)
    for y in (3, 103, 203):
        draw.line((0, y, 911, y), fill="#30505b", width=1)
    for index, total in enumerate(details.months):
        x = index * 76 + 13
        remaining = total
        baseline = 204
        for game, color in zip(details.games[:3], COLORS):
            value = min(remaining, game.months[index])
            if value:
                remaining -= value
                y = 204 - round(200 * (total - remaining) / peak)
                if y < baseline:
                    draw.rectangle((x, y, x + 49, baseline - 1), fill=color)
                baseline = y
        if remaining:
            y = 204 - max(1, round(200 * total / peak))
            if y < baseline:
                draw.rectangle((x, y, x + 49, baseline - 1), fill=COLORS[3])
    out = io.BytesIO()
    chart.save(out, format="PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode("ascii")


def _radar(weights: list[float]) -> str:
    """Steam's six rank-based axes share a fixed 0–80 plotting range."""
    if len(weights) != 6 or max(weights) <= 0:
        return ""
    canvas = Image.new("RGB", (600, 600), "#142d38")
    draw = ImageDraw.Draw(canvas)

    def points(radii):
        return [(300 + round(math.sin(i * math.pi / 3) * r),
                 300 - round(math.cos(i * math.pi / 3) * r)) for i, r in enumerate(radii)]

    for radius in (70, 140, 210, 280):
        draw.polygon(points([radius] * 6), outline="#40616b", width=3)
    for point in points([280] * 6):
        draw.line(((300, 300), point), fill="#40616b", width=3)
    polygon = points([round(280 * value / 80) for value in weights])
    draw = ImageDraw.Draw(canvas, "RGBA")
    draw.polygon(polygon, fill=(104, 228, 177, 95), outline=COLORS[0], width=6)
    for x, y in polygon:
        draw.ellipse((x - 9, y - 9, x + 9, y + 9), fill=COLORS[0])
    out = io.BytesIO()
    canvas.resize((300, 300), Image.Resampling.LANCZOS).save(out, format="PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode("ascii")


async def _fetch_art(details: ReplayDetails, timeout: float) -> dict[str, bytes]:
    from .rendering import fetch_image_bytes

    games = details.games[:MAX_GAMES]
    urls = [details.avatar, *(game.portrait for game in games[:3]),
            *(g.hero or g.cover for g in games[:FEATURED]), *(g.cover for g in games[FEATURED:])]
    images = {}
    slots = asyncio.Semaphore(6)

    async def download(url: str):
        async with slots:
            data = await fetch_image_bytes(url)
            if data and len(data) <= 5 * 1024 * 1024:
                images[url] = data

    async def fetch_all():
        await asyncio.gather(*(download(url) for url in dict.fromkeys(urls) if url))
        await asyncio.gather(*(download(g.cover) for g in games[:FEATURED]
                               if g.cover and g.hero and g.hero not in images))

    try:
        await asyncio.wait_for(fetch_all(), timeout)
    except asyncio.TimeoutError:
        pass  # Draw with the assets already downloaded.
    return images


def _personal_note(game) -> str:
    active = [i + 1 for i, seconds in enumerate(game.months) if seconds]
    if not active:
        return ""
    first = active[0]
    peak = game.months.index(max(game.months)) + 1
    if game.kind == "试用版":
        return f"{first} 月，试玩清单里多了一次新体验。"
    if game.kind == "新玩":
        return f"{first} 月初次见面，{peak} 月玩得最投入。" if first != peak else f"{first} 月初遇，最沉迷的也是这个月。"
    if len(active) == 12:
        return "从一月到十二月，月月都有你的身影。"
    if game.achievements and game.achievements >= 20:
        return f"从 {first} 月到 {active[-1]} 月，收下了 {game.achievements} 枚成就。"
    if len(active) == 1:
        return f"这一年的回忆，都留在了 {first} 月。"
    if first >= 4:
        return f"今年第一次重逢在 {first} 月，{active[-1]} 月又见了一面。"
    return f"从 {first} 月到 {active[-1]} 月，共有 {len(active)} 个月留下了足迹。"


def _change(current: int, previous, unit: str) -> str:
    if not isinstance(previous, int) or previous < 0:
        return ""
    if previous == current:
        return "与去年持平"
    return f"比去年{'多' if current > previous else '少'} {abs(current - previous)} {unit}"


def _summary(details: ReplayDetails) -> dict:
    played = sum(g.kind not in ("试用版", "游戏测试") for g in details.games)
    new = sum(g.kind == "新玩" for g in details.games)
    demos = sum(g.kind == "试用版" for g in details.games)
    game_stats = [f"新玩 {new} 款", f"游玩 {details.sessions} 次"]
    if demos:
        game_stats.append(f"试用版 {demos} 款")
    awards = [f"稀有成就 {details.rare} 项"]
    if details.achievement_games is not None:
        awards.insert(0, f"来自 {details.achievement_games} 款游戏")
    totals = [
        (played, "玩过的游戏", " · ".join(game_stats), _change(played, details.previous.get("games_played"), "款")),
        (details.achievements, "解锁的成就", " · ".join(awards),
         _change(details.achievements, details.previous.get("unlocked_achievements"), "项")),
    ]
    comparisons = []
    for key, label, value, unit in (
        ("games_played", "玩过的游戏", played, "款"),
        ("achievements", "解锁的成就", details.achievements, "项"),
        ("game_streak", "最长连续游玩", details.streak_days, "天"),
    ):
        median = details.community.get(f"{key}_avg")
        if value is None or not isinstance(median, int):
            continue
        # Scale both bars by the same count, not by the player's percentile.
        scale = max(1, median, value)
        comparisons.append((label, f"{value} {unit}", f"{median} {unit}",
                            round(476 * value / scale), round(476 * median / scale)))

    extras = []
    for key, label in (
        ("badges_earned", "获得徽章"), ("friends_added", "新加好友"),
        ("gifts_sent", "送出礼物"), ("workshop_subscriptions", "创意工坊订阅"),
        ("screenshots_shared", "分享截图"), ("written_reviews", "撰写评测"),
        ("loyalty_reactions", "送出社区奖励"), ("forum_posts", "讨论区发帖"),
        ("guides_submitted", "撰写指南"), ("guide_subscribers", "指南订阅者"),
        ("workshop_contributions", "创意工坊投稿"), ("workshop_subscribers", "工坊物品订阅者"),
    ):
        value = details.community.get(key)
        if isinstance(value, int):
            extras.append((label, value))
    # Show all active counters first, padding sparse profiles with a few zeroes.
    extras.sort(key=lambda item: -item[1])
    extras = extras[:max(6, sum(v > 0 for _, v in extras))]
    return dict(totals=totals, comparisons=comparisons, extras=extras,
                releases=list(zip(("新品", "近年作品", "经典之作"),
                                  details.release_shares, details.steam_shares)))


def _poster_context(details: ReplayDetails, images: dict[str, bytes], captions=None) -> dict:
    displayed = details.games[:MAX_GAMES]
    most_sessions = max(details.games, key=lambda g: g.sessions)
    rows = []
    for i, game in enumerate(displayed):
        featured = i < FEATURED
        art = images.get(game.hero) if featured else None
        cover = _photo(art or images.get(game.cover), (912, 293) if featured else (270, 154), shade=featured)
        official = (captions or {}).get(game.appid, "")
        peak = max(game.months)
        accent = COLORS[i] if i < 3 else "#93e1d0"
        badge = ""
        if i == 0:
            badge = "年度最爱"
        elif game is most_sessions and game.sessions > 1:
            badge = "最常启动"
        elif game.achievements and game.achievements > details.achievements / 2:
            badge = "成就过半"
        rows.append(dict(game=game, cover=cover, time=_hours(game.seconds),
                         featured=featured, accent=accent, official=bool(official), badge=badge,
                         note=official or _personal_note(game), peak=game.months.index(peak) + 1 if peak else 0,
                         peak_time=_hours(peak), average=_hours(game.seconds / game.sessions) if game.sessions else "",
                         trend=[max(2, round(seconds * 48 / peak)) if seconds else 0 for seconds in game.months],
                         percent=f"{game.share / 100:g}%" if game.share else "<0.01%"))

    peak = max(details.months, default=0)
    return dict(
        player=details, rows=rows, colors=COLORS, **_summary(details),
        radar=_radar(details.tag_weights),
        avatar=_photo(images.get(details.avatar), (78, 78)),
        banner=_banner(displayed, images),
        total_time=_hours(sum(details.months)), chart=_chart(details),
        peak_month=details.months.index(peak) + 1 if peak else None, peak_time=_hours(peak),
    )


async def render_replay_card(details: ReplayDetails, timeout: float) -> bytes:
    from .rendering import template_to_image
    from .card import _run_dynamic_cpu
    from .replay_captions import load_captions

    async def captions():
        try:
            return await asyncio.wait_for(load_captions(details.bundle, details.year), min(timeout, 4))
        except Exception:
            return {}

    images, notes = await asyncio.gather(_fetch_art(details, min(timeout, 10)), captions())
    context = await _run_dynamic_cpu(_poster_context, details, images, notes)
    return await template_to_image(
        Path(__file__).parent / "templates", "steam_replay.html", context,
        width=WIDTH, device_scale_factor=1, image_format="jpeg", quality=94,
        timeout_ms=15000,
    )
