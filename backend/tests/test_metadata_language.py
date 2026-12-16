"""Metadata Language: new YouTube videos take the channel's translated title and
description in the chosen language (#56)."""
import pytest
from pydantic import ValidationError

import app.services.youtube_api_service as yas
from app.schemas import SettingsUpdate
from app.services import settings_service
from app.services.channel_service import ChannelService
from app.services.youtube_api_service import YouTubeAPIService

# The example from #56: a French channel that translates its titles into English.
FR_TITLE = "Abandonné depuis 12 ans : redémarrage d'un vieux Berliet GLC 1972"
EN_TITLE = "Will It Start? 1972 Berliet GLC Truck Abandoned for 12 Years"


def _video(vid, title, description, localized_title=None, localized_description=None):
    return {
        "id": vid,
        "snippet": {
            "title": title,
            "description": description,
            "localized": {
                "title": localized_title or title,
                "description": localized_description if localized_description is not None else description,
            },
        },
    }


class _FakeClient:
    calls: list[dict] = []
    items: list[dict] = []
    fail = False

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, params=None):
        type(self).calls.append({"url": url, "params": params})
        if type(self).fail:
            raise RuntimeError("quota exceeded")
        wanted = set(params["id"].split(","))
        items = [i for i in type(self).items if i["id"] in wanted]

        class _Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"items": items}

        return _Resp()


@pytest.fixture
def fake_api(monkeypatch):
    _FakeClient.calls, _FakeClient.items, _FakeClient.fail = [], [], False
    monkeypatch.setattr(yas.httpx, "AsyncClient", _FakeClient)
    api = YouTubeAPIService()
    api.api_key = "test-key"
    return api


class TestGetLocalizedText:
    async def test_returns_translation_and_sends_hl(self, fake_api):
        _FakeClient.items = [_video("m8ByPVN7iac", FR_TITLE, "fr desc", EN_TITLE, "en desc")]
        out = await fake_api.get_localized_text(["m8ByPVN7iac"], "en")
        assert out == {"m8ByPVN7iac": {"title": EN_TITLE, "description": "en desc"}}
        params = _FakeClient.calls[0]["params"]
        assert params["hl"] == "en" and params["part"] == "snippet"

    async def test_untranslated_videos_left_out(self, fake_api):
        _FakeClient.items = [_video("a", "Same", "same desc")]
        assert await fake_api.get_localized_text(["a"], "en") == {}

    async def test_batches_of_fifty(self, fake_api):
        ids = [f"v{i}" for i in range(120)]
        await fake_api.get_localized_text(ids, "en")
        assert [len(c["params"]["id"].split(",")) for c in _FakeClient.calls] == [50, 50, 20]

    async def test_failure_returns_nothing(self, fake_api):
        _FakeClient.fail = True
        assert await fake_api.get_localized_text(["a"], "en") == {}

    async def test_off_without_language_or_key(self, fake_api):
        assert await fake_api.get_localized_text(["a"], "") == {}
        fake_api.api_key = None
        assert await fake_api.get_localized_text(["a"], "en") == {}
        assert _FakeClient.calls == []


class _FakeAPI:
    def __init__(self, localized):
        self.localized = localized
        self.calls = []

    async def get_localized_text(self, ids, lang):
        self.calls.append((ids, lang))
        return self.localized


def _service(monkeypatch, yt_api, lang):
    async def fake_get_setting(db, key, default=None):
        assert key == "metadata_language"
        return lang

    monkeypatch.setattr(settings_service, "get_setting", fake_get_setting)
    svc = ChannelService.__new__(ChannelService)
    svc.db = None
    svc.yt_api = yt_api
    return svc


def _entries():
    return [
        {"vid_id": "m8ByPVN7iac", "title": FR_TITLE, "description": "fr desc"},
        {"vid_id": "other", "title": "Untouched", "description": "kept"},
    ]


class TestLocalizeEntries:
    async def test_translated_title_and_description_used(self, monkeypatch):
        api = _FakeAPI({"m8ByPVN7iac": {"title": EN_TITLE, "description": "en desc"}})
        entries = _entries()
        await _service(monkeypatch, api, "en")._localize_entries(entries, "youtube")
        assert entries[0]["title"] == EN_TITLE and entries[0]["description"] == "en desc"
        assert entries[1] == {"vid_id": "other", "title": "Untouched", "description": "kept"}
        assert api.calls == [(["m8ByPVN7iac", "other"], "en")]

    async def test_empty_translated_description_keeps_original(self, monkeypatch):
        api = _FakeAPI({"m8ByPVN7iac": {"title": EN_TITLE, "description": ""}})
        entries = _entries()
        await _service(monkeypatch, api, "en")._localize_entries(entries, "youtube")
        assert entries[0]["title"] == EN_TITLE and entries[0]["description"] == "fr desc"

    @pytest.mark.parametrize("lang, platform, has_api", [
        ("", "youtube", True),        # setting off (the default)
        ("en", "rumble", True),       # not YouTube
        ("en", "youtube", False),     # no API key
    ])
    async def test_no_change(self, monkeypatch, lang, platform, has_api):
        api = _FakeAPI({"m8ByPVN7iac": {"title": EN_TITLE, "description": "en desc"}})
        entries = _entries()
        await _service(monkeypatch, api if has_api else None, lang)._localize_entries(entries, platform)
        assert entries == _entries()
        assert api.calls == []


    async def test_failure_never_raises_and_keeps_titles(self, monkeypatch):
        class Boom:
            async def get_localized_text(self, ids, lang):
                raise RuntimeError("boom")

        entries = _entries()
        await _service(monkeypatch, Boom(), "en")._localize_entries(entries, "youtube")
        assert entries == _entries()

    async def test_odd_payload_never_raises(self, monkeypatch):
        api = _FakeAPI({"m8ByPVN7iac": None, "other": "not a dict"})
        entries = _entries()
        await _service(monkeypatch, api, "en")._localize_entries(entries, "youtube")
        assert entries == _entries()

    async def test_original_title_kept_only_when_translated(self, monkeypatch):
        api = _FakeAPI({"m8ByPVN7iac": {"title": EN_TITLE, "description": "en desc"}})
        entries = _entries()
        await _service(monkeypatch, api, "en")._localize_entries(entries, "youtube")
        assert entries[0]["original_title"] == FR_TITLE
        assert "original_title" not in entries[1]


class TestKeyNeverLogged:
    async def test_error_message_with_key_is_not_logged(self, fake_api, caplog):
        class _Leaky(_FakeClient):
            async def get(self, url, params=None):
                raise RuntimeError(f"Client error for url '{url}?id=a&key=SECRET'")

        yas.httpx.AsyncClient = _Leaky
        with caplog.at_level("DEBUG"):
            assert await fake_api.get_localized_text(["a"], "en") == {}
            assert await fake_api._batch_fetch_durations(["a"]) == {}
            assert await fake_api.get_video_dates(["a"]) == {}
            assert await fake_api.get_channel_thumbnail("c") is None
            ok, msg = await fake_api.validate_api_key()
        assert not ok and "SECRET" not in msg
        assert caplog.records
        assert "SECRET" not in caplog.text

    async def test_http_status_error_logs_status_only(self, fake_api, caplog):
        import httpx

        class _Quota(_FakeClient):
            async def get(self, url, params=None):
                req = httpx.Request("GET", url, params={"key": "SECRET"})
                raise httpx.HTTPStatusError("403 for " + str(req.url), request=req,
                                            response=httpx.Response(403, request=req))

        yas.httpx.AsyncClient = _Quota
        with caplog.at_level("DEBUG"):
            await fake_api.get_localized_text(["a"], "en")
        assert "SECRET" not in caplog.text
        assert "HTTPStatusError" in caplog.text and "403" in caplog.text


class TestScanUsesBothTitles:
    """The title filter and the #shorts tag see the original title as well as the translation."""

    async def _scan(self, monkeypatch, tmp_path, title_filter, mode, original):
        import json
        from datetime import date as _d
        from sqlalchemy import select
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
        from sqlalchemy.pool import StaticPool
        from app.config import settings
        from app.database import Base
        from app.models import AppSetting, Channel, Video
        from app.services.channel_service import ChannelService, _scanning_channels
        from app.services.ytdlp_service import YtdlpService

        async def _noop(*a, **k):
            return 0

        monkeypatch.setattr(settings, "YOUTUBE_API_KEY", "")
        monkeypatch.setattr(settings, "DOWNLOAD_DIR", str(tmp_path))
        _scanning_channels.clear()
        monkeypatch.setattr(ChannelService, "_backfill_channel_art", _noop)
        monkeypatch.setattr(ChannelService, "_auto_import_existing", _noop)
        monkeypatch.setattr(ChannelService, "_rename_existing_files", _noop)
        monkeypatch.setattr(ChannelService, "_correct_fallback_dates", _noop)
        monkeypatch.setattr(YtdlpService, "get_rss_upload_dates", lambda self, *a, **k: {})

        async def fake_list(self, channel):
            return [{"id": "m8ByPVN7iac", "title": original, "upload_date": "20260901", "duration": 600}]

        monkeypatch.setattr(ChannelService, "fetch_video_list", fake_list)

        eng = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                  connect_args={"check_same_thread": False})
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with maker() as db:
                db.add(AppSetting(key="metadata_language", value=json.dumps("en")))
                ch = Channel(channel_id="id_x", channel_name="x", channel_url="https://example.com/x",
                             platform="youtube", auto_download=False, health_status="healthy",
                             download_dir=str(tmp_path / "x"), thumbnail_url="https://example.com/a.jpg",
                             title_filter=title_filter, title_filter_mode=mode)
                db.add(ch)
                await db.commit()
                svc = ChannelService(db)
                svc.yt_api = _FakeAPI({"m8ByPVN7iac": {"title": EN_TITLE, "description": None}})
                await svc._scan_channel_inner(ch)
                db.expire_all()
                return (await db.execute(select(Video).where(Video.video_id == "m8ByPVN7iac"))).scalar_one()
        finally:
            _scanning_channels.clear()
            await eng.dispose()

    async def test_include_filter_in_original_language_still_matches(self, monkeypatch, tmp_path):
        v = await self._scan(monkeypatch, tmp_path, "Berliet", "include", FR_TITLE)
        assert v.title == EN_TITLE and v.status != "skipped"

    async def test_include_filter_in_translated_language_matches(self, monkeypatch, tmp_path):
        v = await self._scan(monkeypatch, tmp_path, "Truck", "include", FR_TITLE)
        assert v.status != "skipped"

    async def test_include_filter_matching_neither_skips(self, monkeypatch, tmp_path):
        v = await self._scan(monkeypatch, tmp_path, "zzz", "include", FR_TITLE)
        assert v.status == "skipped"

    async def test_exclude_filter_in_original_language_still_excludes(self, monkeypatch, tmp_path):
        v = await self._scan(monkeypatch, tmp_path, "abandonné", "exclude", FR_TITLE)
        assert v.status == "skipped"

    async def test_shorts_tag_in_original_title_flags_short(self, monkeypatch, tmp_path):
        v = await self._scan(monkeypatch, tmp_path, None, "include", FR_TITLE + " #shorts")
        assert v.title == EN_TITLE and v.is_short and v.episode == 0


class TestSettingValidation:
    @pytest.mark.parametrize("value, stored", [("en", "en"), (" pt-BR ", "pt-BR"), ("", ""), ("zh-Hant", "zh-Hant")])
    def test_accepts_language_codes(self, value, stored):
        assert SettingsUpdate(metadata_language=value).metadata_language == stored

    @pytest.mark.parametrize("value", ["english", "e", "en_US", "en-", "fr; drop"])
    def test_rejects_other_text(self, value):
        with pytest.raises(ValidationError):
            SettingsUpdate(metadata_language=value)

    def test_off_by_default(self):
        assert settings_service._DEFAULTS["metadata_language"]() == ""
