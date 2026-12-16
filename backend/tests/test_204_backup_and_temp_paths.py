import io
import json

import pytest
from fastapi import UploadFile
from sqlalchemy import select

from app.models import AppSetting
from app.routers import settings as settings_router
from app.services import ytdlp_service
from app.services.ytdlp_service import YtdlpService
from tests.test_settings_one_way import _memory_maker, _restore_root_logger  # noqa: F401


def _upload(payload) -> UploadFile:
    return UploadFile(file=io.BytesIO(json.dumps(payload).encode()), filename="backup.json")


async def _rows(maker):
    async with maker() as db:
        return {s.key: json.loads(s.value) for s in (await db.execute(select(AppSetting))).scalars()}


FAKE_19_SETTINGS = {
    "max_retries": 3,
    "user_agent_rotation": True,
    "log_level": "info",
    "default_quality": "720p",
}


async def test_pre_2_0_backup_does_not_override_env(monkeypatch):
    monkeypatch.setenv("MAX_RETRIES", "7")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.delenv("USER_AGENT_ROTATION", raising=False)
    maker = await _memory_maker()
    async with maker() as db:
        out = await settings_router.import_config(db, _upload({"version": "1", "settings": FAKE_19_SETTINGS}))
    skipped = {s["key"] for s in out["skipped_settings"]}
    assert skipped == {"max_retries", "log_level"}
    assert await _rows(maker) == {"user_agent_rotation": True, "default_quality": "720p"}


async def test_pre_2_0_backup_keeps_value_equal_to_env(monkeypatch):
    monkeypatch.setenv("MAX_RETRIES", "3")
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    monkeypatch.delenv("USER_AGENT_ROTATION", raising=False)
    maker = await _memory_maker()
    async with maker() as db:
        out = await settings_router.import_config(db, _upload({"settings": FAKE_19_SETTINGS}))
    assert out["skipped_settings"] == []
    assert (await _rows(maker))["max_retries"] == 3


async def test_pre_2_0_backup_user_agent_rotation_env(monkeypatch):
    monkeypatch.setenv("USER_AGENT_ROTATION", "false")
    monkeypatch.delenv("MAX_RETRIES", raising=False)
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    maker = await _memory_maker()
    async with maker() as db:
        out = await settings_router.import_config(db, _upload({"settings": FAKE_19_SETTINGS}))
    assert {s["key"] for s in out["skipped_settings"]} == {"user_agent_rotation"}


async def test_2_x_backup_still_wins_over_env(monkeypatch):
    monkeypatch.setenv("MAX_RETRIES", "7")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    maker = await _memory_maker()
    async with maker() as db:
        out = await settings_router.import_config(
            db, _upload({"app_version": "2.0.4", "settings": FAKE_19_SETTINGS}))
    assert out["skipped_settings"] == []
    rows = await _rows(maker)
    assert rows["max_retries"] == 3 and rows["log_level"] == "info"


async def test_export_records_app_version():
    from app.config import settings as cfg
    maker = await _memory_maker()
    async with maker() as db:
        backup = await settings_router.export_config(db)
    assert backup["app_version"] == cfg.APP_VERSION


class _FakeYDL:
    captured: dict = {}

    def __init__(self, opts):
        type(self).captured = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=True):
        return {}


def test_temp_dir_download_has_no_paths_option(monkeypatch, tmp_path):
    monkeypatch.setattr(ytdlp_service.yt_dlp, "YoutubeDL", _FakeYDL)
    temp_dir = str(tmp_path / "tmp")
    YtdlpService().download_video("https://example.com/v", str(tmp_path / "final" / "Video"),
                                  temp_dir=temp_dir)
    opts = _FakeYDL.captured
    assert "paths" not in opts
    assert opts["outtmpl"] == str(tmp_path / "tmp" / "Video") + ".%(ext)s"


def test_no_temp_dir_has_no_paths_option(monkeypatch, tmp_path):
    monkeypatch.setattr(ytdlp_service.yt_dlp, "YoutubeDL", _FakeYDL)
    YtdlpService().download_video("https://example.com/v", str(tmp_path / "Video"))
    assert "paths" not in _FakeYDL.captured
