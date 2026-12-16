import re
from datetime import datetime, date, timezone
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_serializer, model_validator


class UTCBaseModel(BaseModel):
    """Base model that ensures all naive datetimes are serialized as UTC (with Z suffix)."""

    model_config = {"from_attributes": True}

    def model_post_init(self, __context) -> None:
        """Attach UTC timezone to any naive datetime fields."""
        for field_name in type(self).model_fields:
            value = getattr(self, field_name, None)
            if isinstance(value, datetime) and value.tzinfo is None:
                object.__setattr__(self, field_name, value.replace(tzinfo=timezone.utc))


# --- Channel Schemas ---
class ChannelCreate(BaseModel):
    url: str = Field(..., description="Channel URL (YouTube, Rumble, Twitch, etc.)")
    quality: str = Field(default="best", pattern="^(best|2160p|1080p|720p|480p)$")
    naming_template: Optional[str] = None
    download_dir: Optional[str] = Field(default=None, description="Custom download directory (overrides global default)")
    enabled: bool = True
    auto_download: bool = True
    quality_cutoff: Optional[str] = None
    min_quality: Optional[str] = Field(default=None, pattern="^(2160p|1080p|720p|480p)$")
    preferred_codec: Optional[str] = Field(default=None, pattern="^(h264|vp9)$")
    min_video_duration: Optional[int] = None
    download_from_date: Optional[date] = None
    title_filter: Optional[str] = None
    title_filter_is_regex: bool = False
    title_filter_mode: str = Field(default="include", pattern="^(include|exclude)$")

    @model_validator(mode="after")
    def validate_title_filter_regex(self):
        if self.title_filter_is_regex and self.title_filter:
            try:
                re.compile(self.title_filter)
            except re.error as e:
                raise ValueError(f"Invalid regex pattern: {e}")
        return self


class ChannelUpdate(BaseModel):
    quality: Optional[str] = Field(default=None, pattern="^(best|2160p|1080p|720p|480p)$")
    naming_template: Optional[str] = None
    download_dir: Optional[str] = None
    enabled: Optional[bool] = None
    include_shorts: Optional[bool] = None
    include_livestreams: Optional[bool] = None
    auto_download: Optional[bool] = None
    prioritize_downloads: Optional[bool] = None
    quality_cutoff: Optional[str] = None
    min_quality: Optional[str] = Field(default=None, pattern="^(2160p|1080p|720p|480p)$")
    preferred_codec: Optional[str] = Field(default=None, pattern="^(h264|vp9)$")
    min_video_duration: Optional[int] = None
    download_from_date: Optional[date] = None
    retention_days: Optional[int] = Field(default=None, ge=1, le=36500)
    title_filter: Optional[str] = None
    title_filter_is_regex: Optional[bool] = None
    title_filter_mode: Optional[str] = Field(default=None, pattern="^(include|exclude)$")

    @model_validator(mode="after")
    def validate_title_filter_regex(self):
        if self.title_filter_is_regex and self.title_filter:
            try:
                re.compile(self.title_filter)
            except re.error as e:
                raise ValueError(f"Invalid regex pattern: {e}")
        return self


class ChannelResponse(UTCBaseModel):
    id: int
    channel_id: str
    channel_name: str
    channel_url: str
    platform: str = "youtube"
    thumbnail_url: Optional[str]
    banner_url: Optional[str]
    description: Optional[str]
    quality: str
    naming_template: Optional[str]
    download_dir: Optional[str]
    enabled: bool
    include_shorts: bool
    include_livestreams: bool
    auto_download: bool
    prioritize_downloads: bool = False
    quality_cutoff: Optional[str]
    min_quality: Optional[str]
    preferred_codec: Optional[str]
    min_video_duration: Optional[int]
    download_from_date: Optional[date]
    retention_days: Optional[int]
    title_filter: Optional[str]
    title_filter_is_regex: bool
    title_filter_mode: str
    last_scanned_at: Optional[datetime]
    next_scan_at: Optional[datetime]
    total_videos: int
    downloaded_count: int
    health_status: str
    last_error_code: Optional[str]
    created_at: datetime
    updated_at: datetime
    # What the channel is doing now; filled by the list and detail endpoints.
    activity: dict = Field(default_factory=dict)
    # Filled by the list and detail endpoints (empty / 0 elsewhere).
    folder_path: str = ""  # download root + channel folder
    skipped_count: int = 0


# --- Video Schemas ---
class VideoResponse(UTCBaseModel):
    id: int
    video_id: str
    channel_id: int
    channel_name: Optional[str] = None
    platform: str = "youtube"
    title: str
    upload_date: date
    duration: Optional[int]
    thumbnail_url: Optional[str]
    season: int
    episode: int
    status: str
    is_short: bool
    is_livestream: bool
    monitored: bool
    file_path: Optional[str]
    file_size: Optional[int]
    quality_downloaded: Optional[str]
    error_code: Optional[str]
    error_message: Optional[str]
    error_details: Optional[str]
    retry_count: int
    discovered_at: datetime
    downloaded_at: Optional[datetime]


class VideoSummary(UTCBaseModel):
    """Lightweight video schema for queue listings  - omits large text blobs."""
    id: int
    video_id: str
    channel_id: int
    channel_name: Optional[str] = None
    platform: str = "youtube"
    title: str
    upload_date: date
    duration: Optional[int]
    thumbnail_url: Optional[str]
    status: str
    monitored: bool
    error_code: Optional[str]
    error_message: Optional[str]
    retry_count: int


# --- Repair Dates Schemas ---
class RepairDateChange(BaseModel):
    video_id: int
    source_id: str = Field(max_length=256)
    new_date: date


class RepairDatesConfirm(BaseModel):
    changes: list[RepairDateChange] = Field(default_factory=list, max_length=50000)


# --- Download Queue Schemas ---
class QueueAdd(BaseModel):
    video_id: int
    priority: int = 0


class BulkQueueRemove(BaseModel):
    queue_ids: list[int] = Field(..., min_length=1, max_length=500)


class PriorityUpdate(BaseModel):
    priority: int = Field(..., description="Priority value (higher = downloads sooner)")


# --- Import Schemas ---
class ImportScanRequest(BaseModel):
    folder_path: str = Field(..., min_length=1)
    threshold: float = Field(default=75.0, ge=50.0, le=100.0, description="Match confidence threshold (percentage)")


class ImportMatch(BaseModel):
    file_path: str
    matched_video_id: int


class ImportConfirmRequest(BaseModel):
    matches: list[ImportMatch] = Field(..., min_length=1)


class QueueEntryResponse(UTCBaseModel):
    id: int
    video_id: int
    priority: int
    queued_at: datetime
    started_at: Optional[datetime]
    progress_percent: float
    speed_bps: Optional[int]
    eta_seconds: Optional[int]
    target_quality: Optional[str]
    estimated_size: Optional[int]
    retry_after: Optional[datetime] = None
    quality_attempts: int = 0
    running: bool = False
    stuck: bool = False
    video: VideoSummary


# --- Dashboard Schemas ---
class DashboardStats(UTCBaseModel):
    total_channels: int
    active_channels: int
    total_videos_known: int
    total_downloaded: int
    total_failed: int
    total_pending: int
    queue_length: int
    storage_used_bytes: int
    storage_used_formatted: str
    pot_status: str
    cookies_status: str
    api_key_configured: bool
    ytdlp_version: str
    last_scan_at: Optional[datetime]
    active_downloads: int
    cookies_expired: bool = False
    queued_count: int = 0  # Queue rows waiting to start
    free_space_bytes: int = 0  # Free space on the drive holding the downloads


# --- Settings Schemas ---
class SettingsUpdate(BaseModel):
    default_quality: Optional[str] = Field(default=None, pattern="^(best|2160p|1080p|720p|480p)$")
    download_delay_min: Optional[int] = None
    download_delay_max: Optional[int] = None
    jitter_enabled: Optional[bool] = None
    scan_jitter_enabled: Optional[bool] = None  # Randomize time between channel scans
    scan_jitter_max_seconds: Optional[int] = None  # Max seconds of jitter between channels
    scan_window_start_hour: Optional[int] = Field(default=None, ge=0, le=23)
    scan_window_end_hour: Optional[int] = Field(default=None, ge=0, le=23)
    scan_min_interval_hours: Optional[int] = Field(default=None, ge=1, le=168)  # Min gap between auto-scans for the same channel
    rss_check_minutes: Optional[int] = Field(default=None, ge=0, le=1440)  # 0 = off; else check YouTube RSS feeds this often

    @field_validator("rss_check_minutes")
    @classmethod
    def _rss_check_minutes_range(cls, v):
        if v is not None and 0 < v < 15:
            raise ValueError("rss_check_minutes must be 0 (off) or between 15 and 1440 minutes")
        return v

    manual_scan_cooldown_minutes: Optional[int] = Field(default=None, ge=0, le=1440)  # "Scan Now" cooldown
    max_concurrent_downloads: Optional[int] = None
    max_retries: Optional[int] = Field(default=None, ge=0, le=100)
    download_queue_order: Optional[str] = Field(default=None, pattern="^(queued|newest|oldest|shortest|longest)$")
    user_agent_rotation: Optional[bool] = None
    naming_template: Optional[str] = None
    # Webhook notifications
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    pushover_app_token: Optional[str] = None
    pushover_user_key: Optional[str] = None
    webhook_events: Optional[list[str]] = None
    shorts_enabled: Optional[bool] = None  # Global toggle to allow shorts downloading
    livestreams_enabled: Optional[bool] = None  # Global toggle to allow livestream downloading
    subtitles_enabled: Optional[bool] = None  # Download subtitles/captions with videos
    chapters_enabled: Optional[bool] = None  # Embed chapter markers in downloaded videos
    sponsorblock_mode: Optional[Literal["off", "mark", "remove"]] = None  # SponsorBlock: off, mark as chapters, or remove segments
    metadata_language: Optional[str] = None  # Use the channel's translated titles in this language ("" = off)
    # Notification providers
    discord_webhook_url: Optional[str] = None
    # File permissions
    set_permissions: Optional[bool] = None  # Apply chmod after download
    chmod_folder: Optional[str] = None  # Octal chmod for folders (e.g. "755")
    chmod_file: Optional[str] = None  # Octal chmod for files (e.g. "644")
    chown_group: Optional[str] = None  # Group name or GID for downloaded files
    # Livestream / long video filter
    max_video_duration: Optional[int] = None  # Max duration in seconds (0 = disabled)
    # System
    log_level: Optional[str] = None  # debug, info, warning, error

    @field_validator("metadata_language")
    @classmethod
    def _metadata_language_code(cls, v):
        if v is None:
            return v
        v = v.strip()
        if v and not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*", v):
            raise ValueError("metadata_language must be a language code such as en, fr or pt-BR, or empty")
        return v

    @field_validator("log_level")
    @classmethod
    def _log_level_known(cls, v):
        if v is not None and v.lower() not in ("debug", "info", "warning", "error", "critical"):
            raise ValueError("log_level must be debug, info, warning, error or critical")
        return v.lower() if v is not None else v


class SettingValue(BaseModel):
    value: str


class NamingPreviewRequest(BaseModel):
    template: str
    channel_name: str = "TechChannel"
    title: str = "How to Build a PC"
    upload_date: str = "20240315"
    video_id: str = "dQw4w9WgXcQ"
    season: int = 2024
    episode: int = 3


class NamingPreviewResponse(BaseModel):
    preview_path: str
    full_path: str


# --- Auth Schemas ---
class AuthStatus(BaseModel):
    pot_status: str
    pot_message: Optional[str]
    cookies_status: str
    cookies_message: Optional[str]
    cookies_age_hours: Optional[float] = None
    api_key_configured: bool
    api_key_valid: Optional[bool]


# --- Diagnostics Schemas ---
class ErrorDiagnosis(BaseModel):
    code: str
    summary: str
    explanation: str
    suggested_fix: str
    retry_strategy: str
    severity: str
    raw_log: Optional[str]
    system_context: dict


class DiagnosticReport(UTCBaseModel):
    generated_at: datetime
    app_version: str
    ytdlp_version: str
    pot_status: str
    cookies_status: str
    api_key_configured: bool
    disk_free_bytes: int
    disk_free_formatted: str
    disk_status: str = "healthy"  # healthy | warning | critical
    disk_where: str = ""  # " in the temp folder" when that is the tighter one
    total_channels: int
    total_downloads: int
    total_failed: int
    recent_errors: list[dict]
    system_info: dict


class DownloadLogResponse(UTCBaseModel):
    id: int
    video_id: int
    event: str
    error_code: Optional[str]
    message: Optional[str]
    details: Optional[str]
    created_at: datetime
    video_title: Optional[str] = None
    channel_name: Optional[str] = None


# --- WebSocket Schemas ---
class WSMessage(BaseModel):
    type: str
    payload: dict


# --- Pagination ---
class PaginatedResponse(BaseModel):
    items: list
    total: int
    skip: int
    limit: int
