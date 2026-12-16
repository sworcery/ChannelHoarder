"""English subtitles are found under any `en-*` code, saved as `.en.<ext>`, and
a subtitle-only download reports what actually happened (#58)."""
from pathlib import Path

import pytest
import yt_dlp

import app.services.ytdlp_service as ys
from app.services.ytdlp_service import (
    SUBTITLES_DOWNLOADED,
    SUBTITLES_FAILED,
    SUBTITLES_UNAVAILABLE,
    YtdlpService,
    _english_subtitles_ydl,
    normalise_subtitle_names,
    pick_english_subtitle_lang,
)


def _tracks(*langs):
    return {lang: [{"ext": "vtt", "url": f"https://example.com/{lang}.vtt"}] for lang in langs}


class TestPickEnglishSubtitleLang:
    def test_regional_code_when_no_plain_en(self):
        # The case from #58: auto-captions offered as en-US, not en.
        assert pick_english_subtitle_lang(None, _tracks("nl", "en-US", "fr")) == "en-US"

    def test_plain_en_preferred(self):
        assert pick_english_subtitle_lang(_tracks("en-GB", "en", "en-US"), None) == "en"

    def test_uploaded_subtitles_beat_automatic_captions(self):
        assert pick_english_subtitle_lang(_tracks("en-GB"), _tracks("en", "en-orig")) == "en-GB"

    def test_original_speech_recognition_beats_translation(self):
        assert pick_english_subtitle_lang(None, _tracks("fr-orig", "en", "en-orig")) == "en-orig"

    def test_us_before_gb_before_others(self):
        assert pick_english_subtitle_lang(_tracks("en-AU", "en-GB", "en-US"), None) == "en-US"
        assert pick_english_subtitle_lang(_tracks("en-AU", "en-GB"), None) == "en-GB"
        assert pick_english_subtitle_lang(_tracks("en-IN", "en-AU"), None) == "en-AU"

    def test_no_english_means_none(self):
        assert pick_english_subtitle_lang(_tracks("fr", "de"), _tracks("fr-orig", "es")) is None
        assert pick_english_subtitle_lang(None, None) is None

    def test_lookalike_codes_are_not_english(self):
        # "eng-x" style or languages that merely start with "en" letters
        assert pick_english_subtitle_lang(_tracks("enm", "eno"), None) is None


class TestOneTrackRequested:
    """The real YoutubeDL selection, with the English override: one track, no network."""

    def _select(self, normal, auto, **params):
        ydl = _english_subtitles_ydl({"quiet": True, "writesubtitles": True,
                                      "writeautomaticsub": True, **params})
        return ydl.process_subtitles("vid", normal, auto)

    def test_selects_a_single_regional_track(self):
        assert list(self._select(None, _tracks("nl", "en-US", "en-GB", "fr"))) == ["en-US"]

    def test_no_english_selects_nothing(self):
        assert self._select(_tracks("fr"), _tracks("de", "fr-orig")) is None

    def test_respects_disabled_subtitles(self):
        ydl = _english_subtitles_ydl({"quiet": True})
        assert ydl.process_subtitles("vid", _tracks("en"), _tracks("en")) is None

    def test_params_restored_after_selection(self):
        ydl = _english_subtitles_ydl({"quiet": True, "writesubtitles": True})
        ydl.process_subtitles("vid", _tracks("en-US"), None)
        assert ydl.params.get("subtitleslangs") is None

    def test_is_a_real_youtubedl(self):
        assert isinstance(_english_subtitles_ydl({"quiet": True}), yt_dlp.YoutubeDL)


class TestNormaliseSubtitleNames:
    def test_regional_file_renamed_to_en(self, tmp_path):
        sub = tmp_path / "S2026E001 - Title.en-US.vtt"
        sub.write_text("WEBVTT")
        info = {"requested_subtitles": {"en-US": {"ext": "vtt", "filepath": str(sub)}}}
        assert normalise_subtitle_names(info) == [str(tmp_path / "S2026E001 - Title.en.vtt")]
        assert not sub.exists()
        assert (tmp_path / "S2026E001 - Title.en.vtt").read_text() == "WEBVTT"

    def test_plain_en_left_alone(self, tmp_path):
        sub = tmp_path / "v.en.vtt"
        sub.write_text("WEBVTT")
        info = {"requested_subtitles": {"en": {"ext": "vtt", "filepath": str(sub)}}}
        assert normalise_subtitle_names(info) == [str(sub)]

    def test_missing_file_not_reported(self, tmp_path):
        info = {"requested_subtitles": {"en": {"ext": "vtt", "filepath": str(tmp_path / "gone.en.vtt")}}}
        assert normalise_subtitle_names(info) == []

    def test_nothing_requested(self):
        assert normalise_subtitle_names({}) == []
        assert normalise_subtitle_names(None) == []


class TestDownloadSubtitlesOnlyOutcome:
    def _run(self, monkeypatch, tmp_path, behaviour):
        class _FakeYDL:
            def __init__(self, opts):
                self.opts = opts
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def extract_info(self, url, download=True):
                return behaviour(self.opts)

        monkeypatch.setattr(ys.yt_dlp, "YoutubeDL", _FakeYDL)
        return YtdlpService().download_subtitles_only("https://youtu.be/x", str(tmp_path / "v"))

    def test_downloaded_when_file_written(self, monkeypatch, tmp_path):
        def write(opts):
            path = tmp_path / "v.en-US.vtt"
            path.write_text("WEBVTT")
            return {"requested_subtitles": {"en-US": {"ext": "vtt", "filepath": str(path)}}}

        assert self._run(monkeypatch, tmp_path, write) == SUBTITLES_DOWNLOADED
        assert (tmp_path / "v.en.vtt").exists()

    def test_unavailable_when_no_english_track(self, monkeypatch, tmp_path):
        # Used to count as "downloaded" although nothing was written.
        assert self._run(monkeypatch, tmp_path, lambda opts: {"requested_subtitles": None}) == SUBTITLES_UNAVAILABLE

    def test_failed_on_error(self, monkeypatch, tmp_path):
        def boom(opts):
            raise yt_dlp.utils.DownloadError("Unable to download video subtitles for 'en': HTTP Error 429")

        assert self._run(monkeypatch, tmp_path, boom) == SUBTITLES_FAILED

    def test_failed_when_requested_but_not_written(self, monkeypatch, tmp_path):
        info = {"requested_subtitles": {"en": {"ext": "vtt", "filepath": str(tmp_path / "v.en.vtt")}}}
        assert self._run(monkeypatch, tmp_path, lambda opts: info) == SUBTITLES_FAILED

    def test_no_exact_en_filter_passed(self, monkeypatch, tmp_path):
        seen = {}

        def capture(opts):
            seen.update(opts)
            return {}

        self._run(monkeypatch, tmp_path, capture)
        assert "subtitleslangs" not in seen
        assert seen["writesubtitles"] and seen["writeautomaticsub"]


class TestSubtitleFailureIsNotFatal:
    """A subtitle 429 must not fail the video: yt-dlp's real _write_subtitles,
    with the HTTP request replaced by one that answers 429."""

    def _ydl(self, tmp_path, ignoreerrors=False):
        return _english_subtitles_ydl({
            "quiet": True, "writesubtitles": True, "writeautomaticsub": True,
            "ignoreerrors": ignoreerrors, "outtmpl": str(tmp_path / "v.%(ext)s"),
        })

    def _info(self):
        return {
            "id": "x", "title": "t", "ext": "mp4",
            "requested_subtitles": {"en-US": {"ext": "vtt", "url": "https://example.com/en-US.vtt"}},
        }

    def test_429_becomes_a_warning(self, tmp_path, monkeypatch):
        ydl = self._ydl(tmp_path)

        def answer_429(*a, **kw):
            raise yt_dlp.utils.DownloadError("HTTP Error 429: Too Many Requests", (None, None, None))

        monkeypatch.setattr(ydl, "dl", answer_429)
        info = self._info()
        assert ydl._write_subtitles(info, str(tmp_path / "v.mp4")) == []  # no file, no exception
        assert normalise_subtitle_names(info) == []
        assert ydl.params["ignoreerrors"] is False  # restored: other errors stay fatal

    def test_success_still_writes(self, tmp_path, monkeypatch):
        ydl = self._ydl(tmp_path)

        def write(filename, info, subtitle=False):
            Path(filename).write_text("WEBVTT")

        monkeypatch.setattr(ydl, "dl", write)
        info = self._info()
        assert len(ydl._write_subtitles(info, str(tmp_path / "v.mp4"))) == 1
        assert normalise_subtitle_names(info) == [str(tmp_path / "v.en.vtt")]

    def test_plain_youtubedl_would_fail(self, tmp_path, monkeypatch):
        # The behaviour this replaces: stock yt-dlp raises and the download fails.
        ydl = yt_dlp.YoutubeDL({"quiet": True, "writesubtitles": True, "ignoreerrors": False,
                                "outtmpl": str(tmp_path / "v.%(ext)s")})

        def answer_429(*a, **kw):
            raise yt_dlp.utils.DownloadError("HTTP Error 429: Too Many Requests", (None, None, None))

        monkeypatch.setattr(ydl, "dl", answer_429)
        with pytest.raises(yt_dlp.utils.DownloadError, match="Unable to download video subtitles"):
            ydl._write_subtitles(self._info(), str(tmp_path / "v.mp4"))

    def test_subtitle_only_run_reports_failed(self, tmp_path, monkeypatch):
        # With the error now a warning, a subtitle-only run still says "failed",
        # because no file was written.
        info = {"requested_subtitles": {"en": {"ext": "vtt"}}}

        class _FakeYDL:
            def __init__(self, opts):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def extract_info(self, url, download=True):
                return info

        monkeypatch.setattr(ys.yt_dlp, "YoutubeDL", _FakeYDL)
        assert YtdlpService().download_subtitles_only("https://youtu.be/x", str(tmp_path / "v")) == SUBTITLES_FAILED


class _RecordingYDL:
    """Stands in for yt_dlp.YoutubeDL: records which class was built."""
    built = []

    def __init__(self, opts):
        self.params = opts
        type(self).built.append(type(self))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=True):
        return {}


class TestOverridesAreRobust:
    def test_extra_arguments_pass_through(self, monkeypatch):
        seen = {}

        class FutureYDL(_RecordingYDL):
            def process_subtitles(self, video_id, normal, auto, new_flag=None):
                seen["process"] = (video_id, new_flag, self.params["subtitleslangs"])
                return "p"

            def _write_subtitles(self, info_dict, filename, new_flag=None):
                seen["write"] = (filename, new_flag)
                return "w"

        monkeypatch.setattr(ys.yt_dlp, "YoutubeDL", FutureYDL)
        ydl = _english_subtitles_ydl({"writesubtitles": True, "writeautomaticsub": True})
        assert ydl.process_subtitles("vid", None, _tracks("en-US"), new_flag=1) == "p"
        assert seen["process"] == ("vid", 1, ["en\\-US"])
        assert ydl._write_subtitles({}, "f.mp4", new_flag=2) == "w"
        assert seen["write"] == ("f.mp4", 2)

    def test_missing_methods_fall_back_to_plain_class(self, monkeypatch, caplog):
        class FutureYDL(_RecordingYDL):
            pass

        monkeypatch.setattr(ys.yt_dlp, "YoutubeDL", FutureYDL)
        ys._warned.clear()
        with caplog.at_level("WARNING"):
            ydl = _english_subtitles_ydl({})
        assert type(ydl) is FutureYDL
        assert len([r for r in caplog.records if "yt-dlp has no" in r.message]) == 2

    def test_subtitles_off_uses_plain_class(self, monkeypatch, tmp_path):
        class PlainYDL(_RecordingYDL):
            built = []

            def process_subtitles(self, *a, **kw):
                return None

            def _write_subtitles(self, *a, **kw):
                return []

        monkeypatch.setattr(ys.yt_dlp, "YoutubeDL", PlainYDL)
        service = YtdlpService()
        service.download_video("https://youtu.be/x", str(tmp_path / "v"), subtitles_enabled=False)
        assert PlainYDL.built == [PlainYDL]
        service.download_video("https://youtu.be/x", str(tmp_path / "v"), subtitles_enabled=True)
        assert PlainYDL.built[-1] is not PlainYDL and issubclass(PlainYDL.built[-1], PlainYDL)


class TestFailureCauseIsReported:
    def test_429_named_in_result_and_log(self, monkeypatch, tmp_path, caplog):
        message = "Unable to download video subtitles for 'en-US': HTTP Error 429: Too Many Requests"

        class FakeYDL(_RecordingYDL):
            def extract_info(self, url, download=True):
                self.params["logger"].warning(message)
                return {"requested_subtitles": {"en-US": {"ext": "vtt"}}}

        monkeypatch.setattr(ys.yt_dlp, "YoutubeDL", FakeYDL)
        with caplog.at_level("WARNING"):
            result = YtdlpService().download_subtitles_only("https://youtu.be/x", str(tmp_path / "v"))
        assert result == SUBTITLES_FAILED
        assert "HTTP Error 429: Too Many Requests" in result.cause
        assert any("wrote no file" in r.message and "HTTP Error 429" in r.message for r in caplog.records)


class TestChannelRunStopsAfterRepeatedFailures:
    @pytest.fixture
    async def run(self, monkeypatch, tmp_path):
        from datetime import date

        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
        from sqlalchemy.pool import StaticPool

        import app.database as database
        import app.routers.channels as channels_router
        import app.utils.rate_limiter as rate_limiter
        from app.database import Base
        from app.models import Channel, Video
        from app.services.notification_service import NotificationService

        eng = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                  connect_args={"check_same_thread": False})
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
        monkeypatch.setattr(database, "async_session", maker)

        async def no_wait():
            return None

        monkeypatch.setattr(rate_limiter, "wait_for_rate_limit", no_wait)
        events = []

        async def fake_broadcast(event, payload):
            events.append((event, payload))

        monkeypatch.setattr(NotificationService, "broadcast", staticmethod(fake_broadcast))

        async def go(outcomes):
            async with maker() as db:
                ch = Channel(channel_id="c", channel_name="Chan", channel_url="u", platform="youtube")
                db.add(ch)
                await db.commit()
                for i in range(len(outcomes)):
                    path = tmp_path / f"v{i}.mp4"
                    path.write_text("x")
                    db.add(Video(channel_id=ch.id, video_id=f"v{i}", title=f"v{i}", status="completed",
                                 file_path=str(path), season=1, episode=i + 1,
                                 upload_date=date(2025, 1, i + 1)))
                await db.commit()
                cid = ch.id
            calls = []
            queue = list(outcomes)

            def fake_download(self, url, base, platform):
                calls.append(url)
                return ys.SubtitleOutcome(queue.pop(0), "HTTP Error 429")

            monkeypatch.setattr(YtdlpService, "download_subtitles_only", fake_download)
            await channels_router._download_channel_subtitles(cid, "Chan")
            return calls, events

        yield go
        await eng.dispose()

    async def test_stops_after_five_in_a_row(self, run):
        calls, events = await run([SUBTITLES_FAILED] * 8)
        assert len(calls) == 5
        message = events[-1][1]["message"]
        assert "Stopped early" in message and "try again later" in message
        assert "5 failed" in message and "0 downloaded" in message

    async def test_scattered_failures_do_not_stop(self, run):
        pattern = [SUBTITLES_FAILED] * 4 + [SUBTITLES_DOWNLOADED] + [SUBTITLES_FAILED] * 4 + [SUBTITLES_UNAVAILABLE]
        calls, events = await run(pattern)
        assert len(calls) == 10
        message = events[-1][1]["message"]
        assert "Stopped early" not in message and "8 failed" in message and "1 downloaded" in message
