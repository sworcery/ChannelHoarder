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
            raise yt_dlp.utils.DownloadError("HTTP Error 429: Too Many Requests")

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
            raise yt_dlp.utils.DownloadError("HTTP Error 429: Too Many Requests")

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
