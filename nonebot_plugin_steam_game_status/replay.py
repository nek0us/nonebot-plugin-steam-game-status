"""Public Steam Replay pages and their official social sharing images."""

import asyncio
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, SoupStrainer


class ReplayUnavailable(Exception):
    """A user-facing reason why Steam Replay cannot be shared."""


@dataclass(frozen=True)
class ReplayGame:
    appid: int
    name: str
    share: int
    sessions: int
    seconds: int
    months: list[int]
    achievements: int | None
    kind: str
    cover: str
    hero: str
    portrait: str = ""
    controller_share: int = 0


@dataclass(frozen=True)
class ReplayDevice:
    name: str
    games: int
    sessions: int
    share: int
    favorite: str


@dataclass(frozen=True)
class ReplayDetails:
    name: str
    year: int
    games: list[ReplayGame]
    sessions: int
    achievements: int
    rare: int
    months: list[int]
    avatar: str
    tags: list[str]
    community: dict
    tag_weights: list[float]
    bundle: str = ""
    achievement_games: int | None = None
    previous: dict = field(default_factory=dict)
    release_shares: list[int] = field(default_factory=list)
    steam_shares: list[int] = field(default_factory=list)
    devices: list[ReplayDevice] = field(default_factory=list)
    streak_days: int | None = None


@dataclass(frozen=True)
class Replay:
    text: str
    image_url: str = ""
    details: ReplayDetails | None = None


_STORE_ASSET_BASE = "https://shared.fastly.steamstatic.com/store_item_assets/"


def _query_data(data: dict) -> dict:
    raw = data.get("renderContext", {}).get("queryData", {})
    cache = json.loads(raw) if isinstance(raw, str) else raw
    return cache if isinstance(cache, dict) else {}


def _queries(cache: dict) -> list[dict]:
    queries = cache.get("queries", [])
    return [query for query in queries if isinstance(query, dict)] if isinstance(queries, list) else []


def _query_value(query: dict):
    return query.get("state", {}).get("data")


def _app_id(value) -> int | None:
    try:
        appid = int(value)
        return appid if appid > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _nonnegative_int(value, default: int = 0) -> int:
    try:
        parsed = int(value)
        return max(0, parsed)
    except (TypeError, ValueError, OverflowError):
        return default


def _steam_asset_url(asset, asset_url_format) -> str:
    if not isinstance(asset, str) or not asset.strip():
        return ""
    asset = asset.strip()
    slot = "${FILENAME}"
    value = asset_url_format.replace(slot, asset) if isinstance(asset_url_format, str) and slot in asset_url_format else asset
    url = urljoin(_STORE_ASSET_BASE, value.lstrip("/"))
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not (host == "steamstatic.com" or host.endswith(".steamstatic.com"))
        or parsed.username is not None
        or parsed.password is not None
        or any(part == ".." for part in parsed.path.split("/"))
    ):
        return ""
    return url


def _store_items(queries: list[dict]) -> dict[int, dict]:
    stores = {}
    for query in queries:
        key = query.get("queryKey", [])
        if not isinstance(key, list) or key[:1] != ["StoreItem"]:
            continue
        value = _query_value(query)
        if not isinstance(value, dict):
            continue
        app_match = re.fullmatch(r"app_([0-9]+)", str(key[1]) if len(key) > 1 else "")
        appid = _app_id(app_match.group(1)) if app_match else None
        if appid is None:
            continue
        if key[-1:] == ["default_info"]:
            stores.setdefault(appid, {})["name"] = " ".join(str(value.get("name") or "").split())[:60]
        elif key[-1:] == ["include_assets_without_overrides"]:
            stores.setdefault(appid, {}).update({
                "cover": _steam_asset_url(value.get("main_capsule"), value.get("asset_url_format")),
                "hero": _steam_asset_url(value.get("library_hero"), value.get("asset_url_format")),
                "portrait": _steam_asset_url(value.get("library_capsule"), value.get("asset_url_format")),
            })
    return stores


def _month_index(value, year: int) -> int | None:
    try:
        raw = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if 100000 <= raw <= 999999:
        raw_year, month = divmod(raw, 100)
        return month - 1 if raw_year == year and 1 <= month <= 12 else None
    if 1 <= raw <= 12:
        return raw - 1
    try:
        timestamp = datetime.fromtimestamp(raw, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return timestamp.month - 1 if timestamp.year == year else None


def _monthly_playtime(stats: dict, year: int) -> tuple[list[int], dict[int, list[int]]]:
    total = [0] * 12
    per_app: dict[int, list[int]] = {}
    months = stats.get("months", [])
    if not isinstance(months, list):
        return total, per_app
    for month_row in months:
        if not isinstance(month_row, dict):
            continue
        index = _month_index(month_row.get("rtime_month"), year)
        month_stats = month_row.get("stats")
        if index is None or not isinstance(month_stats, dict):
            continue
        total[index] += _nonnegative_int(month_stats.get("total_playtime_seconds"))
        app_rows = month_row.get("appid", [])
        if not isinstance(app_rows, list):
            continue
        for app_row in app_rows:
            if not isinstance(app_row, dict):
                continue
            appid = _app_id(app_row.get("appid"))
            app_stats = app_row.get("stats")
            if appid is not None and isinstance(app_stats, dict):
                per_app.setdefault(appid, [0] * 12)[index] += _nonnegative_int(
                    app_stats.get("total_playtime_seconds")
                )
    return total, per_app


def _avatar_url(queries: list[dict], steam_id: str) -> str:
    for query in queries:
        if query.get("queryKey", [])[:1] != ["avatarandpersonas"]:
            continue
        player = _query_value(query)
        if not isinstance(player, dict) or str(player.get("steamid")) != steam_id:
            continue
        avatar = str(player.get("avatar_url", ""))
        match = re.search(r"(?:^|/)([0-9a-f]{40})(?:_full)?(?:\.jpg)?$", avatar, re.ASCII | re.I)
        if match:
            return f"https://avatars.akamai.steamstatic.com/{match[1]}_full.jpg"
    return ""


# Steam Replay filters these tags and prefers distinct genres. These are
# symmetric conflicts, not transitive groups (e.g. Action and its subgenres).
_EXCLUDED_TAGS = {12095, 6650, 9130, 1721}
_TAG_PAIRS = (
    (9, 1676), (9, 1741), (9, 4328), (9, 4364), (9, 1670), (9, 3813),
    (19, 1663), (19, 1774), (19, 3814), (19, 1646), (19, 4158), (21, 1698),
    (122, 4231), (122, 4434), (122, 10695), (122, 4474), (128, 1754),
    (599, 12472), (599, 4695), (701, 1254546), (701, 1254552), (701, 47827),
    (1621, 1752), (1625, 3877), (1643, 3810), (1644, 1100687), (1662, 1100689),
    (1663, 1774), (1663, 3839), (1666, 9271), (1666, 32322), (1666, 791774),
    (1666, 13070), (1667, 3978), (1673, 3942), (1676, 1723), (1678, 4168),
    (1684, 4057), (1685, 3859), (1685, 3843), (1685, 3841), (1685, 4508),
    (1695, 1100689), (1702, 1100689), (1716, 3959), (1716, 454187), (1716, 1091588),
    (1719, 4136), (1742, 6426), (1742, 5608), (1742, 7702), (1755, 3942),
    (1755, 16598), (1755, 4291), (1770, 17389), (1774, 5547), (1775, 3859),
    (3798, 3871), (3799, 31579), (3841, 7368), (3843, 3859), (3859, 5711),
    (3859, 3878), (3859, 745697), (3871, 4182), (3871, 5379), (3877, 4026),
    (4026, 4182), (4166, 4182), (4166, 5900), (4166, 4342), (4345, 4667),
    (4695, 12472), (4840, 7368), (4947, 9551), (4994, 6910), (7038, 22955),
    (7108, 7368), (7108, 7178), (7178, 7368), (7208, 31579), (32322, 791774),
    (1254546, 1254552),
)


def _top_tags(stats: dict, queries: list[dict]) -> list[tuple[str, float]]:
    names = next((_query_value(q) for q in queries if q.get("queryKey", [])[:1] == ["LocalizedTagNames"]), {})
    if not isinstance(names, dict):
        return []
    candidates = []
    for tag in stats.get("tag_stats", {}).get("stats", []):
        tag_id = tag.get("tag_id")
        label = names.get(str(tag_id))
        score = tag.get("tag_weight_pre_selection", 0)
        if tag_id not in _EXCLUDED_TAGS and label and isinstance(score, (float, int)):
            candidates.append((tag_id, label, score))

    # Preserve server order. Only skip related tags if six axes can still be filled.
    selected = []
    blocked = set()
    for i, (tag_id, label, score) in enumerate(candidates):
        if tag_id in blocked and len(candidates) - i > 6 - len(selected):
            continue
        selected.append((label, score))
        if len(selected) == 6:
            break
        for a, b in _TAG_PAIRS:
            if a == tag_id:
                blocked.add(b)
            elif b == tag_id:
                blocked.add(a)

    # The web chart uses rank, not minutes or the raw tag_weight. Near ties
    # share a rank; the axis position adds a small offset to the plotted value.
    return [
        (label, 60.5 + 2 * i - 10 * sum(other - score >= 1e-5 for _, other in selected))
        for i, (label, score) in enumerate(selected)
    ]


def _release_shares(games: list[dict], year: int, recent_years: int) -> list[int]:
    """Replay measures release age at Dec 15 UTC and rounds shares to a total of 100."""
    cutoff = datetime(year, 12, 15, tzinfo=timezone.utc).timestamp()
    totals = [0, 0, 0]
    for game in games:
        released = _nonnegative_int(game.get("rtime_release_date")) or cutoff
        age = (cutoff - released) / (365 * 86400)
        bucket = 0 if age < 1 else 1 if age < recent_years + 1 else 2
        totals[bucket] += _nonnegative_int(game.get("total_playtime_percentagex100"))
    total = sum(totals)
    if not total:
        return []
    shares = [t * 100 // total for t in totals]
    order = sorted(range(3), key=lambda i: (totals[i] * 100 % total, i), reverse=True)
    for i in order[:100 - sum(shares)]:
        shares[i] += 1
    return shares


def _devices(stats: dict, games: list[dict], stores: dict, totals: dict) -> list[ReplayDevice]:
    # Each title counts once per device. A controller session can also be a Windows session.
    devices = []
    rankings = stats.get("game_rankings") or {}
    for key, label in (("controller", "控制器"), ("deck", "Steam Deck"), ("vr", "VR"),
                       ("steam_machine", "Steam Machine"), ("windows", "Windows"),
                       ("mac", "macOS"), ("linux", "Linux")):
        field_name = "macos" if key == "mac" else key
        ids = {_app_id(g.get("appid")) for g in games if g.get(f"played_{key}")
               and not g.get("demo") and not g.get("playtest")}
        ids.discard(None)
        sessions = _nonnegative_int(totals.get(f"{field_name}_sessions"))
        share = _nonnegative_int(totals.get(f"{field_name}_playtime_percentagex100"))
        if not (ids or sessions or share):
            continue
        ranking = (rankings.get(f"{key}_ranking") or {}).get("rankings") or []
        favorite = next((stores.get(row["appid"], {}).get("name", "") for row in ranking
                         if row.get("rank") == 1 and row.get("appid") in ids), "")
        devices.append(ReplayDevice(label, len(ids), sessions, share, favorite))
    return devices


def _replay_details(data: dict, steam_id: str, year: int, name: str) -> ReplayDetails | None:
    queries = _queries(_query_data(data))
    stats = None
    for query in queries:
        if query.get("queryKey") == ["YIR", "Get", steam_id, year]:
            value = _query_value(query)
            if not isinstance(value, dict):
                return None
            if value.get("privacy_state") != 3:
                raise ReplayUnavailable(f"请先在 Steam 将 {year} 年回顾设为“公开”。")
            stats = value.get("stats", {}).get("playtime_stats", {})
            previous = value.get("previous_year_summary") or {}
            distribution = value.get("distribution") or {}
            break
    if not isinstance(stats, dict):
        return None

    achievements_by_app = {}
    for query in queries:
        key = query.get("queryKey", [])
        if (
            isinstance(key, list) and len(key) == 6
            and key[:4] == ["YIR", "achievements", "apps", steam_id]
            and key[4] == year
        ):
            appid = _app_id(key[5])
            value = _query_value(query)
            achievements = value.get("achievements") if isinstance(value, dict) else None
            if appid is not None and isinstance(achievements, list):
                achievements_by_app[appid] = len(achievements)

    stores = _store_items(queries)
    controller = {
        g.get("appid"): _nonnegative_int(g.get("relative_game_stats", {}).get("controller_playtime_percentagex100"))
        for g in stats.get("games", []) if isinstance(g, dict)
    }
    monthly_total, monthly_by_app = _monthly_playtime(stats, year)
    raw_games = [g for g in stats.get("game_summary", []) if isinstance(g, dict)]
    games = []
    for item in raw_games:
        appid = _app_id(item.get("appid"))
        if appid is None:
            continue
        store = stores.get(appid, {})
        game_name = store.get("name") or " ".join(str(item.get("name") or f"App {appid}").split())[:60]
        if item.get("demo"):
            kind = "试用版"
        elif item.get("playtest"):
            kind = "游戏测试"
        elif item.get("new_this_year"):
            kind = "新玩"
        else:
            kind = ""
        achievements = achievements_by_app.get(appid, item.get("total_achievements"))
        games.append(ReplayGame(
            appid=appid,
            name=game_name,
            share=_nonnegative_int(item.get("total_playtime_percentagex100")),
            sessions=_nonnegative_int(item.get("total_sessions", item.get("sessions", 0))),
            seconds=_nonnegative_int(
                item.get("total_playtime_seconds", item.get("playtime_seconds", sum(monthly_by_app.get(appid, []))))
            ),
            months=monthly_by_app.get(appid, [0] * 12),
            achievements=_nonnegative_int(achievements) if achievements is not None else None,
            kind=kind,
            cover=store.get("cover", ""),
            hero=store.get("hero", ""),
            portrait=store.get("portrait", ""),
            controller_share=controller.get(appid, 0),
        ))
    games.sort(key=lambda game: game.share, reverse=True)

    total_stats = stats.get("total_stats", {})
    summary_stats = stats.get("summary_stats", {})
    total_stats = total_stats if isinstance(total_stats, dict) else {}
    summary_stats = summary_stats if isinstance(summary_stats, dict) else {}
    tags = _top_tags(stats, queries)
    steam_shares = [distribution.get(key) for key in ("new_releases", "recent_releases", "classic_releases")]
    has_distribution = all(isinstance(v, int) and 0 <= v <= 100 for v in steam_shares) and any(steam_shares)
    cutoff_years = _nonnegative_int(distribution.get("recent_cutoff_year")) or 7
    streak = (stats.get("playtime_streak") or {}).get("longest_consecutive_days")
    by_numbers = stats.get("by_numbers", {})
    scripts = data.get("clientAssets", {}).get("js", [])
    bundle = scripts[-1].get("href") if scripts and isinstance(scripts[-1], dict) else ""
    return ReplayDetails(
        name=name,
        year=year,
        games=games,
        sessions=_nonnegative_int(total_stats.get("total_sessions")),
        achievements=_nonnegative_int(summary_stats.get("total_achievements")),
        rare=_nonnegative_int(summary_stats.get("total_rare_achievements", summary_stats.get("rare_achievements", 0))),
        months=monthly_total,
        avatar=_avatar_url(queries, steam_id),
        tags=[tag for tag, _ in tags],
        tag_weights=[weight for _, weight in tags],
        community=by_numbers if isinstance(by_numbers, dict) else {},
        bundle=bundle if isinstance(bundle, str) else "",
        achievement_games=summary_stats.get("total_games_with_achievements"),
        previous=previous if isinstance(previous, dict) else {},
        release_shares=_release_shares(raw_games, year, cutoff_years) if has_distribution else [],
        steam_shares=steam_shares if has_distribution else [],
        devices=_devices(stats, raw_games, stores, total_stats),
        streak_days=streak if isinstance(streak, int) and streak > 0 else None,
    )


def _replay_highlights(details: ReplayDetails) -> list[str]:
    games = details.games
    demos = sum(g.kind == "试用版" for g in games)
    playtests = sum(g.kind == "游戏测试" for g in games)
    totals = [f"玩过 {len(games) - demos - playtests} 款游戏"]
    if demos:
        totals.append(f"{demos} 款试用版")
    if playtests:
        totals.append(f"{playtests} 款游戏测试")
    totals.extend([f"游玩 {details.sessions} 次", f"解锁 {details.achievements} 项成就"])
    lines = [" · ".join(totals)]
    top = [f"{g.name} {g.share / 100:g}%" for g in games[:3] if 0 < g.share <= 10000]
    if top:
        lines.append("游玩时间占比\n" + "\n".join(top))
    return lines


def parse_replay_page(page: str, steam_id: str, year: int) -> Replay:
    # Avoid building the full DOM (including the entire Steam Store navigation).
    scripts = SoupStrainer("script", id="valve-ssr-data")
    script = BeautifulSoup(page, "html.parser", parse_only=scripts).find("script")
    unavailable = ReplayUnavailable(
        f"无法查看 {year} 年 Steam 回顾。请确认该年已有回顾，并在 Steam 回顾页面将可见性设为“公开”。"
    )
    if not script or not script.string:
        raise unavailable
    try:
        data = json.loads(script.string)
        for raw in data["loaderData"]:
            item = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(item, dict) or "pageData" not in item:
                continue
            info = item["pageData"]
            if (
                item.get("eStatus") != "page" or item.get("bShareable") is not True
                or info.get("eResult") != 1 or info.get("bPreviewNotPermitted")
                or str(info.get("steamid")) != steam_id or info.get("nYear") != year
            ):
                raise unavailable
            break
        else:
            raise unavailable
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ReplayUnavailable("Steam 回顾页面数据异常，请稍后再试") from error

    name = " ".join(str(item.get("strPersonaName") or "").split())[:64]
    lines = [f"{name} 的 {year} 年 Steam 回顾" if name else f"{year} 年 Steam 回顾"]
    details = None
    try:
        details = _replay_details(data, steam_id, year, name)
        if details and details.games:
            lines.extend(_replay_highlights(details))
    except (ValueError, KeyError, TypeError, AttributeError):
        # Optional query cache formats can change independently of the share card.
        pass
    lines.append(f"https://store.steampowered.com/replay/{steam_id}/{year}?l=schinese")
    image_url = item.get("strShareImageURL")
    if not isinstance(image_url, str) or not re.fullmatch(
        rf"https://shared(?:\.[a-z0-9-]+)?\.steamstatic\.com/social_sharing/replay{year}/[0-9a-f]+\.png",
        image_url,
    ):
        image_url = ""
    return Replay("\n".join(lines), image_url, details)


async def fetch_replay(steam_id: str, year: int) -> tuple[str, bytes | None]:
    from nonebot.internal.driver import Request
    from nonebot.log import logger
    from .config import config_steam, get_steam_store_domain
    from .model import SafeResponse
    from .utils import http_client

    timeout = config_steam.steam_link_timeout_seconds or 15
    url = f"https://{get_steam_store_domain()}/replay/{steam_id}/{year}?l=schinese"
    async with http_client() as client:
        try:
            response = SafeResponse(await client.request(Request("GET", url, timeout=timeout)))
        except asyncio.TimeoutError as error:
            raise ReplayUnavailable("获取 Steam 年度回顾超时，请稍后再试") from error
        except Exception as error:
            raise ReplayUnavailable("连接 Steam 商店失败，请检查网络或代理") from error
        if response.status_code in (420, 429):
            raise ReplayUnavailable("Steam 请求过于频繁，请稍后再试")
        if response.status_code != 200:
            raise ReplayUnavailable(f"无法获取 Steam 年度回顾（HTTP {response.status_code}）")
        replay = await asyncio.to_thread(parse_replay_page, response.text, steam_id, year)
        if replay.details and replay.details.games:
            try:
                from .replay_card import render_replay_card
                poster = await render_replay_card(replay.details, timeout)
                if poster:
                    # The poster includes all the highlights; keep only the clickable link.
                    return replay.text.splitlines()[-1], poster
            except Exception as error:
                logger.warning(f"Steam 年度回顾长图生成失败，回退官方分享图：{type(error).__name__}: {error}")
        if replay.image_url:
            try:
                image = await client.request(Request("GET", replay.image_url, timeout=timeout))
                if (
                    image.status_code == 200
                    and isinstance(image.content, bytes)
                    and image.content.startswith(b"\x89PNG\r\n\x1a\n")
                ):
                    return replay.text, image.content
            except Exception as error:
                logger.debug(f"Steam 回顾分享图下载失败，发送文字：{type(error).__name__}")
        return replay.text, None
