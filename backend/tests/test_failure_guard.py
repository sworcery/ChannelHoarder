import asyncio
import sys
import types
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.database as database
import app.tasks.process_queue as pq
from app.database import Base
from app.models import AppSetting, Channel, DownloadQueue, Video
from app.routers import dashboard, downloads
from app.services import failure_guard as fg
from app.services.notification_service import NotificationService


@pytest.fixture
async def env(monkeypatch):
    eng = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", maker)
    monkeypatch.setattr(pq, "async_session", maker)
    fg.reset_state()
    monkeypatch.setattr(fg, "_current_version", lambda: "2026.11.23")

    sent = []

    async def _broadcast(event, payload):
        sent.append((event, payload))

    monkeypatch.setattr(NotificationService, "broadcast", _broadcast)

    ids = {}
    async with maker() as db:
        # Three YouTube channels (video ids start "ya", "yb", "yc") and one Rumble channel
        for tag, plat in (("ya", "youtube"), ("yb", "youtube"), ("yc", "youtube"), ("r", "rumble")):
            ch = Channel(channel_id=tag, channel_name=tag.upper(), channel_url=f"u-{tag}", platform=plat)
            db.add(ch)
            await db.flush()
            ids[tag] = {"channel": ch.id, "videos": []}
            for i in range(2):
                v = Video(channel_id=ch.id, video_id=f"{tag}{i}", title=f"{tag}{i}", status="queued",
                          season=1, episode=i + 1, upload_date=date(2025, 1, 1))
                db.add(v)
                await db.flush()
                db.add(DownloadQueue(video_id=v.id))
                ids[tag]["videos"].append(v.id)
        await db.commit()
    yield types.SimpleNamespace(maker=maker, sent=sent, ids=ids)


async def _fail(n, code="FORMAT_UNAVAILABLE", platform="youtube", start=1000, channels=4):
    """n failed attempts on n different videos, spread over `channels` channels."""
    for i in range(n):
        await fg.record_outcome(platform, start + i, code, "Requested format is not available",
                                channel_id=(start + i) % channels)


def _count(env, event):
    return len([1 for e, _ in env.sent if e == event])


async def test_ten_failures_trip_and_alert_once(env):
    await _fail(10)
    assert "youtube" in await fg.held_platforms()
    crit = [p for e, p in env.sent if e == "critical_alert"]
    assert len(crit) == 1 and "YouTube downloads stopped" in crit[0]["message"]
    await _fail(10, start=2000)  # still held: no second alert
    assert _count(env, "critical_alert") == 1


async def test_ten_failures_on_one_channel_do_not_trip(env):
    await _fail(10, channels=1)
    assert await fg.held_platforms() == set()
    await _fail(10, start=3000, channels=2)
    assert await fg.held_platforms() == set()


async def test_too_few_distinct_videos_do_not_trip(env):
    for i in range(10):
        await fg.record_outcome("youtube", i % 3, "FORMAT_UNAVAILABLE", channel_id=i % 3)
    assert await fg.held_platforms() == set()


async def test_per_video_codes_do_not_trip(env):
    for code in ("VIDEO_UNAVAILABLE", "VIDEO_PRIVATE", "AGE_RESTRICTED", "GEO_BLOCKED",
                 "LIVESTREAM_SCHEDULED", "QUALITY_TOO_LOW", "DISK_FULL"):
        fg.reset_state()
        await _fail(12, code=code)
        assert await fg.held_platforms() == set(), code


async def test_auth_expired_counts(env):
    await _fail(10, code="AUTH_EXPIRED")
    assert await fg.held_platforms() == {"youtube"}


async def test_one_success_resets_the_run(env):
    await _fail(9)
    await fg.record_outcome("youtube", 50, None, channel_id=1)
    await _fail(9, start=60)
    assert await fg.held_platforms() == set()
    await _fail(1, start=80)  # the success has now left the window of 10
    assert await fg.held_platforms() == {"youtube"}


async def test_failures_older_than_six_hours_do_not_count(env, monkeypatch):
    clock = [datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(fg, "_now", lambda: clock[0])
    await _fail(9)
    clock[0] += timedelta(hours=7)
    await _fail(1, start=2000)
    assert await fg.held_platforms() == set()
    await _fail(9, start=3000)  # ten recent failures now
    assert await fg.held_platforms() == {"youtube"}


async def test_other_platform_keeps_downloading(env, monkeypatch):
    await _fail(10)
    started = []

    async def _start(db, entry, channel):
        started.append(channel.platform)

    monkeypatch.setattr(pq.queue_service, "start", _start)
    await pq.process_download_queue()
    assert started and set(started) == {"rumble"}


async def test_probe_skips_tripping_videos_and_releases_on_another_channel(env, monkeypatch):
    # The run that tripped involved channel "ya"'s videos; "yb" fails the check, "yc" passes
    for i, pk in enumerate(env.ids["ya"]["videos"]):
        await fg.record_outcome("youtube", pk, "FORMAT_UNAVAILABLE", channel_id=env.ids["ya"]["channel"])
    await _fail(8, start=1000)
    assert await fg.held_platforms() == {"youtube"}
    tried = []

    def _probe(url, *a):
        tried.append(url)
        return "Requested format is not available" if "yb" in url else None

    monkeypatch.setattr(fg, "_probe_sync", _probe)
    ok, _ = await fg.probe("youtube")
    assert ok and await fg.held_platforms() == set()
    assert tried and not any("ya" in u for u in tried)
    assert any("yb" in u for u in tried) and any("yc" in u for u in tried)
    health = [p for e, p in env.sent if e == "health_alert"]
    assert health and health[0]["message"] == "YouTube downloads resumed" and "component" not in health[0]


async def test_probe_failure_keeps_hold(env, monkeypatch):
    await _fail(10)
    monkeypatch.setattr(fg, "_probe_sync", lambda *a: "Requested format is not available")
    ok, msg = await fg.probe("youtube")
    assert not ok and "format" in msg.lower()
    assert await fg.held_platforms() == {"youtube"}


async def test_probe_per_video_error_counts_as_pass(env, monkeypatch):
    await _fail(10)
    monkeypatch.setattr(fg, "_probe_sync", lambda *a: "Video unavailable")
    ok, _ = await fg.probe("youtube")
    assert ok and await fg.held_platforms() == set()


async def test_scheduled_probe_waits_for_its_interval(env, monkeypatch):
    await _fail(10)

    def _boom(*a):
        raise AssertionError("probed too early")

    monkeypatch.setattr(fg, "_probe_sync", _boom)
    await fg.probe_held_platforms()  # held a moment ago: not due
    assert await fg.held_platforms() == {"youtube"}
    fg._holds["youtube"]["since"] = (fg._now() - timedelta(minutes=31)).isoformat()
    monkeypatch.setattr(fg, "_probe_sync", lambda *a: None)
    await fg.probe_held_platforms()
    assert await fg.held_platforms() == set()


async def test_try_now_always_releases(env, monkeypatch):
    await _fail(10)
    monkeypatch.setattr(fg, "_probe_sync", lambda *a: "Requested format is not available")
    result = await downloads.try_platform_now("youtube")
    assert result["resumed"] is True and "YouTube" in result["message"]
    assert await fg.held_platforms() == set()
    # Still failing: the guard holds the platform again after 10 attempts
    await _fail(10, start=5000)
    assert await fg.held_platforms() == {"youtube"}


async def test_success_on_held_platform_releases(env):
    await _fail(10)
    await fg.record_outcome("youtube", 7777, None, channel_id=1)
    assert await fg.held_platforms() == set()


async def test_backoff_doubles_when_flapping_and_notices_are_throttled(env, monkeypatch):
    monkeypatch.setattr(fg, "_probe_sync", lambda *a: None)
    await _fail(10)
    assert fg._holds["youtube"]["probe_minutes"] == 30
    await fg.probe("youtube")
    await _fail(10, start=2000)
    assert fg._holds["youtube"]["probe_minutes"] == 60
    await fg.probe("youtube")
    await _fail(10, start=3000)
    assert fg._holds["youtube"]["probe_minutes"] == 120
    # Throttled to one notice of each kind per 12 hours, except that the trip right after
    # a "resumed" notice is always sent, so "resumed" is never the last word while held.
    assert _count(env, "critical_alert") == 2
    assert _count(env, "health_alert") == 1
    assert fg._last_notice["youtube"] == "trip"


async def test_success_release_counts_as_flapping(env):
    await _fail(10)
    await fg.record_outcome("youtube", 7777, None, channel_id=1)  # a running download finished
    await _fail(10, start=2000)
    assert fg._holds["youtube"]["probe_minutes"] == 60


async def test_simultaneous_releases_do_not_raise(env):
    # Try now and an automatic release at the same moment: one lifts the hold, the other
    # finds nothing to lift (it used to hit a KeyError). The probe's own database read is
    # left out: this test's in-memory database shares one connection between sessions.
    await _fail(10)
    results = await asyncio.gather(fg.try_now("youtube"), fg.release("youtube"), fg.release("youtube"))
    assert await fg.held_platforms() == set()
    lifted = ("resume now" in results[0]) + results[1:].count(True)  # try_now returns its message
    assert lifted == 1
    async with env.maker() as db:
        row = (await db.execute(select(AppSetting).where(AppSetting.key == fg.HELD_KEY))).scalar_one()
    assert row.value == "{}"


async def test_reset_state_makes_new_locks():
    old = (fg._lock, fg._mutate)
    fg.reset_state()
    assert fg._lock is not old[0] and fg._mutate is not old[1]


async def test_alert_names_the_real_check_interval(env, monkeypatch):
    _fake_updates(monkeypatch, None)
    monkeypatch.setattr(dashboard, "disk_space_status", lambda: (50.0, "", "healthy"))
    monkeypatch.setattr(dashboard.settings, "POT_SERVER_ENABLED", False)
    fg._flap["youtube"] = {"released_at": fg._now(), "probe_minutes": 120}
    await _fail(10)
    async with env.maker() as db:
        alerts = await dashboard.get_alerts(db)
    a = next(x for x in alerts if x["id"] == "downloads_failing:youtube")
    assert "checks every 4 hours" in a["message"]


async def test_backoff_is_capped_and_forgotten_after_six_hours(env):
    fg._flap["youtube"] = {"released_at": fg._now(), "probe_minutes": 240}
    await _fail(10)
    assert fg._holds["youtube"]["probe_minutes"] == 360
    await fg.release("youtube", by_probe=True)
    await _fail(10, start=2000)
    assert fg._holds["youtube"]["probe_minutes"] == 360
    await fg.release("youtube")
    fg._flap["youtube"]["released_at"] = fg._now() - timedelta(hours=7)
    await _fail(10, start=3000)
    assert fg._holds["youtube"]["probe_minutes"] == 30


async def test_trip_notice_comes_again_after_twelve_hours(env, monkeypatch):
    clock = [datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(fg, "_now", lambda: clock[0])
    await _fail(10)
    await fg.release("youtube")
    clock[0] += timedelta(hours=13)
    await _fail(10, start=2000)
    assert _count(env, "critical_alert") == 2


async def test_hold_survives_restart_and_version_change_releases(env, monkeypatch):
    await _fail(10)
    async with env.maker() as db:
        row = (await db.execute(select(AppSetting).where(AppSetting.key == fg.HELD_KEY))).scalar_one()
        assert "youtube" in row.value
    fg.reset_state()  # restart, same yt-dlp
    assert await fg.held_platforms() == {"youtube"}
    fg.reset_state()  # restart after an update
    monkeypatch.setattr(fg, "_current_version", lambda: "2026.11.30")
    assert await fg.held_platforms() == set()
    async with env.maker() as db:
        row = (await db.execute(select(AppSetting).where(AppSetting.key == fg.HELD_KEY))).scalar_one()
        assert "youtube" not in row.value


async def test_held_rows_get_a_waiting_label(env):
    await _fail(10)
    async with env.maker() as db:
        held = await downloads.get_held_channels(db)
    assert {h["id"] for h in held} == {env.ids[t]["channel"] for t in ("ya", "yb", "yc")}
    assert all(h["label"] == "Waiting: YouTube downloads are paused after repeated failures" for h in held)


def _fake_updates(monkeypatch, version):
    async def _newer():
        return version

    mod = types.ModuleType("app.services.ytdlp_updates")
    mod.newer_ytdlp_available = _newer
    monkeypatch.setitem(sys.modules, "app.services.ytdlp_updates", mod)


async def test_alert_with_update_hint(env, monkeypatch):
    _fake_updates(monkeypatch, "2026.12.01")
    monkeypatch.setattr(dashboard, "disk_space_status", lambda: (50.0, "", "healthy"))
    monkeypatch.setattr(dashboard.settings, "POT_SERVER_ENABLED", False)
    await _fail(10)
    async with env.maker() as db:
        alerts = await dashboard.get_alerts(db)
    a = next(x for x in alerts if x["id"] == "downloads_failing:youtube")
    assert a["severity"] == "critical"
    assert "Format unavailable" in a["message"]
    assert "yt-dlp 2026.12.01 is out; update the container." in a["message"]
    assert a["action"]["kind"] == "retry_platform" and a["action"]["target"] == "youtube"


async def test_alert_without_newer_version(env, monkeypatch):
    _fake_updates(monkeypatch, None)
    monkeypatch.setattr(dashboard, "disk_space_status", lambda: (50.0, "", "healthy"))
    monkeypatch.setattr(dashboard.settings, "POT_SERVER_ENABLED", False)
    await _fail(10)
    async with env.maker() as db:
        alerts = await dashboard.get_alerts(db)
    a = next(x for x in alerts if x["id"] == "downloads_failing:youtube")
    assert "is out" not in a["message"]
