"""Install-wide failure guard.

When a platform's recent download attempts all fail for a reason that is not about one
video (a site change that breaks yt-dlp, say), retrying every queued video only burns
their attempts and hammers the site. The guard notices that, holds the platform (the
dispatcher starts nothing for it), says so, and checks every so often whether
downloading works again.

Counts live in memory. Only the hold is saved, in AppSetting "_held_platforms":
{platform: {since, code, sample_error, attempts, ytdlp_version, probe_minutes, video_ids}}.
"""
import asyncio
import json
import logging
from collections import deque
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import database
from app.models import AppSetting, Channel, DownloadQueue, Video
from app.services.notification_service import NotificationService
from app.utils.error_codes import ERROR_CATALOG, ErrorCode, classify_error
from app.utils.platform_utils import build_video_url, get_platform_label

logger = logging.getLogger(__name__)

# Leading underscore: internal state, kept out of the settings API and backups.
HELD_KEY = "_held_platforms"
RUN_LENGTH = 10
MIN_DISTINCT_VIDEOS = 5
MIN_DISTINCT_CHANNELS = 3
RUN_WINDOW = timedelta(hours=6)  # only failures this recent count toward a trip
PROBE_MINUTES = 30
MAX_PROBE_MINUTES = 360
FLAP_WINDOW = timedelta(hours=6)  # a trip this soon after a probe release is flapping
NOTIFY_EVERY = timedelta(hours=12)  # per platform, for trips and for releases
PROBE_CANDIDATES = 3
_PROBE_SLACK = timedelta(minutes=2)  # the 30-minute job never fires exactly on time

# Failures that say something about one video or have their own handling, so they
# never count toward a hold (and break the run). AUTH_EXPIRED is not here: without a
# cookies file nothing else stops a bot-check wave.
PER_VIDEO_CODES = frozenset({
    ErrorCode.GEO_BLOCKED, ErrorCode.VIDEO_UNAVAILABLE, ErrorCode.VIDEO_PRIVATE,
    ErrorCode.VIDEO_REMOVED, ErrorCode.AGE_RESTRICTED, ErrorCode.LIVESTREAM_SCHEDULED,
    ErrorCode.QUALITY_TOO_LOW,
    ErrorCode.DISK_FULL,  # pauses the queue its own way
    ErrorCode.FFMPEG_ERROR,  # local processing; a metadata check cannot verify it
    ErrorCode.SCAN_FAILED, ErrorCode.METADATA_DEGRADED,
})

# platform -> last ended attempts: (time, video pk, channel id, code value or None)
_runs: dict[str, deque] = {}
_holds: dict[str, dict] | None = None  # None = not read from the database yet
# In memory only: when a probe last released a platform and the interval its hold used
_flap: dict[str, dict] = {}
_last_probe: dict[str, datetime] = {}
_notified: dict[tuple[str, str], datetime] = {}
_last_notice: dict[str, str] = {}  # platform -> "trip" or "release", the last one sent
_lock = asyncio.Lock()  # first read of the holds
_mutate = asyncio.Lock()  # trip and release: check, write and change memory as one step


def reset_state() -> None:
    """Forget everything in memory (a restart, for the tests). The locks are made anew:
    one left held by a task whose event loop has closed would block forever."""
    global _holds, _lock, _mutate
    _runs.clear()
    _flap.clear()
    _last_probe.clear()
    _notified.clear()
    _last_notice.clear()
    _holds = None
    _lock = asyncio.Lock()
    _mutate = asyncio.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _current_version() -> str:
    from app.services.ytdlp_service import YtdlpService
    return YtdlpService().get_version()


async def _read_holds(db) -> dict[str, dict]:
    row = (await db.execute(select(AppSetting).where(AppSetting.key == HELD_KEY))).scalar_one_or_none()
    if row is None:
        return {}
    try:
        data = json.loads(row.value)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


async def _write_holds(db, holds: dict[str, dict]) -> None:
    row = (await db.execute(select(AppSetting).where(AppSetting.key == HELD_KEY))).scalar_one_or_none()
    encoded = json.dumps(holds)
    if row is None:
        db.add(AppSetting(key=HELD_KEY, value=encoded))
    else:
        row.value = encoded
    await db.commit()


async def _load(db=None) -> dict[str, dict]:
    """The holds, read once per process (through db when the caller has a session). A
    hold made under another yt-dlp version is released here: the update may be the fix."""
    global _holds
    if _holds is not None:
        return _holds
    async with _lock:
        if _holds is not None:
            return _holds
        if db is not None:
            holds, stale = await _read_and_expire(db)
        else:
            async with database.async_session() as own:
                holds, stale = await _read_and_expire(own)
        _holds = holds
    for p in stale:
        logger.info("yt-dlp changed since %s downloads were held; resuming them", p)
        await _announce_resumed(p)
    return _holds


async def _read_and_expire(db) -> tuple[dict[str, dict], list[str]]:
    holds = await _read_holds(db)
    stale: list[str] = []
    if holds:
        version = _current_version()
        stale = [p for p, h in holds.items() if h.get("ytdlp_version") != version]
        for p in stale:
            del holds[p]
        if stale:
            await _write_holds(db, holds)
    return holds, stale


async def get_holds(db=None) -> dict[str, dict]:
    return dict(await _load(db))


async def held_platforms(db=None) -> set[str]:
    return set(await _load(db))


def _is_systemic(code: str | None) -> bool:
    if code is None:
        return False
    try:
        return ErrorCode(code) not in PER_VIDEO_CODES
    except ValueError:
        return True


def _should_notify(kind: str, platform: str) -> bool:
    """At most one notice of each kind per platform per 12 hours, except that a trip
    after a "resumed" notice is always sent: "resumed" must not be the last word while
    the platform is held again."""
    now = _now()
    last = _notified.get((kind, platform))
    forced = kind == "trip" and _last_notice.get(platform) == "release"
    if not forced and last is not None and now - last < NOTIFY_EVERY:
        return False
    _notified[(kind, platform)] = now
    _last_notice[platform] = kind
    return True


async def record_outcome(
    platform: str, video_pk: int, code: str | None, error: str = "", channel_id: int | None = None,
) -> None:
    """Record that a download attempt ended: code None for a success, else the error
    code. Never raises."""
    try:
        holds = await _load()
        if platform in holds:
            if code is None:
                # A download that worked (Download now, or one already running): the
                # platform is fine, so lift the hold. Automatic, like a probe release, so
                # a quick re-trip still counts as flapping.
                await release(platform, "a download succeeded", by_probe=True)
            return
        now = _now()
        run = _runs.setdefault(platform, deque(maxlen=RUN_LENGTH))
        run.append((now, video_pk, channel_id, code))
        if len(run) < RUN_LENGTH or not all(_is_systemic(c) for _, _, _, c in run):
            return
        if now - run[0][0] > RUN_WINDOW:
            return
        if len({v for _, v, _, _ in run}) < MIN_DISTINCT_VIDEOS:
            return
        if len({c for _, _, c, _ in run}) < MIN_DISTINCT_CHANNELS:
            return
        await _trip(platform, run[-1][3], error, sorted({v for _, v, _, _ in run}))
    except Exception:
        logger.warning("Failure guard could not record an outcome", exc_info=True)


def _next_probe_minutes(platform: str) -> int:
    """30 minutes, doubled (up to 6 hours) when the platform tripped again soon after
    a probe released it."""
    flap = _flap.get(platform)
    if flap and _now() - flap["released_at"] <= FLAP_WINDOW:
        return min(flap["probe_minutes"] * 2, MAX_PROBE_MINUTES)
    return PROBE_MINUTES


async def _trip(platform: str, code: str, error: str, video_ids: list[int]) -> None:
    holds = await _load()
    async with _mutate:
        if platform in holds:
            return
        minutes = _next_probe_minutes(platform)
        entry = {
            "since": _now().isoformat(),
            "code": code,
            "sample_error": (error or "")[:300],
            "attempts": RUN_LENGTH,
            "ytdlp_version": _current_version(),
            "probe_minutes": minutes,
            "video_ids": video_ids,
        }
        # The database first: if it fails, memory still matches what a restart would read.
        async with database.async_session() as db:
            await _write_holds(db, {**holds, platform: entry})
        holds[platform] = entry
        _runs.pop(platform, None)
    try:
        label = ERROR_CATALOG[ErrorCode(code)].label
    except (ValueError, KeyError):
        label = code
    name = get_platform_label(platform)
    logger.error("%s downloads held: the last %d attempts all failed (%s)", name, RUN_LENGTH, label)
    if _should_notify("trip", platform):
        every = f"{minutes} minutes" if minutes < 60 else f"{minutes // 60} hours"
        await NotificationService.broadcast("critical_alert", {
            "type": "downloads_held",
            "message": (
                f"{name} downloads stopped: the last {RUN_LENGTH} attempts all failed ({label}). "
                f"Paused {name} downloads; checking every {every} and resuming on its own."
            ),
        })


async def _announce_resumed(platform: str) -> None:
    if not _should_notify("release", platform):
        return
    # No "component": the push formatter then prints the message as it is.
    await NotificationService.broadcast("health_alert", {
        "status": "healthy",
        "message": f"{get_platform_label(platform)} downloads resumed",
    })


async def release(platform: str, reason: str = "", by_probe: bool = False) -> bool:
    """Lift a hold. True if there was one."""
    holds = await _load()
    async with _mutate:
        if platform not in holds:
            return False  # e.g. Try now and a passing probe at the same moment
        rest = {p: h for p, h in holds.items() if p != platform}
        async with database.async_session() as db:
            await _write_holds(db, rest)
        hold = holds.pop(platform)
        _runs.pop(platform, None)
    if by_probe:
        _flap[platform] = {
            "released_at": _now(),
            "probe_minutes": hold.get("probe_minutes", PROBE_MINUTES),
        }
    logger.info("%s downloads resumed%s", get_platform_label(platform), f" ({reason})" if reason else "")
    await _announce_resumed(platform)
    return True


async def try_now(platform: str) -> str:
    """The "Try now" button: lift the hold and let the dispatcher try. If downloads
    still fail, the guard holds the platform again after 10 attempts."""
    name = get_platform_label(platform)
    if await release(platform, "released by hand"):
        return (f"{name} downloads resume now. If they still fail, they are held again "
                f"after {RUN_LENGTH} attempts.")
    return f"{name} downloads are not held."


def _probe_sync(url: str, platform: str, quality: str, codec: str | None) -> str | None:
    """Metadata-only check with the format selection a download uses. None if it
    works, else the error text."""
    import yt_dlp
    from app.services.ytdlp_service import YtdlpService

    svc = YtdlpService()
    opts = svc._base_opts(platform=platform)
    opts.update({
        "format": svc._quality_to_format(quality, codec),
        "skip_download": True,
        "ignoreerrors": False,
        "quiet": True,
        "no_warnings": True,
    })
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            return None if info else "no metadata returned"
    except Exception as e:
        return str(e) or type(e).__name__
    finally:
        svc._cleanup_cookie_tmp(opts)


async def _probe_candidates(platform: str, avoid: set[int]) -> list[tuple]:
    """Up to 3 queued rows from different channels: not the videos that caused the
    trip, and rows whose retry wait has passed first."""
    now = _now().replace(tzinfo=None)
    async with database.async_session() as db:
        rows = (await db.execute(
            select(
                Video.id, Video.video_id, Video.source_url, Channel.id,
                Channel.quality, Channel.preferred_codec, DownloadQueue.retry_after,
            )
            .join(DownloadQueue, DownloadQueue.video_id == Video.id)
            .join(Channel, Video.channel_id == Channel.id)
            .where(Channel.platform == platform)
            .where(DownloadQueue.started_at.is_(None))
            .order_by(DownloadQueue.queued_at.asc(), DownloadQueue.id.asc())
            .limit(300)
        )).all()
    rows.sort(key=lambda r: r[6] is not None and r[6] > now)  # stable: waiting rows last
    picked: list[tuple] = []
    for pool in ([r for r in rows if r[0] not in avoid], [r for r in rows if r[0] in avoid]):
        seen = {r[3] for r in picked}
        for r in pool:
            if r[3] not in seen and len(picked) < PROBE_CANDIDATES:
                picked.append(r)
                seen.add(r[3])
        if picked:
            break
    return picked


async def probe(platform: str) -> tuple[bool, str]:
    """Check the platform now with up to 3 queued videos from different channels.
    Releases the hold when any one passes (an error about that one video counts as a
    pass: the format step works). Returns (resumed, message)."""
    holds = await _load()
    if platform not in holds:
        return True, "Not held"
    _last_probe[platform] = _now()
    candidates = await _probe_candidates(platform, set(holds[platform].get("video_ids") or []))
    if not candidates:
        await release(platform, "nothing queued to check", by_probe=True)
        return True, "Nothing is queued; downloads resume when something is added."
    last_error = ""
    for _pk, vid, source_url, _cid, quality, codec, _retry in candidates:
        url = source_url or build_video_url(platform, vid)
        error = await asyncio.to_thread(_probe_sync, url, platform, quality or "best", codec)
        if error is None or not _is_systemic(classify_error(error).value):
            await release(platform, "check passed", by_probe=True)
            return True, f"{get_platform_label(platform)} downloads resumed."
        last_error = error
    logger.info("%s check still failing: %s", get_platform_label(platform), last_error[:200])
    return False, last_error[:300]


async def probe_held_platforms() -> None:
    """Scheduled job: check each held platform that is due (30 minutes, longer after
    flapping). Does nothing when none is held."""
    holds = await get_holds()
    for platform, hold in holds.items():
        try:
            last = _last_probe.get(platform)
            if last is None:
                last = datetime.fromisoformat(hold["since"])
            minutes = hold.get("probe_minutes", PROBE_MINUTES)
            if _now() - last < timedelta(minutes=minutes) - _PROBE_SLACK:
                continue
            await probe(platform)
        except Exception:
            logger.warning("Check of held %s downloads failed", platform, exc_info=True)
