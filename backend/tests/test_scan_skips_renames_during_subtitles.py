"""The scan's rename steps wait while a subtitles job runs. Real files in a temp folder."""
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.database as database
import app.routers.channels as ch_router
import app.services.channel_service as cs
from app.config import settings
from app.database import Base
from app.models import Channel, Video
from app.schemas import ChannelUpdate
from app.services import channel_activity as ca
from app.services.naming_service import build_output_path
from app.services.ytdlp_service import YtdlpService


@pytest.fixture(autouse=True)
def clean_state():
    for s in (ca.moving_channels, ca.scanning_channels, ca.working_channels,
              ca.exclusive_scans, ca.subtitle_channels):
        s.clear()
    ca.set_move_all_running(False)
    yield
    for s in (ca.moving_channels, ca.scanning_channels, ca.working_channels,
              ca.exclusive_scans, ca.subtitle_channels):
        s.clear()


async def _setup(monkeypatch, tmp_path):
    eng = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                              connect_args={"check_same_thread": False})
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", maker)
    old = tmp_path / "old"
    old.mkdir()
    monkeypatch.setattr(settings, "DOWNLOAD_DIR", str(old))
    monkeypatch.setattr(settings, "EXTRA_DOWNLOAD_DIRS", str(tmp_path))
    async with maker() as db:
        ch = Channel(channel_id="c1", channel_name="Chan", channel_url="u1", platform="youtube",
                     health_status="healthy", download_dir=str(old))
        db.add(ch)
        await db.flush()
        for vid, ep in (("a", 1), ("b", 2)):
            base = build_output_path(
                channel_name="Chan", video_title=vid, video_id=vid, upload_date=date(2025, ep, 1),
                season=2025, episode=ep, naming_template=None, base_dir=str(old))
            p = Path(base + ".mp4")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(vid)
            p.with_suffix(".nfo").write_text("nfo " + vid)
            db.add(Video(channel_id=ch.id, video_id=vid, title=vid, status="completed",
                         file_path=str(p), season=2025, episode=ep,
                         upload_date=date(2025, ep, 1)))
        await db.commit()
        cid = ch.id
    return maker, cid, old


async def _rows(db, cid):
    db.expire_all()
    rows = await db.execute(select(Video).where(Video.channel_id == cid))
    return {v.video_id: v for v in rows.scalars().all()}


def _listing(monkeypatch):
    async def fake(self, channel):
        return [{"id": "a", "title": "a", "upload_date": "20250101", "duration": 300},
                {"id": "b", "title": "b", "upload_date": "20250201", "duration": 300}]

    async def noop(self, *a, **k):
        return 0

    monkeypatch.setattr(settings, "YOUTUBE_API_KEY", "")
    monkeypatch.setattr(cs.ChannelService, "fetch_video_list", fake)
    monkeypatch.setattr(cs.ChannelService, "_backfill_channel_art", noop)
    monkeypatch.setattr(cs.ChannelService, "_auto_import_existing", noop)
    monkeypatch.setattr(YtdlpService, "get_rss_upload_dates", lambda self, *a, **k: {})


async def test_scan_skips_rename_while_subtitles_run(monkeypatch, tmp_path):
    maker, cid, old = await _setup(monkeypatch, tmp_path)
    _listing(monkeypatch)
    async with maker() as db:
        await ch_router.update_channel(
            cid, ChannelUpdate(naming_template="{channel_name}/Year {season}/{title}"), db)
        before = {k: v.file_path for k, v in (await _rows(db, cid)).items()}
        ca.subtitle_channels.add(cid)
        channel = await db.get(Channel, cid)
        await cs.ChannelService(db)._scan_channel_inner(channel)
        rows = await _rows(db, cid)
        assert {k: v.file_path for k, v in rows.items()} == before
        assert all(Path(p).exists() for p in before.values())

        ca.subtitle_channels.clear()
        await cs.ChannelService(db)._scan_channel_inner(await db.get(Channel, cid))
        rows = await _rows(db, cid)
        for k in ("a", "b"):
            assert Path(rows[k].file_path) == old / "Chan" / "Year 2025" / f"{k}.mp4"
            assert Path(rows[k].file_path).exists()
