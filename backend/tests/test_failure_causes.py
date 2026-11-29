import pytest

from app.services import ytdlp_updates
from app.services.ytdlp_service import _DownloadLogCapture
from app.utils.error_codes import (
    ERROR_CATALOG, YTDLP_CHALLENGE_MARKER, ErrorCode, classify_error,
)


def test_challenge_marker_is_outdated_plain_format_error_is_not():
    msg = f"ERROR: [youtube] abc: Requested format is not available {YTDLP_CHALLENGE_MARKER}"
    assert classify_error(msg) == ErrorCode.YTDLP_OUTDATED
    assert classify_error("[youtube] abc: n challenge solving failed: Some formats may be missing") == ErrorCode.YTDLP_OUTDATED
    assert classify_error("ERROR: [youtube] abc: Requested format is not available") == ErrorCode.FORMAT_UNAVAILABLE


def test_outdated_rows_are_retried_not_dropped():
    info = ERROR_CATALOG[ErrorCode.YTDLP_OUTDATED]
    assert info.retryable and not info.permanent


def test_dns_failure_is_network_error():
    msg = "ERROR: [download] Got error: [Errno -3] Temporary failure in name resolution. Giving up after 3 retries"
    assert classify_error(msg) == ErrorCode.NETWORK_ERROR
    for text in ("Name or service not known", "getaddrinfo failed", "nodename nor servname provided"):
        assert classify_error(text) == ErrorCode.NETWORK_ERROR


def test_age_gate_and_private_video_are_not_expired_cookies():
    assert classify_error(
        "ERROR: [youtube] abc: Sign in to confirm your age. This video may be inappropriate for some users."
    ) == ErrorCode.AGE_RESTRICTED
    assert classify_error(
        "ERROR: [youtube] abc: Video unavailable. This video is private. Sign in if you've been granted access to this video"
    ) == ErrorCode.VIDEO_PRIVATE
    assert classify_error("ERROR: [youtube] abc: Sign in to confirm you're not a bot") == ErrorCode.AUTH_EXPIRED


def test_offline_livestream_page():
    assert classify_error("ERROR: [youtube] DUr8pqFTZBA: Offline.") == ErrorCode.LIVESTREAM_SCHEDULED
    assert classify_error("ERROR: [youtube] abc: Unable to download: my offline sessions") != ErrorCode.LIVESTREAM_SCHEDULED
    assert classify_error("Offline Mode Tutorial") != ErrorCode.LIVESTREAM_SCHEDULED


def test_capture_adds_marker_after_challenge_warning():
    cap = _DownloadLogCapture()
    cap.warning('[youtube] abc: n challenge solving failed: Some formats may be missing.')
    out = cap.annotate("ERROR: [youtube] abc: Requested format is not available")
    assert YTDLP_CHALLENGE_MARKER in out
    assert classify_error(out) == ErrorCode.YTDLP_OUTDATED


def test_only_images_is_not_a_challenge_failure():
    msg = "ERROR: [youtube] abc: Only images are available for download"
    yt = _DownloadLogCapture("youtube")
    yt.warning("[youtube] abc: Only images are available for download")
    assert yt.annotate(msg) == msg
    assert classify_error(msg) != ErrorCode.YTDLP_OUTDATED


def test_non_youtube_challenge_warning_adds_nothing():
    cap = _DownloadLogCapture("rumble")
    cap.warning("n challenge solving failed: Some formats may be missing")
    msg = "ERROR: Requested format is not available"
    assert cap.annotate(msg) == msg
    assert classify_error(msg) == ErrorCode.FORMAT_UNAVAILABLE


def test_capture_without_warning_or_with_other_error_adds_nothing():
    cap = _DownloadLogCapture()
    msg = "ERROR: [youtube] abc: Requested format is not available"
    assert cap.annotate(msg) == msg
    cap.warning("[jsc] Error solving n challenge request using \"deno\" provider")
    other = "ERROR: Video unavailable"
    assert cap.annotate(other) == other


class _Resp:
    def __init__(self, version):
        self._v = version

    def raise_for_status(self):
        pass

    def json(self):
        return {"info": {"version": self._v}}


def _fake_client(calls, version=None, fail=False):
    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            calls.append(url)
            if fail:
                raise RuntimeError("offline")
            return _Resp(version)

    return _Client


@pytest.fixture(autouse=True)
def _reset_cache():
    ytdlp_updates._cache = None
    yield
    ytdlp_updates._cache = None


async def test_newer_version_detected_and_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(ytdlp_updates, "_installed_version", lambda: "2026.11.9")
    monkeypatch.setattr(ytdlp_updates.httpx, "AsyncClient", _fake_client(calls, "2026.11.23"))
    assert await ytdlp_updates.newer_ytdlp_available() == "2026.11.23"
    assert await ytdlp_updates.newer_ytdlp_available() == "2026.11.23"
    assert len(calls) == 1


async def test_same_or_older_version_is_none(monkeypatch):
    monkeypatch.setattr(ytdlp_updates, "_installed_version", lambda: "2026.11.23")
    monkeypatch.setattr(ytdlp_updates.httpx, "AsyncClient", _fake_client([], "2026.11.23"))
    assert await ytdlp_updates.newer_ytdlp_available() is None


async def test_failure_returns_none_and_is_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(ytdlp_updates.httpx, "AsyncClient", _fake_client(calls, fail=True))
    assert await ytdlp_updates.newer_ytdlp_available() is None
    assert await ytdlp_updates.newer_ytdlp_available() is None
    assert len(calls) == 1


async def test_cache_expires_after_twelve_hours(monkeypatch):
    calls = []
    monkeypatch.setattr(ytdlp_updates, "_installed_version", lambda: "2026.1.1")
    monkeypatch.setattr(ytdlp_updates.httpx, "AsyncClient", _fake_client(calls, "2026.11.23"))
    await ytdlp_updates.newer_ytdlp_available()
    checked_at, value = ytdlp_updates._cache
    ytdlp_updates._cache = (checked_at - ytdlp_updates.CACHE_SECONDS - 1, value)
    await ytdlp_updates.newer_ytdlp_available()
    assert len(calls) == 2
