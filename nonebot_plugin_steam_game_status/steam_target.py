"""Resolve player identifiers for Steam Replay and the playtime wall."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date


_SHORT_CODE_ALPHABET = "bcdfghjkmnpqrtvw"
_SHORT_CODE_VALUES = {char: format(value, "x") for value, char in enumerate(_SHORT_CODE_ALPHABET)}
_STEAM_ID_BASE_OFFSET = 76561197960265728

_STEAM_ID_RE = re.compile(r"[0-9]{17}\Z", re.ASCII)
_YEAR_RE = re.compile(r"[0-9]{4}\Z", re.ASCII)
_FRIEND_CODE_RE = re.compile(r"[0-9]{1,10}\Z", re.ASCII)
_UINT32_MAX = 2**32 - 1
# Used both by on_regex and parser.fullmatch; named groups distinguish link variants.
REPLAY_LINK_PATTERN = (
    r"(?ai:\A\s*https://(?:"
    r"store\.steampowered\.com/replay/(?P<steam_id>[0-9]{17})/(?P<store_year>[0-9]{4})/?|"
    r"s\.team/y(?P<short_year>[0-9]{2})/(?P<short_code>[bcdfghjkmnpqrtvw]{1,8})/?"
    r")(?:\?[^\s#]*)?\s*\Z)"
)
_REPLAY_LINK_RE = re.compile(REPLAY_LINK_PATTERN)
PROFILE_LINK_PATTERN = (
    r"(?ai:\A\s*https?://(?:www\.)?steamcommunity\.com/"
    r"(?:profiles/[0-9]{17}|id/[a-z0-9_-]+)/?(?:\?[^\s#]*)?\s*\Z)"
)


def _year_value(value: str, current_year: int) -> int:
    if not _YEAR_RE.fullmatch(value):
        raise ValueError("年份格式应为四位数字（例如 2026）")
    year = int(value)
    if year < 2022 or year > current_year:
        raise ValueError(f"回顾年份需在 2022 至 {current_year} 年之间")
    return year


def _default_year(today: date) -> int:
    return today.year if today.month == 12 else today.year - 1


def _implicit_steam_id(group: Mapping, user_id: str) -> str:
    members = group.get("user_list", [])
    initiators = group.get("steam_bind_initiators", {})
    if not isinstance(members, (list, tuple, set)) or not isinstance(initiators, Mapping):
        members, initiators = [], {}
    matching = list(dict.fromkeys(
        str(steam_id)
        for steam_id in members
        if str(initiators.get(str(steam_id), "")) == str(user_id)
        and _STEAM_ID_RE.fullmatch(str(steam_id))
    ))
    if len(matching) == 1:
        return matching[0]
    if not matching:
        raise ValueError("未找到由你在本群发起且仍有效的 Steam 绑定，请提供好友代码或 SteamID64")
    raise ValueError("你在本群发起了多个仍有效的 Steam 绑定，请提供好友代码或 SteamID64")


def _explicit_steam_id(value: str) -> str:
    if _STEAM_ID_RE.fullmatch(value):
        return value
    if _FRIEND_CODE_RE.fullmatch(value):
        code = int(value)
        if 0 < code <= _UINT32_MAX:
            return str(_STEAM_ID_BASE_OFFSET + code)
    raise ValueError("请提供 17 位 SteamID64 或有效的数字好友代码")


def parse_wall_target(args: str, group: Mapping, user_id: str) -> str:
    value = args.strip()
    if not value:
        return _implicit_steam_id(group, user_id)
    if value.isdecimal():
        return _explicit_steam_id(value)
    # Keep vanity IDs and profile URLs intact for playtime_wall.normalize_identifier.
    return value


def parse_replay_target(
    args: str,
    group: Mapping,
    user_id: str,
    *,
    today: date | None = None,
) -> tuple[str, int]:
    """Resolve an explicit Steam target/link or the sender's unique group binding."""
    current_date = today or date.today()
    raw = args.strip()
    if "https://" in raw.lower():
        match = _REPLAY_LINK_RE.fullmatch(raw)
        if match is None:
            raise ValueError("仅支持 Steam 官方 Replay 链接")
        groups = match.groupdict()
        if groups["steam_id"]:
            return groups["steam_id"], _year_value(groups["store_year"], current_date.year)
        year = _year_value(f"20{groups['short_year']}", current_date.year)
        hex_id = "".join(_SHORT_CODE_VALUES[char.lower()] for char in groups["short_code"])
        steam_id = str(int(hex_id, 16) + _STEAM_ID_BASE_OFFSET)
        return steam_id, year

    parts = raw.split()
    if not parts:
        steam_id = _implicit_steam_id(group, user_id)
        year = _default_year(current_date)
        return steam_id, _year_value(str(year), current_date.year)

    if len(parts) == 1 and _YEAR_RE.fullmatch(parts[0]):
        steam_id = _implicit_steam_id(group, user_id)
        return steam_id, _year_value(parts[0], current_date.year)
    if len(parts) > 2:
        raise ValueError("参数过多：格式为 SteamID64/数字好友代码 [年份]")
    steam_id = _explicit_steam_id(parts[0])
    year = _year_value(parts[1], current_date.year) if len(parts) == 2 else _default_year(current_date)
    return steam_id, year
