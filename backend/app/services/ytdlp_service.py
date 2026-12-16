import atexit
import logging
import re
import shutil
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import yt_dlp

from app.config import settings
from app.services import rumble_fallback
from app.utils.error_codes import YTDLP_CHALLENGE_MARKER

logger = logging.getLogger(__name__)

# Scans, downloads and quick downloads all go through yt-dlp, so patch once here.
rumble_fallback.install()

# SponsorBlock segment categories to mark/remove. The default set covers the
# least-controversial promotional segments; intro/outro/filler are left out so
# wanted content isn't cut.
_SPONSORBLOCK_CATEGORIES = ["sponsor", "selfpromo", "interaction"]

# What download_subtitles_only reports.
SUBTITLES_DOWNLOADED = "downloaded"
SUBTITLES_UNAVAILABLE = "unavailable"
SUBTITLES_FAILED = "failed"


class SubtitleOutcome(str):
    """One of the SUBTITLES_* strings, plus the cause when it failed."""

    def __new__(cls, value: str, cause: str | None = None):
        obj = super().__new__(cls, value)
        obj.cause = cause
        return obj


def _is_english(lang: str) -> bool:
    return lang == "en" or lang.startswith("en-")


def _english_rank(lang: str, preferred: tuple[str, ...]) -> tuple[int, str]:
    return (preferred.index(lang) if lang in preferred else len(preferred), lang)


def pick_english_subtitle_lang(normal: dict | None, automatic: dict | None) -> str | None:
    """Choose one English subtitle track, or None if there is none.

    YouTube labels English tracks `en`, `en-US`, `en-GB`, and so on, and an
    exact "en" match misses the regional ones. Uploaded subtitles win over
    automatic captions. Among automatic captions, `en-orig` (the speech
    recognition of an English video) beats `en`, which may be a machine
    translation of another language.
    """
    for tracks, preferred in (
        (normal, ("en", "en-US", "en-GB")),
        (automatic, ("en-orig", "en", "en-US", "en-GB")),
    ):
        english = [lang for lang in (tracks or {}) if _is_english(lang)]
        if english:
            return min(english, key=lambda lang: _english_rank(lang, preferred))
    return None


_english_ydl_classes: dict[type, type] = {}


def _english_subtitles_ydl(opts: dict):
    """A YoutubeDL that downloads at most one English subtitle track.

    Built from whatever yt_dlp.YoutubeDL is at call time, so tests that replace
    it with a fake keep working.
    """
    base = yt_dlp.YoutubeDL
    if not isinstance(base, type):
        return base(opts)
    cls = _english_ydl_classes.get(base)
    if cls is None:
        # These override yt-dlp internals. Take whatever arguments yt-dlp passes,
        # and wrap only the methods that exist: if a future yt-dlp changes them,
        # downloads fall back to plain yt-dlp behaviour instead of breaking.
        def process_subtitles(self, *args, **kwargs):
            normal, automatic = None, None
            if len(args) >= 3:
                normal, automatic = args[1], args[2]
            elif "normal_subtitles" in kwargs and "automatic_captions" in kwargs:
                normal, automatic = kwargs["normal_subtitles"], kwargs["automatic_captions"]
            else:
                _warn_once("process_subtitles arguments changed; using yt-dlp's own subtitle choice")
                return base.process_subtitles(self, *args, **kwargs)
            lang = pick_english_subtitle_lang(
                normal if self.params.get("writesubtitles") else None,
                automatic if self.params.get("writeautomaticsub") else None,
            )
            if lang is None:
                return None
            saved = self.params.get("subtitleslangs")
            self.params["subtitleslangs"] = [re.escape(lang)]
            try:
                return base.process_subtitles(self, *args, **kwargs)
            finally:
                self.params["subtitleslangs"] = saved

        def _write_subtitles(self, *args, **kwargs):
            # A subtitle that can't be fetched (YouTube answers subtitle requests
            # with HTTP 429 long before it limits videos) must not fail the whole
            # download. ignoreerrors=True is yt-dlp's own "warn and go on" for
            # this step; it is set only while subtitles are written, so video and
            # format errors stay fatal.
            saved = self.params.get("ignoreerrors")
            self.params["ignoreerrors"] = True
            try:
                return base._write_subtitles(self, *args, **kwargs)
            finally:
                self.params["ignoreerrors"] = saved

        overrides = {}
        for name, func in (("process_subtitles", process_subtitles), ("_write_subtitles", _write_subtitles)):
            if callable(getattr(base, name, None)):
                overrides[name] = func
            else:
                _warn_once(f"yt-dlp has no {name}; English subtitle handling for it is off")
        cls = _english_ydl_classes[base] = type("EnglishSubtitlesYDL", (base,), overrides) if overrides else base
    return cls(opts)


_warned: set[str] = set()


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        logger.warning(message)


def normalise_subtitle_names(info: dict | None) -> list[str]:
    """Rename downloaded `<base>.en-US.vtt` (etc.) to `<base>.en.vtt`.

    Everything else (the "already has subtitles" check, moves, renames, deletes
    and media servers) looks for `.en.<ext>`. Returns the subtitle paths now on disk.
    """
    paths = []
    for lang, sub in ((info or {}).get("requested_subtitles") or {}).items():
        path, ext = sub.get("filepath"), sub.get("ext")
        if not path or not ext or not Path(path).exists():
            continue
        suffix = f".{lang}.{ext}"
        if lang != "en" and path.endswith(suffix):
            target = path[: -len(suffix)] + f".en.{ext}"
            try:
                Path(path).replace(target)
                sub["filepath"] = path = target
            except OSError as e:
                # Never fail a finished video over its subtitle file: keep the regional
                # name; "Download Missing Subtitles" can try again later.
                logger.warning("Could not rename subtitle %s to %s: %s", path, target, e)
        paths.append(path)
    return paths


_impersonate_target = None
_impersonate_checked = False
_impersonate_lock = threading.Lock()


def _get_impersonate_target():
    """Return an ImpersonateTarget for Firefox if curl_cffi is available and compatible, else None.

    Firefox (not Chrome) to match the cookie exporter, which only reads Firefox: a
    Cloudflare cf_clearance token is bound to the browser that solved the challenge,
    so the impersonated TLS fingerprint and the exported cookies must be the same
    browser family for authenticated (e.g. Rumble) requests to validate.
    """
    global _impersonate_target, _impersonate_checked
    if _impersonate_checked:
        return _impersonate_target
    with _impersonate_lock:
        if _impersonate_checked:
            return _impersonate_target
        _impersonate_checked = True
        try:
            from yt_dlp.networking._curlcffi import CurlCFFIRH  # noqa: F401
            from yt_dlp.networking.impersonate import ImpersonateTarget
            _impersonate_target = ImpersonateTarget.from_str("firefox")
            logger.info("Browser impersonation available (curl_cffi)")
        except (ImportError, ValueError, TypeError) as e:
            logger.warning("Browser impersonation unavailable: %s", e)
            _impersonate_target = None
    return _impersonate_target


# A curl_cffi request that fails to reach the host (DNS/connection error) can leave
# libcurl's heap state corrupted; the NEXT curl_cffi use in the process then aborts
# with "double free or corruption". Both our Rumble page scrape and yt-dlp's
# impersonated (non-YouTube) extractor use curl_cffi, so after a curl_cffi network
# failure we briefly stop re-entering curl_cffi and let the scan retry next tick.
_curlcffi_cooldown_until = 0.0
_CURLCFFI_COOLDOWN_SECONDS = 120


def _curlcffi_cooling_down() -> bool:
    return time.monotonic() < _curlcffi_cooldown_until


def _trip_curlcffi_cooldown(reason: str) -> None:
    global _curlcffi_cooldown_until
    _curlcffi_cooldown_until = time.monotonic() + _CURLCFFI_COOLDOWN_SECONDS
    logger.warning(
        "curl_cffi network failure (%s); pausing curl_cffi use for %ds to avoid a "
        "native heap-corruption crash", reason, _CURLCFFI_COOLDOWN_SECONDS,
    )


def _is_curlcffi_connection_error(e: Exception) -> bool:
    """True when a request never reached the host (DNS/connect/timeout/SSL-connect).
    curl_cffi errors carry the libcurl error code; also match on the message."""
    code = getattr(e, "code", None)
    try:
        if code is not None and int(code) in (5, 6, 7, 28, 35):
            return True
    except (TypeError, ValueError):
        pass
    msg = str(e).lower()
    return any(s in msg for s in (
        "could not resolve host", "couldn't resolve", "failed to connect",
        "could not connect", "connection refused", "connection reset",
    ))


_cookie_cache_path: str | None = None
_cookie_cache_mtime: float = 0.0
_cookie_cache_lock = threading.Lock()


def _cleanup_cookie_cache():
    global _cookie_cache_path
    if _cookie_cache_path:
        try:
            Path(_cookie_cache_path).unlink(missing_ok=True)
        except Exception:
            pass


atexit.register(_cleanup_cookie_cache)


def channel_avatar_url(info: dict | None) -> str | None:
    """Channel avatar URL from yt-dlp channel info.

    yt-dlp leaves 'thumbnail' unset for YouTube channels; the avatar is only in
    'thumbnails', as square entries next to the wide banner ones.
    """
    if not info:
        return None
    if info.get("thumbnail"):
        return info["thumbnail"]
    thumbnails = info.get("thumbnails") or []
    square = [t for t in thumbnails if t.get("url") and t.get("width") and t.get("width") == t.get("height")]
    if square:
        return max(square, key=lambda t: t["width"])["url"]
    for thumb in thumbnails:
        if thumb.get("id") == "avatar_uncropped" and thumb.get("url"):
            return thumb["url"]
    return None


class ChannelListingError(Exception):
    """A channel's video listing could not be read (as opposed to being empty)."""


class VideoListing(list):
    """A video list that also records which YouTube tabs could not be read."""

    def __init__(self, items=(), failed_tabs=()):
        super().__init__(items)
        self.failed_tabs = list(failed_tabs)


class _ErrorCapture:
    """yt-dlp logger that remembers errors (ignoreerrors hides them) and forwards
    everything to the module logger."""

    def __init__(self):
        self.errors: list[str] = []

    def debug(self, msg):
        logger.debug("yt-dlp: %s", msg)

    def info(self, msg):
        logger.debug("yt-dlp: %s", msg)

    def warning(self, msg):
        logger.warning("yt-dlp: %s", msg)

    def error(self, msg):
        logger.warning("yt-dlp: %s", msg)
        self.errors.append(str(msg))


class _SubtitleLogCapture(_ErrorCapture):
    """Logger for a subtitles-only run: remembers the last warning or error, which
    names why a subtitle wasn't written (e.g. "HTTP Error 429: Too Many Requests")."""

    def __init__(self):
        super().__init__()
        self.last_problem: str | None = None

    def warning(self, msg):
        super().warning(msg)
        self.last_problem = str(msg)

    def error(self, msg):
        super().error(msg)
        self.last_problem = str(msg)


_CHALLENGE_WARNING_MARKERS =("n challenge solving failed", "error solving n challenge")
_NO_FORMAT_MARKERS = ("requested format is not available", "no video formats found", "only images are available")


class _DownloadLogCapture(_ErrorCapture):
    """Download logger that also remembers yt-dlp's warnings, so a no-formats failure
    can be traced to a broken YouTube challenge solver instead of the format setting."""

    def __init__(self, platform: str = "youtube"):
        super().__init__()
        self.platform = platform
        self.challenge_failed = False

    def warning(self, msg):
        super().warning(msg)
        text = str(msg).lower()
        if any(m in text for m in _CHALLENGE_WARNING_MARKERS):
            self.challenge_failed = True

    def annotate(self, message: str) -> str:
        """The error message, with the challenge marker added when a no-formats failure
        came with a challenge-solver warning in the same attempt."""
        lowered = message.lower()
        if (self.platform == "youtube" and self.challenge_failed and YTDLP_CHALLENGE_MARKER not in message
                and any(m in lowered for m in _NO_FORMAT_MARKERS)):
            return f"{message} {YTDLP_CHALLENGE_MARKER}"
        return message


def _tab_absent(message: str) -> bool:
    """True when an error only means the channel has no such tab, e.g. "This
    channel does not have a shorts tab". "The channel does not exist" is NOT this."""
    return re.search(r"does not have an? \w+ tab", message, re.IGNORECASE) is not None


class YtdlpService:
    """Wrapper for all yt-dlp interactions."""

    def get_channel_info(self, url: str, platform: str = "youtube") -> dict | None:
        """Fetch channel metadata without downloading."""
        from app.utils.platform_utils import is_playlist_url

        opts = self._base_opts(platform=platform)

        if is_playlist_url(url):
            # Playlists fail with playlist_items: "0" (triggers tab extraction/404)
            # Use extract_flat: "in_playlist" and grab metadata from results
            opts.update({
                "extract_flat": "in_playlist",
                "playlistend": 1,
            })
        elif platform == "youtube":
            opts.update({
                "extract_flat": True,
                "playlist_items": "0",
            })
        else:
            # Non-YouTube extractors often don't return channel metadata with
            # playlist_items: "0". Fetch one entry so yt-dlp can derive it.
            opts.update({
                "extract_flat": "in_playlist",
                "playlistend": 1,
            })

        # Non-YouTube extraction uses curl_cffi (impersonate). Skip it while cooling
        # down from a network failure so we don't re-enter curl_cffi on a corrupted heap.
        if platform != "youtube" and _curlcffi_cooling_down():
            logger.info("Skipping channel-info extraction for %s (curl_cffi network cooldown)", url)
            return None

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if platform == "rumble":
                    info = self._augment_rumble_channel_info(info, url)
                return info
        except Exception as e:
            logger.error("Failed to get channel info for %s: %s", url, e)
            # A network failure here can corrupt curl_cffi's heap; trip the cooldown so
            # the scrape fallback below (also curl_cffi) is skipped rather than crashing.
            if _is_curlcffi_connection_error(e):
                _trip_curlcffi_cooldown(str(e))
            # Rumble's extractor often fails or returns nothing usable; fall back
            # to scraping the channel page for name/art/description.
            if platform == "rumble":
                scraped = self._scrape_rumble_channel_info(url)
                if scraped.get("title"):
                    logger.info("Using scraped Rumble channel info for %s", url)
                    scraped.setdefault("channel", scraped["title"])
                    return scraped
            raise ValueError(f"yt-dlp could not extract channel info: {e}") from e
        finally:
            self._cleanup_cookie_tmp(opts)

    def get_channel_video_list(self, channel_url: str, platform: str = "youtube", tab: str = "videos") -> list[dict]:
        """Get flat list of videos from a specific channel tab.

        tab: "videos" (default), "shorts", or "streams". Non-YouTube platforms
        only support "videos".
        """
        from app.utils.platform_utils import get_channel_tab_url, get_channel_videos_url

        opts = self._base_opts(platform=platform)
        capture = _ErrorCapture()
        opts.update({
            "extract_flat": "in_playlist",
            "ignoreerrors": True,
            "quiet": False,
            "logger": capture,
        })

        # Resolve URL for the requested tab
        if platform == "youtube" and tab != "videos":
            target_url = get_channel_tab_url(platform, channel_url, tab)
            if not target_url:
                return []
        else:
            target_url = get_channel_videos_url(platform, channel_url)

        logger.info("Fetching %s list from: %s", tab, target_url)

        # Rumble's yt-dlp channel extractor is unreliable - depending on the
        # channel's page layout it returns 0 videos, or a partial list with no IDs
        # (which the scan then drops). Scrape the channel page directly first; it
        # reliably returns the full list. Fall back to yt-dlp only if it fails.
        if platform == "rumble":
            scraped = self._scrape_rumble_channel(channel_url, tab)
            if scraped:
                return scraped

        # Non-YouTube extraction uses curl_cffi (impersonate). Skip it while cooling
        # down from a network failure so we don't re-enter curl_cffi on a corrupted heap.
        if platform != "youtube" and _curlcffi_cooling_down():
            logger.info("Skipping yt-dlp extraction for %s (curl_cffi network cooldown)", target_url)
            raise ChannelListingError("network cooldown after a connection failure; try again later")

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(target_url, download=False)
                if not info:
                    logger.warning("yt-dlp returned None for %s", target_url)
                    message = "; ".join(capture.errors) or "yt-dlp returned nothing"
                    if capture.errors and all(_tab_absent(m) for m in capture.errors):
                        return []  # the channel simply has no such tab
                    raise ChannelListingError(f"{tab} tab: {message}")
                entries = list(info.get("entries", []))
                # Filter out None entries (failed extractions) and tag each with source tab
                raw_count = len(entries)
                entries = [e for e in entries if e is not None]
                if raw_count > 0 and not entries:
                    logger.warning("All %d entries were None (extraction failures) for %s", raw_count, target_url)
                    if platform != "youtube":
                        rescued = self._get_channel_video_list_full(target_url, platform, tab)
                        if rescued:
                            return rescued
                    raise ChannelListingError(f"{tab} tab: every entry failed to extract")
                for entry in entries:
                    entry["_source_tab"] = tab
                logger.info("Found %d entries in %s tab for %s", len(entries), tab, target_url)

                # Non-YouTube: retry without extract_flat if flat extraction returned nothing
                if not entries and platform != "youtube":
                    logger.info("Flat extraction returned 0 entries for %s, retrying with full extraction", target_url)
                    return self._get_channel_video_list_full(target_url, platform, tab)

                return entries
        except ChannelListingError:
            raise
        except Exception as e:
            # /shorts and /streams tabs can 404 on channels that don't have them
            if _tab_absent(str(e)):
                logger.info("Channel has no %s tab: %s", tab, e)
                return []
            logger.warning("Failed to fetch %s tab: %s", tab, e)
            raise ChannelListingError(f"{tab} tab: {e}") from e
        finally:
            self._cleanup_cookie_tmp(opts)

    def _get_channel_video_list_full(self, target_url: str, platform: str, tab: str) -> list[dict]:
        """Fallback: fetch video list without extract_flat for platforms where flat extraction fails."""
        opts = self._base_opts(platform=platform)
        opts.update({
            "ignoreerrors": True,
            "skip_download": True,
            "quiet": False,
            "playlistend": 200,
        })
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(target_url, download=False)
                if not info:
                    raise ChannelListingError(f"{tab} tab: full extraction returned nothing")
                entries = list(info.get("entries", []))
                entries = [e for e in entries if e is not None]
                for entry in entries:
                    entry["_source_tab"] = tab
                    # Full extraction sets "url" to the (expiring) media URL; the scan
                    # stores "url" as the video's source_url, so use the page URL.
                    if entry.get("webpage_url"):
                        entry["url"] = entry["webpage_url"]
                        entry["_full_extraction"] = True
                    if not entry.get("id") and not entry.get("video_id") and entry.get("webpage_url"):
                        from urllib.parse import urlparse
                        path = urlparse(entry["webpage_url"]).path.strip("/")
                        if path:
                            entry["id"] = path.split(".")[0] if "." in path else path
                logger.info("Full extraction found %d entries for %s", len(entries), target_url)
                return entries
        except ChannelListingError:
            raise
        except Exception as e:
            logger.warning("Full extraction also failed for %s: %s", target_url, e)
            raise ChannelListingError(f"{tab} tab: full extraction failed: {e}") from e
        finally:
            self._cleanup_cookie_tmp(opts)

    @staticmethod
    def _load_cookies_for_domain(domain_substr: str) -> dict:
        """Load cookies for a domain from the app's cookies.txt (Netscape format)
        as a name->value dict for curl_cffi, so the Rumble scrape uses the same
        authentication as downloads (e.g. for premium content). Empty if none."""
        if not settings.has_cookies:
            return {}
        import http.cookiejar
        try:
            jar = http.cookiejar.MozillaCookieJar(str(settings.cookies_path))
            jar.load(ignore_discard=True, ignore_expires=True)
            return {c.name: c.value for c in jar if domain_substr in (c.domain or "")}
        except Exception as e:
            logger.warning("Could not load %s cookies for scrape: %s", domain_substr, e)
            return {}

    @staticmethod
    def _get_cookie_user_agent() -> str | None:
        """Return the browser User-Agent captured at cookie-export time, embedded as a
        '# User-Agent:' comment near the top of cookies.txt. A Cloudflare cf_clearance
        token is bound to the exact UA (browser and version) that solved the challenge,
        so requests replaying those cookies must send this UA verbatim. None if absent.
        """
        if not settings.has_cookies:
            return None
        try:
            with open(settings.cookies_path, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("# User-Agent:"):
                        return line.split(":", 1)[1].strip() or None
                    # The comment sits above the cookie rows; stop at the first real one.
                    if line.strip() and not line.startswith("#"):
                        break
        except OSError:
            return None
        return None

    @staticmethod
    def _parse_rumble_video_hrefs(html: str) -> list[str]:
        """Extract channel video hrefs (e.g. /v3pyn3g-title.html) from a Rumble
        channel page. Uses the embedded JSON 'relative_url' field, which is scoped
        to the channel's own videos (sidebar/recommended use different markup), and
        preserves order while de-duplicating.

        The slug is matched as "anything up to .html" rather than a restricted
        character class: Rumble derives slugs from titles, so any title containing
        a period (an ellipsis, an abbreviation, a decimal) yields a dotted slug
        like /v7d2q7k-i-was-not-prepared-for-this...html. A [a-z0-9-]+ slug pattern
        silently skipped those, dropping the majority of a channel's videos.
        The /v<id>- prefix still excludes non-video links such as /c/<channel>.
        """
        import re
        ordered = {}
        for href in re.findall(r'"relative_url":"(/v[0-9a-z]+-[^"]*?\.html)"', html):
            ordered.setdefault(href, None)
        return list(ordered)

    def _scrape_rumble_channel(self, channel_url: str, tab: str = "videos") -> list[dict]:
        """Fallback for Rumble channels whose page layout yt-dlp's RumbleChannel
        extractor returns 0 videos for. Pages through the channel and emits entries
        in the same shape yt-dlp's flat extraction would (id derived from the URL
        slug, ie_key 'Rumble'), so the rest of the scan pipeline is unchanged."""
        if _curlcffi_cooling_down():
            logger.info("Skipping Rumble scrape for %s (curl_cffi network cooldown)", channel_url)
            return []
        try:
            from curl_cffi import requests as cffi_requests
        except ImportError:
            logger.warning("curl_cffi unavailable; cannot scrape Rumble channel %s", channel_url)
            return []

        base = channel_url.split("?")[0].rstrip("/")
        cookies = self._load_cookies_for_domain("rumble")
        # Impersonate Firefox and replay the exact UA captured at cookie-export time,
        # so a Firefox-issued cf_clearance token (bound to browser + version) validates.
        ua = self._get_cookie_user_agent()
        headers = {"User-Agent": ua} if ua else None
        entries: list[dict] = []
        seen: set[str] = set()
        # Pagination normally ends naturally (404, or a page with no new hrefs).
        # This cap is only a runaway backstop: at ~25 videos/page it allows ~5000
        # videos, since large channels legitimately run past 100 pages.
        for page in range(1, 201):
            try:
                resp = cffi_requests.get(f"{base}?page={page}", impersonate="firefox",
                                         timeout=30, cookies=cookies, headers=headers)
            except Exception as e:
                if _is_curlcffi_connection_error(e):
                    _trip_curlcffi_cooldown(str(e))
                else:
                    logger.warning("Rumble scrape error on %s page %d: %s", base, page, e)
                break
            if resp.status_code == 404:
                break
            fresh = [h for h in self._parse_rumble_video_hrefs(resp.text) if h not in seen]
            if not fresh:
                break
            for href in fresh:
                seen.add(href)
                full_url = "https://rumble.com" + href
                slug = href.lstrip("/")
                vid_id = slug.split(".")[0] if "." in slug else slug
                entries.append({
                    "id": vid_id,
                    "url": full_url,
                    "webpage_url": full_url,
                    "ie_key": "Rumble",
                    "_type": "url",
                    "_source_tab": tab,
                })
        logger.info("Rumble channel scrape found %d videos for %s", len(entries), base)
        return entries

    def _scrape_rumble_channel_info(self, channel_url: str) -> dict:
        """Scrape channel name, avatar/art, and description from a Rumble channel
        page, for channels where yt-dlp returns no usable channel metadata."""
        import re
        if _curlcffi_cooling_down():
            logger.info("Skipping Rumble channel-info scrape for %s (curl_cffi network cooldown)", channel_url)
            return {}
        try:
            from curl_cffi import requests as cffi_requests
        except ImportError:
            return {}
        ua = self._get_cookie_user_agent()
        try:
            html = cffi_requests.get(
                channel_url.split("?")[0], impersonate="firefox", timeout=30,
                cookies=self._load_cookies_for_domain("rumble"),
                headers={"User-Agent": ua} if ua else None,
            ).text
        except Exception as e:
            if _is_curlcffi_connection_error(e):
                _trip_curlcffi_cooldown(str(e))
            else:
                logger.warning("Rumble channel-info scrape failed for %s: %s", channel_url, e)
            return {}
        return self._parse_rumble_channel_info(html)

    @staticmethod
    def _parse_rumble_channel_info(html: str) -> dict:
        """Extract channel name, avatar/art, and description from Rumble channel
        page HTML."""
        import re
        info: dict = {}
        name = (re.search(r'class="channel-header--title[^"]*"[^>]*>([^<]+)<', html)
                or re.search(r'<h1[^>]*>\s*([^<]{2,80})\s*</h1>', html))
        if name:
            info["title"] = name.group(1).strip()
        img_tag = re.search(r'<img[^>]*channel-header--img[^>]*>', html)
        if img_tag:
            src = re.search(r'src="([^"]+)"', img_tag.group(0))
            if src:
                info["thumbnail"] = src.group(1)
        banner = re.search(r'channel-header--backsplash[^>]*>\s*<img[^>]+src="([^"]+)"', html)
        if banner:
            info["banner_url"] = banner.group(1)
        title_tag = re.search(r'<title>(.*?)</title>', html, re.DOTALL)
        if title_tag:
            desc = re.sub(r'\s*-\s*Rumble\s*$', '', title_tag.group(1).strip())
            # Skip when the page title is just the channel name (no real tagline).
            if desc and desc != info.get("title"):
                info["description"] = desc
        return info

    def _augment_rumble_channel_info(self, info: dict | None, channel_url: str) -> dict:
        """Fill in missing Rumble channel name/art/description by scraping the page."""
        info = info or {}
        if (info.get("channel") or info.get("uploader") or info.get("title")) and info.get("thumbnail"):
            return info
        scraped = self._scrape_rumble_channel_info(channel_url)
        if not info.get("title") and scraped.get("title"):
            info["title"] = scraped["title"]
        if not info.get("channel") and scraped.get("title"):
            info["channel"] = scraped["title"]
        if not info.get("thumbnail") and scraped.get("thumbnail"):
            info["thumbnail"] = scraped["thumbnail"]
        if not info.get("banner_url") and scraped.get("banner_url"):
            info["banner_url"] = scraped["banner_url"]
        if not info.get("description") and scraped.get("description"):
            info["description"] = scraped["description"]
        return info

    def get_channel_video_list_all_tabs(self, channel_url: str, platform: str = "youtube") -> list[dict]:
        """Fetch videos from /videos, /shorts, and /streams tabs (YouTube) and merge.

        Deduplicates by video ID, preferring the more specific tab when a video
        appears in multiple (shorts/streams > videos).
        """
        from app.utils.platform_utils import is_playlist_url

        # Playlists have no tab structure
        if is_playlist_url(channel_url):
            return self.get_channel_video_list(channel_url, platform, tab="videos")

        if platform != "youtube":
            return self.get_channel_video_list(channel_url, platform, tab="videos")

        results: dict[str, list[dict]] = {}
        failures: dict[str, str] = {}
        for tab in ("videos", "shorts", "streams"):
            try:
                results[tab] = self.get_channel_video_list(channel_url, platform, tab=tab)
            except ChannelListingError as e:
                failures[tab] = str(e)
                results[tab] = []
        if len(failures) == 3:
            raise ChannelListingError("; ".join(failures.values()))
        videos, shorts, streams = results["videos"], results["shorts"], results["streams"]

        # Deduplicate: shorts/streams override videos for the same video_id
        merged: dict[str, dict] = {}
        for entry in videos:
            vid_id = entry.get("id") or entry.get("video_id", "")
            if vid_id:
                merged[vid_id] = entry
        for entry in shorts:
            vid_id = entry.get("id") or entry.get("video_id", "")
            if vid_id:
                merged[vid_id] = entry  # shorts tab wins
        for entry in streams:
            vid_id = entry.get("id") or entry.get("video_id", "")
            if vid_id:
                merged[vid_id] = entry  # streams tab wins

        if failures and not merged:
            raise ChannelListingError("; ".join(failures.values()))
        return VideoListing(merged.values(), failed_tabs=list(failures))

    @staticmethod
    def get_rss_upload_dates(channel_id: str, platform: str = "youtube",
                             is_playlist: bool = False) -> dict[str, str]:
        """Fetch upload dates from YouTube's public RSS feed (no auth needed).

        Returns a dict mapping video_id -> upload_date (YYYYMMDD format).
        The RSS feed covers the ~15 most recent videos.
        Only works for YouTube  - returns empty dict for other platforms.

        Playlists must be requested with playlist_id, not channel_id: a playlist
        ID passed as channel_id returns 404, so every playlist scan logged a
        warning and silently lost the free upload dates the feed provides.
        """
        if platform != "youtube":
            return {}
        dates, reason = YtdlpService.fetch_rss_feed(channel_id, is_playlist)
        if dates is None:
            logger.warning("Failed to fetch RSS feed for %s %s: %s",
                           "playlist" if is_playlist else "channel", channel_id, reason)
            return {}
        logger.info("RSS feed returned dates for %d videos from %s %s",
                    len(dates), "playlist" if is_playlist else "channel", channel_id)
        return dates

    @staticmethod
    def fetch_rss_feed(channel_id: str, is_playlist: bool = False) -> tuple[dict[str, str] | None, str | None]:
        """Fetch a YouTube RSS feed. Returns ({video_id: YYYYMMDD}, None) on
        success or (None, reason) on any HTTP error or exception."""
        param = "playlist_id" if is_playlist else "channel_id"
        url = f"https://www.youtube.com/feeds/videos.xml?{param}={channel_id}"
        dates: dict[str, str] = {}
        try:
            resp = httpx.get(url, timeout=15)
            resp.raise_for_status()
            root = ET.fromstring(resp.text)
            ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
            for entry in root.findall("atom:entry", ns):
                vid_el = entry.find("yt:videoId", ns)
                pub_el = entry.find("atom:published", ns)
                if vid_el is not None and pub_el is not None and vid_el.text and pub_el.text:
                    # published is ISO format like "2024-01-15T12:00:00+00:00"
                    dates[vid_el.text] = pub_el.text[:10].replace("-", "")
        except httpx.HTTPStatusError as e:
            return None, f"HTTP {e.response.status_code}"
        except Exception as e:
            return None, str(e) or type(e).__name__
        return dates, None

    def _extract_video_info(
        self, video_id: str, platform: str, ignore_errors: bool, url: str | None = None,
    ) -> tuple[dict | None, str | None]:
        """Extract full metadata for one video. Returns (info, error_message).

        url is the video's own page URL when known. It is used off YouTube, where
        an ID alone is not always a working URL (Odysee needs the claim name too).
        """
        from app.utils.platform_utils import build_video_url
        if not url or platform == "youtube":
            url = build_video_url(platform, video_id)
        opts = self._base_opts(platform=platform)
        opts.update({
            "skip_download": True,
            "ignoreerrors": ignore_errors,
        })
        # Non-YouTube extraction uses curl_cffi (impersonate). This runs per-video in
        # the scan loop, so skip it while cooling down to avoid re-entering curl_cffi
        # on a corrupted heap (the double-free crash).
        if platform != "youtube" and _curlcffi_cooling_down():
            logger.info("Skipping video-info extraction for %s (curl_cffi network cooldown)", url)
            return None, "curl_cffi network cooldown"
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if info is None:
                    return None, "no metadata returned"
                return info, None
        except Exception as e:
            logger.error("Failed to get video info for %s: %s", video_id, e)
            if platform != "youtube" and _is_curlcffi_connection_error(e):
                _trip_curlcffi_cooldown(str(e))
            return None, str(e)
        finally:
            self._cleanup_cookie_tmp(opts)

    def get_video_info(self, video_id: str, platform: str = "youtube", url: str | None = None) -> dict | None:
        """Get full metadata for a single video (non-flat extraction)."""
        return self._extract_video_info(video_id, platform, ignore_errors=True, url=url)[0]

    def get_video_info_or_error(
        self, video_id: str, platform: str = "youtube", url: str | None = None,
    ) -> tuple[dict | None, str | None]:
        """Like get_video_info, but surfaces the extractor error so callers can
        tell a permanently unavailable video from a transient block."""
        return self._extract_video_info(video_id, platform, ignore_errors=False, url=url)

    def get_video_info_by_url(self, url: str) -> dict | None:
        """Get full metadata for a video by its URL (any platform)."""
        from app.utils.platform_utils import detect_platform

        opts = self._base_opts(platform=detect_platform(url))
        opts.update({
            "skip_download": True,
            "ignoreerrors": True,
        })
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                return info
        except Exception as e:
            logger.error("Failed to get video info for URL %s: %s", url, e)
            return None
        finally:
            self._cleanup_cookie_tmp(opts)

    @staticmethod
    def _build_postprocessors(chapters_enabled: bool, sponsorblock_mode: str, platform: str) -> list[dict]:
        """Build the yt-dlp postprocessor chain for a download. SponsorBlock only
        has data for YouTube, so it is skipped on other platforms."""
        sponsorblock = sponsorblock_mode in ("mark", "remove") and platform == "youtube"
        pps: list[dict] = []
        if sponsorblock:
            pps.append({
                "key": "SponsorBlock",
                "categories": _SPONSORBLOCK_CATEGORIES,
                "when": "after_filter",
            })
        pps += [
            {"key": "FFmpegVideoConvertor", "preferedformat": "mp4"},
            {"key": "FFmpegThumbnailsConvertor", "format": "jpg"},
            {"key": "EmbedThumbnail", "already_have_thumbnail": True},
        ]
        if sponsorblock and sponsorblock_mode == "remove":
            pps.append({"key": "ModifyChapters", "remove_sponsor_segments": _SPONSORBLOCK_CATEGORIES})
        # Embed chapters when the user enabled them, or when SponsorBlock is marking
        # segments so the marked segments are written into the file as chapters.
        if chapters_enabled or (sponsorblock and sponsorblock_mode == "mark"):
            pps.append({"key": "FFmpegMetadata", "add_chapters": True})
        return pps

    def download_video(
        self,
        video_url: str,
        output_path: str,
        quality: str = "best",
        codec: str | None = None,
        progress_hook=None,
        pp_hook=None,
        platform: str = "youtube",
        subtitles_enabled: bool = False,
        chapters_enabled: bool = False,
        sponsorblock_mode: str = "off",
        temp_dir: str | None = None,
    ) -> dict:
        """Download a single video. Returns info dict on success, raises on failure.

        When temp_dir is given, ALL produced files (video, .part/fragment
        intermediates, sidecars) are written inside it under output_path's basename;
        the caller moves them to the final location afterwards. This isolates each
        attempt so an orphaned stalled attempt can never write over a retry's files.
        """
        opts = self._base_opts(platform=platform)
        postprocessors = self._build_postprocessors(chapters_enabled, sponsorblock_mode, platform)
        if temp_dir:
            outtmpl = str(Path(temp_dir) / Path(output_path).name) + ".%(ext)s"
        else:
            outtmpl = output_path + ".%(ext)s"
        opts.update({
            "format": self._quality_to_format(quality, codec),
            "merge_output_format": "mp4",
            "outtmpl": outtmpl,
            "writethumbnail": True,
            "writeinfojson": True,
            "writesubtitles": subtitles_enabled,
            "writeautomaticsub": subtitles_enabled,
            "postprocessors": postprocessors,
            "socket_timeout": 30,
            "retries": 3,
            "fragment_retries": 5,
            "ignoreerrors": False,
            "verbose": logger.isEnabledFor(logging.DEBUG),
        })

        if progress_hook:
            opts["progress_hooks"] = [progress_hook]

        if pp_hook:
            opts["postprocessor_hooks"] = [pp_hook]

        logger.info("yt-dlp download starting: %s -> %s", video_url, output_path)
        logger.info("yt-dlp extracting info and acquiring PO token (this may take a moment)...")
        capture = _DownloadLogCapture(platform)
        opts["logger"] = capture
        try:
            with (_english_subtitles_ydl(opts) if subtitles_enabled else yt_dlp.YoutubeDL(opts)) as ydl:
                info = ydl.extract_info(video_url, download=True)
                logger.info("yt-dlp download completed: %s", video_url)
                if subtitles_enabled:
                    written = normalise_subtitle_names(info)
                    if (info or {}).get("requested_subtitles") and not written:
                        logger.warning(
                            "Subtitles for %s could not be downloaded; the video was saved without them. "
                            "\"Download Missing Subtitles\" on the channel can fetch them later.",
                            video_url,
                        )
                return info or {}
        except Exception as e:
            message = str(e)
            annotated = capture.annotate(message)
            if annotated != message:
                logger.error("yt-dlp download failed: %s - %s", video_url, annotated)
                raise yt_dlp.utils.DownloadError(annotated) from e
            logger.error("yt-dlp download failed: %s - %s", video_url, e)
            raise
        finally:
            self._cleanup_cookie_tmp(opts)

    def download_subtitles_only(
        self,
        video_url: str,
        output_path: str,
        platform: str = "youtube",
    ) -> str:
        """Download only subtitles for a video without re-downloading the video itself.

        Args:
            video_url: The video URL to fetch subtitles for
            output_path: Base output path (without extension) -- subtitles land as .en.vtt next to it
            platform: Platform identifier

        Returns:
            SUBTITLES_DOWNLOADED when a subtitle file was written,
            SUBTITLES_UNAVAILABLE when the video has no English subtitles, or
            SUBTITLES_FAILED when the request failed (e.g. HTTP 429).
        """
        opts = self._base_opts(platform=platform)
        opts.update({
            "skip_download": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "outtmpl": output_path + ".%(ext)s",
            "quiet": True,
        })
        # yt-dlp reports a subtitle 429 as a warning; keep it to name the cause.
        capture = _SubtitleLogCapture()
        opts["logger"] = capture

        try:
            with _english_subtitles_ydl(opts) as ydl:
                info = ydl.extract_info(video_url, download=True)
        except Exception as e:
            logger.warning("Subtitle download failed for %s: %s", video_url, e)
            return SubtitleOutcome(SUBTITLES_FAILED, str(e))
        finally:
            self._cleanup_cookie_tmp(opts)

        if not (info or {}).get("requested_subtitles"):
            logger.info("No English subtitles available for %s", video_url)
            return SubtitleOutcome(SUBTITLES_UNAVAILABLE)
        if normalise_subtitle_names(info):
            return SubtitleOutcome(SUBTITLES_DOWNLOADED)
        cause = capture.last_problem or "no reason reported by yt-dlp"
        logger.warning("Subtitle download for %s wrote no file: %s", video_url, cause)
        return SubtitleOutcome(SUBTITLES_FAILED, cause)

    def get_version(self) -> str:
        """Get current yt-dlp version (the one loaded in this process)."""
        try:
            return yt_dlp.version.__version__
        except Exception:
            return "unknown"

    @staticmethod
    def get_js_runtime_status() -> str | None:
        """Return a description of an available supported JS runtime (Deno or Bun),
        or None if none is found.

        yt-dlp's challenge solver needs one of these to solve YouTube's
        n-signature challenge; Node is no longer an accepted runtime. A missing
        runtime is the difference between working downloads and "No video formats
        found" for logged-in (cookie) sessions.
        """
        for name in ("deno", "bun"):
            path = shutil.which(name)
            if not path:
                continue
            try:
                out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10)
                text = (out.stdout or out.stderr).strip()
                return text.splitlines()[0] if text else name
            except Exception:
                return name  # present but version probe failed
        return None

    def _format_health_failure(self, msg: str) -> str:
        """Annotate a health-check failure with JS-runtime context so the most
        common cause (no supported runtime) is immediately obvious in logs,
        notifications, and the dashboard."""
        runtime = self.get_js_runtime_status()
        if runtime is None:
            return (f"{msg}. No supported JS runtime (Deno/Bun) found, so yt-dlp "
                    f"cannot solve YouTube's signature challenge - verify Deno is "
                    f"installed in the image.")
        return f"{msg} [JS runtime: {runtime}]"

    def test_download_capability(self) -> tuple[bool, str]:
        """Test whether yt-dlp can resolve real, downloadable video formats using
        the production config (cookies, PO tokens, JS runtime).

        Unlike a flat metadata extract, this exercises format resolution and
        YouTube's signature challenge, so it catches extraction-stack breakage
        (a missing/unsupported JS runtime, or SABR-only formats with no URLs)
        that would otherwise stay invisible until real downloads start failing.
        """
        test_url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"  # "Me at the zoo" - first YouTube video
        opts = self._base_opts()
        opts.update({"skip_download": True, "quiet": True, "no_warnings": True})

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(test_url, download=False)
                if not info:
                    return False, self._format_health_failure("Could not extract video info")
                formats = info.get("formats") or ([info] if info.get("url") else [])
                has_video = any(f.get("vcodec") not in (None, "none") for f in formats)
                if not has_video:
                    return False, self._format_health_failure("No downloadable video formats resolved")
                runtime = self.get_js_runtime_status()
                return True, f"OK [JS runtime: {runtime or 'none'}]"
        except Exception as e:
            return False, self._format_health_failure(str(e))
        finally:
            self._cleanup_cookie_tmp(opts)

    def _base_opts(self, platform: str = "youtube") -> dict:
        """Build base yt-dlp options with anti-detection settings.

        Auth strategy:
        - If valid cookies exist, use cookies as primary auth (skip PO tokens)
        - If no cookies, fall back to PO token server for authentication
        This avoids hammering the PO token server when cookies are available.

        YouTube-specific extractor args are only injected when platform == "youtube".
        """
        extractor_args = {}
        use_pot = False

        # YouTube-specific anti-detection and PO token config
        if platform == "youtube":
            player_client = settings.YTDLP_PLAYER_CLIENT
            if player_client == "default":
                # Don't force a single client. YouTube runs per-client experiments
                # (DRM on tv, SABR on web/mweb) that break any one hardcoded client,
                # so let yt-dlp use its own regularly-updated client set, which tries
                # several and skips formats that aren't downloadable.
                yt_args = {}
            else:
                yt_args = {"player_client": player_client.split(",")}

            if settings.POT_SERVER_ENABLED:
                if settings.has_cookies:
                    logger.info("Using cookies + PO tokens for authentication")
                else:
                    logger.info("No cookies - using PO token server: %s", settings.POT_SERVER_URL)
                yt_args["fetch_pot"] = ["always"]
                use_pot = True
            elif settings.has_cookies:
                logger.info("Cookies available, PO token server disabled")
                yt_args["fetch_pot"] = ["never"]
            else:
                logger.warning("No cookies and PO token server disabled - downloads may fail")
                yt_args["fetch_pot"] = ["never"]

            extractor_args["youtube"] = yt_args

            if use_pot:
                extractor_args["youtubepot-bgutilhttp"] = {
                    "base_url": [settings.POT_SERVER_URL],
                }

        opts = {
            "quiet": True,
            "no_warnings": False,
            "extract_flat": False,
            "extractor_args": extractor_args,
            # Persistent cache dir for yt-dlp
            "cachedir": str(settings.ytdlp_cache_dir),
        }

        # YouTube-specific JS runtime and remote components
        if platform == "youtube":
            opts["js_runtimes"] = {"node": {}, "deno": {}}
            opts["remote_components"] = {"ejs:github"}

        # Non-YouTube: impersonate a browser to bypass anti-bot protections (Cloudflare, etc.)
        if platform != "youtube":
            target = _get_impersonate_target()
            if target is not None:
                opts["impersonate"] = target

        if settings.has_cookies:
            cookie_size = settings.cookies_path.stat().st_size if settings.cookies_path.exists() else 0
            logger.info("Using cookies file: %s (%d bytes)", settings.cookies_path, cookie_size)
            opts["cookiefile"] = self._get_cached_cookie_copy()
        else:
            logger.info("No cookies file found at %s", settings.cookies_path)

        # User-Agent. For impersonated (non-YouTube) sites, replay the exact UA captured
        # at cookie-export time so a Cloudflare cf_clearance token validates - this must
        # win over UA rotation. Elsewhere, keep the optional rotation behaviour.
        cookie_ua = self._get_cookie_user_agent() if platform != "youtube" else None
        if cookie_ua:
            opts["http_headers"] = {"User-Agent": cookie_ua}
        elif settings.USER_AGENT_ROTATION:
            from app.utils.user_agents import get_random_user_agent
            opts["http_headers"] = {"User-Agent": get_random_user_agent()}

        return opts

    @staticmethod
    def _get_cached_cookie_copy() -> str:
        """Return path to a cached temp copy of the cookies file.

        Re-copies only when the source file's mtime changes, avoiding
        repeated disk I/O during batch operations like channel scans.
        """
        global _cookie_cache_path, _cookie_cache_mtime
        with _cookie_cache_lock:
            src = settings.cookies_path
            try:
                current_mtime = src.stat().st_mtime
            except FileNotFoundError:
                if _cookie_cache_path and Path(_cookie_cache_path).exists():
                    return _cookie_cache_path
                raise

            if _cookie_cache_path and _cookie_cache_mtime == current_mtime and Path(_cookie_cache_path).exists():
                return _cookie_cache_path

            if _cookie_cache_path:
                try:
                    Path(_cookie_cache_path).unlink(missing_ok=True)
                except Exception:
                    pass

            tmp = tempfile.NamedTemporaryFile(prefix="ch_cookies_", suffix=".txt", delete=False)
            shutil.copy2(str(src), tmp.name)
            tmp.close()
            _cookie_cache_path = tmp.name
            _cookie_cache_mtime = current_mtime
            return _cookie_cache_path

    @staticmethod
    def _cleanup_cookie_tmp(opts: dict) -> None:
        """No-op: cookie temp files are now managed by the module-level cache."""
        pass

    _CODEC_FILTERS = {"h264": "[vcodec^=avc1]", "vp9": "[vcodec~='^vp0?9']"}

    @staticmethod
    def _quality_to_format(quality: str, codec: str | None = None) -> str:
        """Convert quality setting to yt-dlp format string.

        Uses multiple fallbacks to handle player clients (e.g. mweb) that may
        only provide muxed streams instead of separate video+audio tracks.
        When codec is set, preferred-codec selectors are tried first and the
        unchanged chain is appended so a video without that codec still
        downloads at best available quality.
        """
        formats = {
            "best": "bestvideo*+bestaudio/bestvideo+bestaudio/best",
            "2160p": "bestvideo*[height<=2160]+bestaudio/bestvideo[height<=2160]+bestaudio/best[height<=2160]/best",
            "1080p": "bestvideo*[height<=1080]+bestaudio/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
            "720p": "bestvideo*[height<=720]+bestaudio/bestvideo[height<=720]+bestaudio/best[height<=720]/best",
            "480p": "bestvideo*[height<=480]+bestaudio/bestvideo[height<=480]+bestaudio/best[height<=480]/best",
        }
        base = formats.get(quality, formats["best"])
        cfilter = YtdlpService._CODEC_FILTERS.get(codec or "")
        if not cfilter:
            return base
        height = f"[height<={quality[:-1]}]" if quality in ("2160p", "1080p", "720p", "480p") else ""
        return f"bestvideo*{height}{cfilter}+bestaudio/bestvideo{height}{cfilter}+bestaudio/{base}"
