"""Read Steam's public localized Replay labels as text. Never execute page scripts."""

import asyncio
import re
from functools import lru_cache


_BUNDLE = re.compile(r"https://cdn(?:\.[a-z0-9-]+)?\.steamstatic\.com/store/ssr/[\w-]+\.js", re.ASCII)
_LANGUAGE = re.compile(
    r"\.schinese\s*=\s*\(\)=>[\w$]+\(\(\)=>import\([\x60'\"]\./([\w-]+\.js)[\x60'\"]\)",
    re.ASCII,
)
_STRING = re.compile(r"([\w$]+)=`([^`\r\n]{1,400})`", re.ASCII)
_TOKEN = re.compile(r"steamrewind(\d{4})_gametext_appid_([1-9]\d*):([\w$]+)", re.ASCII)


def language_files(bundle: str) -> list[str]:
    return list(dict.fromkeys(_LANGUAGE.findall(bundle)))


def parse_captions(source: str, year: int) -> dict[int, str]:
    literals = dict(_STRING.findall(source))
    if "schinese" not in literals.values():
        return {}
    result = {}
    for season, appid, ref in _TOKEN.findall(source):
        text = literals.get(ref, "").strip()
        if season == str(year) and text and not re.search(r"[<>{}\\]|%\d+\$", text):
            result[int(appid)] = text
    return result


@lru_cache(maxsize=4)
def _cached_bundle(url: str) -> dict[int, dict[int, str]]:
    # The public, content-versioned resources contain no player data.
    return {}


async def load_captions(bundle: str, year: int) -> dict[int, str]:
    from .rendering import fetch_image_bytes

    if not _BUNDLE.fullmatch(bundle):
        return {}
    cache = _cached_bundle(bundle)
    if not cache:
        raw = await fetch_image_bytes(bundle)
        if not raw or len(raw) > 2_000_000:
            return {}
        files = language_files(raw.decode("utf-8", "replace"))[-6:]
        base = bundle.rsplit("/", 1)[0]

        seasons = {}

        async def read_language(filename: str):
            content = await fetch_image_bytes(f"{base}/{filename}")
            if not content or len(content) > 1_000_000:
                return
            source = content.decode("utf-8", "replace")
            match = _TOKEN.search(source)
            if match:
                season = int(match[1])
                captions = parse_captions(source, season)
                if captions:
                    seasons[season] = captions

        await asyncio.gather(*(read_language(file) for file in files))
        # A partial download should not mask next year's or the current year's
        # updated captions until the Bot restarts.
        if len(seasons) == len(files):
            cache.update(seasons)
        else:
            cache = seasons
    # Newest applicable localization wins. Older years can fill absent games.
    result = {}
    for season in sorted(cache):
        if season <= year:
            result.update(cache[season])
    return result
