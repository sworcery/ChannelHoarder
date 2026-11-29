"""Check PyPI for a newer yt-dlp than the one installed."""
import logging
import re
import time

import httpx

logger = logging.getLogger(__name__)

PYPI_URL = "https://pypi.org/pypi/yt-dlp/json"
CACHE_SECONDS = 12 * 3600

# (checked_at monotonic seconds, newer version or None)
_cache: tuple[float, str | None] | None = None


def _version_key(version: str) -> tuple[int, ...]:
    """2026.11.23 -> (2026, 11, 23); trailing parts like .post1 or .dev0 are ignored."""
    parts = []
    for piece in version.strip().split("."):
        match = re.match(r"\d+", piece)
        if not match:
            break
        parts.append(int(match.group()))
    return tuple(parts)


def _installed_version() -> str:
    import yt_dlp.version
    return yt_dlp.version.__version__


async def newer_ytdlp_available() -> str | None:
    """The latest yt-dlp version when it is newer than the installed one, else None.
    The answer (failures included) is cached for 12 hours. Never raises."""
    global _cache
    now = time.monotonic()
    if _cache is not None and now - _cache[0] < CACHE_SECONDS:
        return _cache[1]

    result: str | None = None
    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "ChannelHoarder"}) as client:
            response = await client.get(PYPI_URL)
            response.raise_for_status()
            latest = str(response.json()["info"]["version"])
        latest_key = _version_key(latest)
        if latest_key and latest_key > _version_key(_installed_version()):
            result = latest
    except Exception as e:
        logger.debug("yt-dlp update check failed: %s", e)
        result = None

    _cache = (now, result)
    return result
