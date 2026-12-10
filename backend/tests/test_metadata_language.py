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
