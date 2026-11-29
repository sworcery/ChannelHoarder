import logging
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.config import settings

logger = logging.getLogger(__name__)


class SchedulerService:
    def __init__(self):
        self.scheduler = AsyncIOScheduler()

    async def start(self):
        from app.tasks.scan_channels import scan_due_channels
        from app.tasks.process_queue import process_download_queue
        from app.tasks.health_check import check_system_health

        # Channel scan tick (every 10 minutes; each channel scans on its own
        # random schedule within the configured daily window)
        self.scheduler.add_job(
            scan_due_channels,
            IntervalTrigger(minutes=10),
            id="scan_due_channels",
            replace_existing=True,
            name="Scan channels whose next_scan_at has arrived",
        )

        # Queue processor (every 30 seconds)
        self.scheduler.add_job(
            process_download_queue,
            IntervalTrigger(seconds=30),
            id="process_queue",
            replace_existing=True,
            name="Process download queue",
        )

        # Daily self-heal pass (every 24 hours, plus once ~60s after startup). This
        # is the app's maintenance routine: it verifies the real download path
        # (cookies + JS challenge), checks PO server and disk, auto-recovers a
        # cookie-paused queue, and checks PyPI to auto-update + restart yt-dlp when
        # behind. Running it shortly after startup surfaces a broken extraction
        # stack (e.g. a missing JS runtime) within a minute instead of hours later.
        self.scheduler.add_job(
            check_system_health,
            IntervalTrigger(hours=24),
            id="health_check",
            replace_existing=True,
            name="Daily self-heal / health check",
            next_run_time=datetime.now() + timedelta(seconds=60),
        )

        # Cookie recovery check (every 5 minutes) - quickly resumes the queue when
        # it was paused for expired cookies and downloading works again, instead of
        # waiting for the 6-hour health check.
        from app.tasks.cookie_recovery import check_cookie_recovery
        self.scheduler.add_job(
            check_cookie_recovery,
            IntervalTrigger(minutes=5),
            id="cookie_recovery",
            replace_existing=True,
            name="Auto-resume queue when cookies recover",
        )

        # Quality upgrade check (daily at 5 AM)
        from app.tasks.quality_upgrade import check_quality_upgrades
        self.scheduler.add_job(
            check_quality_upgrades,
            CronTrigger(hour=5, minute=0),
            id="quality_upgrade",
            replace_existing=True,
            name="Check for quality upgrades",
        )

        # PO token server watchdog (every 5 minutes)
        from app.tasks.pot_watchdog import check_pot_server
        self.scheduler.add_job(
            check_pot_server,
            IntervalTrigger(minutes=5),
            id="pot_watchdog",
            replace_existing=True,
            name="PO token server watchdog",
        )

        # Cookie file watcher (every 60 seconds)
        from app.tasks.cookie_watcher import watch_cookie_file
        self.scheduler.add_job(
            watch_cookie_file,
            IntervalTrigger(seconds=60),
            id="cookie_watcher",
            replace_existing=True,
            name="Watch cookies.txt for external updates",
        )

        # NFO sidecar maintenance (daily at 3 AM)
        from app.tasks.nfo_maintenance import sync_nfo_files
        self.scheduler.add_job(
            sync_nfo_files,
            CronTrigger(hour=3, minute=0),
            id="nfo_maintenance",
            replace_existing=True,
            name="Sync episode NFO files with database metadata",
        )

        # Quick download cleanup (every 6 hours)
        from app.tasks.quick_download_cleanup import cleanup_quick_downloads
        self.scheduler.add_job(
            cleanup_quick_downloads,
            IntervalTrigger(hours=6),
            id="quick_download_cleanup",
            replace_existing=True,
            name="Clean up expired quick-download files",
        )

        # Abandoned per-attempt download temp dirs (every 6 hours)
        from app.tasks.temp_cleanup import cleanup_download_temp
        self.scheduler.add_job(
            cleanup_download_temp,
            IntervalTrigger(hours=6),
            id="download_temp_cleanup",
            replace_existing=True,
            name="Clean up abandoned download temp directories",
        )

        # Per-channel retention: delete downloaded files past their retention window (every 6 hours)
        from app.tasks.retention import apply_retention
        self.scheduler.add_job(
            apply_retention,
            IntervalTrigger(hours=6),
            id="retention_cleanup",
            replace_existing=True,
            name="Delete downloaded videos past channel retention",
        )

        # Opt-in RSS check: scan a YouTube channel when its feed shows a new video
        from app.tasks.rss_check import rss_check_tick
        self.scheduler.add_job(
            rss_check_tick,
            IntervalTrigger(minutes=5),
            id="rss_check",
            replace_existing=True,
            name="Scan channels whose RSS feed shows a new video",
        )

        # While a platform's downloads are held for failing everywhere, check every
        # 30 minutes whether they work again (does nothing otherwise). The first run,
        # shortly after startup, also lifts a hold made under an older yt-dlp.
        from app.services.failure_guard import PROBE_MINUTES, probe_held_platforms
        self.scheduler.add_job(
            probe_held_platforms,
            IntervalTrigger(minutes=PROBE_MINUTES),
            id="failure_guard_probe",
            replace_existing=True,
            name="Check held platform downloads",
            next_run_time=datetime.now() + timedelta(seconds=45),
        )

        self.scheduler.start()
        logger.info("Scheduler started with %d jobs", len(self.scheduler.get_jobs()))

    async def shutdown(self):
        self.scheduler.shutdown(wait=True)
        logger.info("Scheduler shut down")
