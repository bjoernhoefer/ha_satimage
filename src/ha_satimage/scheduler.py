"""Non-blocking scheduler: download at the capture cycle, render afterwards.

Uses APScheduler with its own thread pool so the FastAPI web server
(asyncio) never waits for downloads or rendering.

- **Download** per active source with a download driver (``msg_seviri``,
  ``mtg_fci``) at the source's cycle (Rapid Scan 5 min, FCI 10 min, 0° 15
  min; ``SourcesConfig.cycle_for``). Timing follows the last capture:
  end of capture + cycle + observed delivery latency. If the product is
  not there yet, it is polled every minute. Downloads do not hold the
  render lock (I/O only).
- **Rendering** is triggered by a new capture (for all regions of the
  source) and uses the product already stored locally. A global lock
  ensures only one render runs at a time ("one render at a time") -
  important on small hosts that share resources with other services.
  Sources without downloads (placeholders) keep rendering at a fixed
  interval.
- **Maintenance:** during a scheduled EUMETSAT maintenance window
  (``maintenance.py``) affected sources are not queried; their regions
  show a black "Currently unavailable due to maintenance" frame instead.
  Once per hour the source is still queried to verify it is really down;
  if it delivers a new capture, the window is ended early for that source.
- **Archive** ("download all sources") renders every region in every image
  type after a new capture. It runs in its own single-thread executor, at
  most one queued run per source, and yields the render lock to waiting
  preview renders after every image - the preview of the regions never
  waits for a long archive run.
- After each new frame, thumbnail, JPEG and animations are pre-generated
  (``media.prewarm``) so playback starts immediately.

Errors (missing slots, API timeouts, invalid credentials) are logged and
recorded in the StatusStore but never crash the service. Retries are
bounded: download errors back off exponentially (up to one hour), and a
render combination that failed for memory/time (or any archive render
failure) pauses with exponential backoff (``backoff.py``). At most one
render per region is queued. A storage health job pauses downloads and
renders while the data filesystem is missing, wrong or full.
"""

from __future__ import annotations

import functools
import itertools
import logging
from concurrent import futures
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Callable

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler

from ha_satimage import media
from ha_satimage.backoff import FailureBackoff, is_resource_error
from ha_satimage.archive import get_render_archive, region_signature
from ha_satimage.buffer import BufferManager
from ha_satimage.config import (
    DOWNLOAD_DRIVERS,
    AppConfig,
    ConfigStore,
    SourceDefinition,
)
from ha_satimage.maintenance import (
    MAINTENANCE_COMPOSITE,
    MaintenanceSchedule,
    Window,
    render_maintenance_png,
)
from ha_satimage.sources import (
    SOURCE_REGISTRY,
    NoNewData,
    RenderedFrame,
    RenderError,
    archive_composites,
    get_source,
    archive_root,
    render_archive_root,
    render_fci_slot,
    render_with,
)
from ha_satimage.resources import HEAVY_WORK_LOCK
from ha_satimage.status import StatusStore

if TYPE_CHECKING:
    from ha_satimage.source_sync import SourceSync

logger = logging.getLogger(__name__)

JOB_ID_PREFIX = "render-"
DOWNLOAD_JOB_PREFIX = "download-"
MEDIA_JOB_PREFIX = "media-"
ARCHIVE_JOB_PREFIX = "archive-"
SYNC_JOB_ID = "source-sync"
STORAGE_JOB_ID = "storage-health"
STORAGE_CHECK_INTERVAL = timedelta(minutes=5)
# Download errors: first retry after min(cycle, ERROR_RETRY), doubling up to this.
MAX_ERROR_RETRY = timedelta(hours=1)
STALE_MIN = timedelta(minutes=15)
STALE_MAX = timedelta(minutes=30)
# Archive renders run in their own executor so they never occupy the
# threads of the preview renders and downloads.
ARCHIVE_EXECUTOR = "archive"
DOWNLOAD_EXECUTOR = "download"
MEDIA_EXECUTOR = "media"
# Download (~100 MB) + rendering one region stays well below this.
LOCK_TIMEOUT_SECONDS = 15 * 60
# Download jobs check at this interval whether they are due (no network).
TICK_SECONDS = 20
# Expected product not there yet: poll again this often.
RETRY_INTERVAL = timedelta(minutes=1)
# After an error (auth, timeout, ...) retry at the latest after this.
ERROR_RETRY = timedelta(minutes=5)
MIN_GAP = timedelta(seconds=15)
# During maintenance: query the source this often to verify it is still down.
MAINTENANCE_PROBE_INTERVAL = timedelta(hours=1)


def _parse_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


@dataclass
class DownloadState:
    """Cycle state of a source (in memory only)."""

    due: datetime = field(default_factory=lambda: datetime.min.replace(tzinfo=timezone.utc))
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_sensing: datetime | None = None
    last_check_at: datetime | None = None
    last_new_at: datetime | None = None
    next_expected: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None
    consecutive_errors: int = 0
    running_since: datetime | None = None
    last_attempt_at: datetime | None = None
    last_finished_at: datetime | None = None
    stale_reported_at: datetime | None = None
    # Active maintenance window (no Data Store queries meanwhile).
    maintenance: Window | None = None
    # Hourly verification query during maintenance.
    next_probe_at: datetime | None = None
    last_probe_at: datetime | None = None
    last_probe_result: str | None = None
    # Window during which the source delivered again (ended early).
    maintenance_override: Window | None = None
    # Delay between end of capture and availability (recent products);
    # the minimum approximates the real delivery latency.
    latencies: deque = field(default_factory=lambda: deque(maxlen=12))

    def latency(self) -> timedelta:
        return min(self.latencies) if self.latencies else timedelta(0)


class RenderScheduler:
    def __init__(
        self,
        config_store: ConfigStore,
        buffer_manager: BufferManager,
        status_store: StatusStore,
        source_sync: "SourceSync | None" = None,
        maintenance: MaintenanceSchedule | None = None,
        storage_check: Callable[[], list] | None = None,
    ) -> None:
        self._config_store = config_store
        self._buffers = buffer_manager
        self._status = status_store
        self._source_sync = source_sync
        self._maintenance = maintenance
        self._render_lock = HEAVY_WORK_LOCK
        # Preview renders waiting for the render lock (archive renders yield).
        self._preview_waiting = 0
        self._preview_lock = threading.Lock()
        # Sources with an archive run queued but not started yet.
        self._archive_queued: set[str] = set()
        # Regions with a one-off render queued but not started yet.
        self._render_queued: set[str] = set()
        self._queue_lock = threading.Lock()
        # Failing (region, source, composite) combinations pause (backoff.py).
        self._backoff = FailureBackoff()
        # Storage health: problem text while downloads/renders are paused.
        self._storage_check = storage_check
        self._storage_problem: str | None = None
        self._storage_reports: list[dict] = []
        self._storage_checked_at: datetime | None = None
        self._scheduler = BackgroundScheduler(executors={
            "default": ThreadPoolExecutor(10),
            ARCHIVE_EXECUTOR: ThreadPoolExecutor(1),
            DOWNLOAD_EXECUTOR: ThreadPoolExecutor(2),
            MEDIA_EXECUTOR: ThreadPoolExecutor(1),
        })
        logger.info(
            "Resource protection: one render/animation at a time; "
            "download workers=2, media workers=1"
        )
        # Region -> settings at the last setup (detects changes).
        self._signatures: dict[str, tuple[int, str]] = {}
        self._downloads: dict[str, DownloadState] = {}
        self._download_lock = threading.Lock()
        self._download_guards: dict[str, threading.Lock] = {}
        # Source -> lock of its running FCI archive run (one at a time).
        self._archive_locks: dict[str, threading.Lock] = {}
        self._job_counter = itertools.count()
        self._initialized = False

    def start(self) -> None:
        self._reschedule()
        self._scheduler.start()

    def shutdown(self) -> None:
        self._scheduler.shutdown(wait=False)

    def reload(self) -> None:
        """After configuration changes: set up jobs again."""
        # A changed configuration may fix a failing combination: retry it.
        self._backoff.clear()
        self._reschedule()

    # -- Storage health -------------------------------------------------------
    def check_storage(self) -> bool:
        """Re-check the data filesystem; pause work while it is unusable."""
        if self._storage_check is None:
            return True
        from ha_satimage.storage_guard import StorageGuardError

        try:
            reports = self._storage_check()
        except StorageGuardError as exc:
            problem = str(exc)
            reports = []
        except Exception as exc:  # pragma: no cover - defensive
            problem = f"Storage check failed: {exc}"
            reports = []
        else:
            problem = None
        self._storage_checked_at = datetime.now(timezone.utc)
        self._storage_reports = [r.as_dict() for r in reports]
        for report in reports:
            for warning in report.warnings:
                logger.warning("Storage: %s", warning)
        if problem and problem != self._storage_problem:
            logger.error("Storage problem - downloads and renders paused: %s", problem)
        elif not problem and self._storage_problem:
            logger.info("Storage usable again - resuming downloads and renders")
        elif not problem:
            logger.debug(
                "Storage ok: %s",
                ", ".join(f"{r.path} {r.free_mb} MiB free" for r in reports),
            )
        self._storage_problem = problem
        return problem is None

    @property
    def storage_problem(self) -> str | None:
        return self._storage_problem

    def diagnostics(self) -> dict:
        from ha_satimage.sources.satpy_render import STATS

        with self._queue_lock:
            queued = sorted(self._render_queued)
        config = self._config_store.get()
        downloads = {}
        for source_id, state in self._downloads.items():
            entry = config.sources.get(source_id)
            downloads[source_id] = {
                "consecutive_errors": state.consecutive_errors,
                "last_error": state.last_error,
                "last_error_at": _iso(state.last_error_at),
                "last_sensing": _iso(state.last_sensing),
                "last_check_at": _iso(state.last_check_at),
                "running_since": _iso(state.running_since),
                "last_attempt_at": _iso(state.last_attempt_at),
                "last_finished_at": _iso(state.last_finished_at),
                "due": _iso(state.due),
                **(
                    self._source_health(config, entry, state)
                    if entry is not None else {}
                ),
            }
        return {
            "render": STATS.snapshot(),
            "render_queue": queued,
            "archive_queue": sorted(self._archive_queued),
            "backoff": self._backoff.snapshot(),
            "storage": {
                "paused": self._storage_problem is not None,
                "problem": self._storage_problem,
                "checked_at": _iso(self._storage_checked_at),
                "paths": self._storage_reports,
            },
            "downloads": downloads,
        }

    @contextmanager
    def exclusive(self, timeout: float = 120.0):
        """Block render runs (e.g. while changing the storage location)."""
        if not self._render_lock.acquire(timeout=timeout):
            raise TimeoutError("A render is still running, please try again later")
        try:
            yield
        finally:
            self._render_lock.release()

    def _acquire_for_archive(self, timeout: float) -> bool:
        """Render lock for one archive image; waiting preview renders go first."""
        deadline = time.monotonic() + timeout
        while True:
            if self._preview_waiting == 0 and self._render_lock.acquire(timeout=0.5):
                if self._preview_waiting == 0:
                    return True
                self._render_lock.release()
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)

    # -- Setup ---------------------------------------------------------------
    @staticmethod
    def _downloads_for(driver: str) -> bool:
        cls = SOURCE_REGISTRY.get(driver)
        return driver in DOWNLOAD_DRIVERS and cls is not None and cls.downloads

    def download_sources(self, config: AppConfig) -> list[str]:
        """Sources with their own download job.

        Normally only sources a region actually uses (plus raw data
        archives). With ``archive.render_all`` **every** enabled source with
        a download driver runs at its own cycle, so the archive holds all
        sources in all image types.
        """
        used = {region.source for region in config.regions}
        render_all = config.archive.render_all and bool(config.regions)
        return [
            entry.id
            for entry in config.sources.catalog
            if entry.enabled
            and self._downloads_for(entry.driver)
            and (
                render_all
                or entry.id in used
                or SOURCE_REGISTRY[entry.driver].archive_always
            )
        ]

    def _reschedule(self) -> None:
        previous_runs: dict[str, datetime | None] = {}
        for job in self._scheduler.get_jobs():
            if job.id.startswith((JOB_ID_PREFIX, DOWNLOAD_JOB_PREFIX)) or job.id == SYNC_JOB_ID:
                if job.id.startswith(f"{JOB_ID_PREFIX}now-"):
                    continue  # pending one-off renders stay
                previous_runs[job.id] = getattr(job, "next_run_time", None)
                job.remove()
        config = self._config_store.get()
        self._schedule_sync(config.sources.auto_sync_hours)
        now = datetime.now(timezone.utc)
        if self._storage_check is not None and self._scheduler.get_job(STORAGE_JOB_ID) is None:
            self._scheduler.add_job(
                self.check_storage,
                "interval",
                seconds=STORAGE_CHECK_INTERVAL.total_seconds(),
                id=STORAGE_JOB_ID,
                next_run_time=now + STORAGE_CHECK_INTERVAL,
                max_instances=1,
                coalesce=True,
            )

        download_ids = self.download_sources(config)
        for source_id in download_ids:
            entry = config.sources.get(source_id)
            if entry is not None:
                self._download_state(config, entry)
            self._scheduler.add_job(
                self._tick_download,
                "interval",
                seconds=TICK_SECONDS,
                args=[source_id],
                id=f"{DOWNLOAD_JOB_PREFIX}{source_id}",
                executor=DOWNLOAD_EXECUTOR,
                next_run_time=now,
                max_instances=1,
                coalesce=True,
            )
        cycles = ", ".join(
            f"{sid} {config.sources.cycle_for(sid)} min" for sid in download_ids
        ) or "none"

        for region in config.regions:
            if not config.sources.is_enabled(region.source):
                logger.info(
                    "Region %s: source '%s' is disabled - no automatic runs",
                    region.name, region.source,
                )
                self._signatures.pop(region.name, None)
                continue
            interval = config.sources.cycle_for(region.source)
            signature = (interval, region.model_dump_json())
            changed = self._signatures.get(region.name) != signature
            known = region.name in self._signatures
            self._signatures[region.name] = signature
            if region.source in download_ids:
                # Rendering happens once the download has a new capture.
                # Changed/new regions render immediately (at startup the
                # first download takes care of it).
                if changed and self._initialized:
                    if known:
                        logger.info("Region %s changed - rendering immediately", region.name)
                    self._queue_render(region.name)
                continue
            # Sources without download (placeholders): fixed interval.
            job_id = f"{JOB_ID_PREFIX}{region.name}"
            next_run = previous_runs.get(job_id)
            if next_run is None or changed:
                if known and changed:
                    logger.info("Region %s changed - rendering immediately", region.name)
                next_run = now
            self._scheduler.add_job(
                self._run_region,
                "interval",
                minutes=interval,
                args=[region.name],
                id=job_id,
                next_run_time=next_run,
                max_instances=1,
                coalesce=True,
            )
        if not self._initialized:
            # Upgrades can change overlay signatures without an API save.
            # With "download all sources" missing images are rendered as well
            # (e.g. FCI raw slots retained over a restart).
            existing = get_render_archive(render_archive_root(config))
            refresh = {
                region.name for region in config.regions
                if region.name in existing.regions() or config.archive.render_all
            }
            if refresh:
                self.refresh_archived_regions(refresh)
        self._initialized = True
        logger.info(
            "Scheduler reconfigured: download cycles %s; otherwise poll interval %d min",
            cycles, config.sources.poll_interval_minutes,
        )

    def _schedule_sync(self, hours: int) -> None:
        if self._source_sync is None or hours <= 0:
            return
        last = self._source_sync.last_run_at()
        now = datetime.now(timezone.utc)
        first = now + timedelta(seconds=30)
        if last is not None and last + timedelta(hours=hours) > first:
            first = last + timedelta(hours=hours)
        self._scheduler.add_job(
            self._source_sync.run,
            "interval",
            hours=hours,
            id=SYNC_JOB_ID,
            next_run_time=first,
            max_instances=1,
            coalesce=True,
        )

    # -- Maintenance -----------------------------------------------------------
    def _maintenance_window(self, config: AppConfig, entry: SourceDefinition | None) -> Window | None:
        """Active maintenance window, unless the source proved to be back early."""
        if self._maintenance is None or entry is None or entry.driver != "msg_seviri":
            return None
        window = self._maintenance.window_for(
            entry.collection, config.sources.maintenance_check_hours
        )
        state = self._downloads.get(entry.id)
        if window is not None and state is not None and state.maintenance_override == window:
            return None
        return window

    def _probe_during_maintenance(
        self, config: AppConfig, entry: SourceDefinition, state: DownloadState, window: Window
    ) -> datetime | None:
        """Hourly query to verify the source is still down.

        Returns the sensing time of a new capture if the source delivers
        again (the window is then ended early for this source), else ``None``.
        Failures are expected during maintenance and only logged at INFO.
        """
        now = datetime.now(timezone.utc)
        if state.maintenance != window or state.next_probe_at is None:
            # Window just started: first verification after one interval.
            state.next_probe_at = now + MAINTENANCE_PROBE_INTERVAL
            state.last_probe_at = None
            state.last_probe_result = None
            return None
        if now < state.next_probe_at:
            return None
        state.next_probe_at = now + MAINTENANCE_PROBE_INTERVAL
        state.last_probe_at = now
        try:
            sensing = self._fetch_capture(entry, config)
        except Exception as exc:
            state.last_probe_result = "down"
            logger.info(
                "Source %s: maintenance check - still unavailable (%s), next check %s",
                entry.id, exc, state.next_probe_at.strftime("%H:%M"),
            )
            return None
        if sensing.tzinfo is None:
            sensing = sensing.replace(tzinfo=timezone.utc)
        baseline = max(state.last_sensing or window.start, window.start)
        if sensing <= baseline:
            state.last_probe_result = "down"
            logger.info(
                "Source %s: maintenance check - no new capture (newest %s), next check %s",
                entry.id, sensing.strftime("%Y-%m-%d %H:%M"), state.next_probe_at.strftime("%H:%M"),
            )
            return None
        state.last_probe_result = "up"
        state.maintenance_override = window
        logger.info(
            "Source %s: new capture %s although maintenance is announced until %s - "
            "resuming downloads",
            entry.id, sensing.strftime("%Y-%m-%d %H:%M"), window.end.strftime("%Y-%m-%d %H:%M UTC"),
        )
        return sensing

    def _pause_for_maintenance(
        self, config: AppConfig, entry: SourceDefinition, state: DownloadState, window: Window
    ) -> None:
        """Skip the Data Store query; show the maintenance frame once per window."""
        now = datetime.now(timezone.utc)
        cycle = timedelta(minutes=config.sources.cycle_for(entry.id))
        state.last_check_at = now
        state.last_error = None
        state.last_error_at = None
        state.next_expected = window.end
        # Re-check at the cycle (cheap, no network) in case the schedule changes.
        due = min(window.end, now + cycle)
        if state.next_probe_at is not None:
            due = min(due, state.next_probe_at)
        state.due = max(due, now + MIN_GAP)
        if state.maintenance == window:
            return
        state.maintenance = window
        regions = [
            r.name for r in config.regions
            if r.source == entry.id and config.sources.is_enabled(r.source)
        ]
        logger.info(
            "Source %s: scheduled maintenance %s - Data Store queries paused, "
            "showing maintenance image for %s",
            entry.id, window.describe(), ", ".join(regions) or "no region",
        )
        for name in regions:
            self._queue_render(name)

    # -- Download --------------------------------------------------------------
    def _restore_last_sensing(
        self, config: AppConfig, entry: SourceDefinition
    ) -> datetime | None:
        """Recover the most recent local capture after a process restart."""
        recent: list[datetime] = []
        for region in config.regions:
            if region.source != entry.id:
                continue
            buffer = self._buffers.get(
                region.name, config.max_frames_for(region), config.history.max_storage_mb
            )
            latest = buffer.latest()
            if latest is None or latest.composite == MAINTENANCE_COMPOSITE:
                continue
            parsed = _parse_timestamp(latest.created_at)
            if parsed is not None:
                recent.append(parsed)
        if entry.driver == "msg_seviri" and entry.collection:
            from ha_satimage.sources import _product_cache

            product = _product_cache().cached(entry.collection)
            if product is not None:
                recent.append(product.sensing_end)
        elif entry.driver == "mtg_fci":
            from ha_satimage.config import DEFAULT_FCI_COLLECTION
            from ha_satimage.sources.fci_archive import get_archive

            slots = get_archive(archive_root(config)).slots(
                entry.collection or DEFAULT_FCI_COLLECTION
            )
            if slots:
                recent.append(slots[0].sensing_end)
        return max(recent) if recent else None

    def _download_state(
        self, config: AppConfig, entry: SourceDefinition
    ) -> DownloadState:
        state = self._downloads.get(entry.id)
        if state is None:
            state = DownloadState()
            state.last_sensing = self._restore_last_sensing(config, entry)
            state.last_new_at = state.last_sensing
            self._downloads[entry.id] = state
        return state

    def _fetch_capture(self, entry: SourceDefinition, config: AppConfig):
        state = self._downloads.setdefault(entry.id, DownloadState())
        started = datetime.now(timezone.utc)
        state.last_attempt_at = started
        state.running_since = started
        try:
            source = get_source(entry.driver)
            fetch = getattr(source, "fetch_bounded", None)
            capture = fetch(entry, config) if fetch is not None else source.fetch(entry, config)
            return getattr(capture, "sensing_end", capture)
        finally:
            state.last_finished_at = datetime.now(timezone.utc)
            state.running_since = None

    def _tick_download(self, source_id: str) -> None:
        config = self._config_store.get()
        entry = config.sources.get(source_id)
        if entry is None:
            return
        state = self._download_state(config, entry)
        if datetime.now(timezone.utc) < state.due:
            return
        self.download(source_id)

    def download(self, source_id: str) -> bool:
        """Fetch the source's newest capture; render regions on a new capture.

        Returns ``True`` if a new capture is available.
        """
        with self._download_lock:
            guard = self._download_guards.setdefault(source_id, threading.Lock())
        if not guard.acquire(blocking=False):
            logger.info("Download %s already running - overlapping run skipped", source_id)
            return False
        try:
            return self._download_source(source_id)
        finally:
            guard.release()

    def _download_source(self, source_id: str) -> bool:
        config = self._config_store.get()
        entry = config.sources.get(source_id)
        if entry is None or not entry.enabled or not self._downloads_for(entry.driver):
            return False
        state = self._download_state(config, entry)
        if self._storage_problem is not None:
            logger.debug("Download %s paused: storage problem", source_id)
            state.due = datetime.now(timezone.utc) + RETRY_INTERVAL
            return False
        window = self._maintenance_window(config, entry)
        probed = None
        if window is not None:
            probed = self._probe_during_maintenance(config, entry, state, window)
            if probed is None:
                self._pause_for_maintenance(config, entry, state, window)
                return False
        if state.maintenance is not None:
            if probed is None:
                logger.info("Source %s: maintenance over - resuming downloads", source_id)
            state.maintenance = None
            state.next_probe_at = None
        cycle = timedelta(minutes=config.sources.cycle_for(source_id))
        checked = datetime.now(timezone.utc)
        state.last_check_at = checked
        try:
            sensing = probed or self._fetch_capture(entry, config)
        except NoNewData as exc:
            logger.info("Download %s: %s", source_id, exc)
            state.last_error = None
            state.last_error_at = None
            state.due = checked + RETRY_INTERVAL
            return False
        except Exception as exc:
            if isinstance(exc, RenderError):
                logger.error("Download %s failed: %s", source_id, exc)
            else:  # pragma: no cover - defensive
                logger.exception("Download %s: unexpected error", source_id)
            state.last_error = str(exc)
            state.last_error_at = datetime.now(timezone.utc)
            state.consecutive_errors += 1
            delay = min(
                min(cycle, ERROR_RETRY) * 2 ** min(state.consecutive_errors - 1, 10),
                MAX_ERROR_RETRY,
            )
            state.due = checked + delay
            if state.consecutive_errors > 1:
                logger.warning(
                    "Download %s: %d failures in a row - next attempt in %d min",
                    source_id, state.consecutive_errors, delay.total_seconds() // 60,
                )
            return False
        if sensing.tzinfo is None:
            sensing = sensing.replace(tzinfo=timezone.utc)
        state.last_error = None
        state.last_error_at = None
        state.consecutive_errors = 0
        new = state.last_sensing is None or sensing > state.last_sensing
        if new:
            state.latencies.append(max(checked - sensing, timedelta(0)))
            state.last_sensing = sensing
            state.last_new_at = checked
        expected = state.last_sensing + cycle + state.latency()
        now = datetime.now(timezone.utc)
        if expected > now:
            due = expected
        elif now - expected < cycle:
            due = now + RETRY_INTERVAL
        else:
            due = now + cycle  # data stream stalled: don't poll every minute
        state.due = max(due, now + MIN_GAP)
        state.next_expected = expected
        self._source_health(config, entry, state)
        if new:
            regions = [
                r.name for r in config.regions
                if r.source == source_id and config.sources.is_enabled(r.source)
            ]
            logger.info(
                "Download %s: new capture %s (cycle %d min, latency %d s), "
                "next expected %s, rendering %s",
                source_id, sensing.strftime("%H:%M"), cycle.total_seconds() // 60,
                state.latency().total_seconds(), expected.strftime("%H:%M:%S"),
                ", ".join(regions) or "no region",
            )
            for name in regions:
                self._queue_render(name)
            if config.archive.render_all:
                self._queue_archive(source_id, sensing)
        else:
            logger.debug("Download %s: no new capture yet", source_id)
        return new

    def download_status(self) -> dict[str, dict]:
        config = self._config_store.get()
        active_ids = set(self.download_sources(config))
        result = {}
        for entry in config.sources.catalog:
            state = self._downloads.get(entry.id)
            health = self._source_health(config, entry, state)
            active = entry.id in active_ids
            result[entry.id] = {
                "cycle_minutes": config.sources.cycle_for(entry.id),
                "cycle_auto": entry.cycle_minutes is None,
                "downloads": self._downloads_for(entry.driver),
                "active": active,
                "last_sensing": _iso(state.last_sensing) if state else None,
                "last_check_at": _iso(state.last_check_at) if state else None,
                "next_check_at": _iso(state.due) if state and active
                and state.last_check_at else None,
                "next_expected": _iso(state.next_expected) if state else None,
                "latency_seconds": int(state.latency().total_seconds())
                if state and state.latencies else None,
                "last_error": state.last_error if state else None,
                "last_error_at": _iso(state.last_error_at) if state else None,
                "running_since": _iso(state.running_since) if state else None,
                "last_attempt_at": _iso(state.last_attempt_at) if state else None,
                "last_finished_at": _iso(state.last_finished_at) if state else None,
                **health,
                "maintenance": self._maintenance_info(config, entry),
            }
        return result

    @staticmethod
    def _stale_after(cycle: timedelta) -> timedelta:
        return max(STALE_MIN, min(cycle * 3, STALE_MAX))

    def _source_health(
        self,
        config: AppConfig,
        entry: SourceDefinition,
        state: DownloadState | None,
    ) -> dict:
        now = datetime.now(timezone.utc)
        if state is None or not self._downloads_for(entry.driver):
            return {
                "health": "inactive",
                "stale": False,
                "stale_after_seconds": None,
                "data_age_seconds": None,
                "stale_reason": None,
            }
        active = entry.id in set(self.download_sources(config))
        cycle = timedelta(minutes=config.sources.cycle_for(entry.id))
        stale_after = self._stale_after(cycle)
        baseline = state.last_sensing or state.created_at
        age = now - baseline
        maintenance = self._maintenance_info(config, entry)
        under_maintenance = bool(maintenance and maintenance["active"])
        stale = active and not under_maintenance and age > stale_after
        if not active:
            health = "inactive"
        elif under_maintenance:
            health = "maintenance"
        elif stale:
            health = "stale"
        elif state.last_error:
            health = "error"
        elif state.running_since is not None:
            health = "running"
        else:
            health = "ok"
        reason = None
        if stale:
            progress = state.last_sensing or state.last_new_at or baseline
            reason = (
                f"No source progress for {int(age.total_seconds())}s "
                f"(limit {int(stale_after.total_seconds())}s); "
                f"last capture/check {progress.isoformat()}"
            )
            if state.stale_reported_at is None:
                logger.error("Source %s data is stale: %s; last error: %s",
                             entry.id, reason, state.last_error or "none")
                state.stale_reported_at = now
        elif state.stale_reported_at is not None:
            logger.info("Source %s data freshness recovered: %s", entry.id, health)
            state.stale_reported_at = None
        return {
            "health": health,
            "stale": stale,
            "stale_after_seconds": int(stale_after.total_seconds()),
            "data_age_seconds": int(max(age.total_seconds(), 0)),
            "stale_reason": reason,
        }

    def _maintenance_info(self, config: AppConfig, entry: SourceDefinition) -> dict | None:
        """Active or next maintenance window of the source (no fetch)."""
        if self._maintenance is None or entry.driver != "msg_seviri":
            return None
        window = self._maintenance.next_window_for(
            entry.collection, config.sources.maintenance_check_hours
        )
        if window is None:
            return None
        state = self._downloads.get(entry.id)
        overridden = state is not None and state.maintenance_override == window
        paused = state is not None and state.maintenance == window
        return {
            **window.as_dict(),
            "active": window.active(datetime.now(timezone.utc)) and not overridden,
            "ended_early": overridden,
            "last_probe_at": _iso(state.last_probe_at) if state else None,
            "last_probe_result": state.last_probe_result if state else None,
            "next_probe_at": _iso(state.next_probe_at) if paused else None,
        }

    def _pause_note(self, key: tuple, exc: BaseException) -> str:
        """Pause a combination after a resource error (memory/time limit);
        other errors (e.g. one broken slot) are retried by the next run."""
        if not is_resource_error(exc):
            return ""
        until = self._backoff.failure(key, str(exc))
        return f" - paused until {until:%H:%M} UTC"

    # -- Render ---------------------------------------------------------------
    def _queue_render(self, region_name: str) -> None:
        """Queue a render; one pending render per region is enough (it
        renders the newest capture when it starts)."""
        with self._queue_lock:
            if region_name in self._render_queued:
                logger.info("Render %s already queued - not queued twice", region_name)
                return
            self._render_queued.add(region_name)
        self._scheduler.add_job(
            self._run_queued_region,
            args=[region_name],
            id=f"{JOB_ID_PREFIX}now-{region_name}-{next(self._job_counter)}",
            misfire_grace_time=None,
        )

    def _run_queued_region(self, region_name: str) -> None:
        with self._queue_lock:
            self._render_queued.discard(region_name)
        self._run_region(region_name)

    def trigger_now(self, region_name: str) -> None:
        """For the UI button "Refresh now" (an explicit retry ends a pause)."""
        region = self._config_store.get().region(region_name)
        if region is not None:
            self._backoff.success((region.name, region.source, region.composite))
        self._scheduler.add_job(
            self._run_region,
            args=[region_name],
            id=f"manual-{region_name}-{next(self._job_counter)}",
            max_instances=1,
        )

    # -- Archive ("download all sources") --------------------------------------
    def clear_archive(self) -> dict:
        """Finish the current image, clear both archives and discard old scans."""
        from ha_satimage.sources.fci_archive import get_archive

        logger.info("Clear archive requested; waiting for active rendering/downloads")
        with self.exclusive(timeout=LOCK_TIMEOUT_SECONDS):
            config = self._config_store.get()
            cutoff = datetime.now(timezone.utc)
            raw_slots = get_archive(archive_root(config)).clear(cutoff)
            images = get_render_archive(render_archive_root(config)).clear(cutoff)
        logger.info("Archive cleared: %d images, %d raw slots", images, raw_slots)
        return {"images": images, "raw_slots": raw_slots, "cleared_before": cutoff.isoformat()}

    def _queue_archive(self, source_id: str, sensing: datetime) -> None:
        """Queue an archive run; one pending run per source is enough.

        A queued run renders the newest capture (FCI: every raw slot still
        missing), so further triggers before it started add nothing.
        """
        with self._download_lock:
            if source_id in self._archive_queued:
                logger.info("Archive %s: run already queued - not queued twice", source_id)
                return
            self._archive_queued.add(source_id)
        self._scheduler.add_job(
            self._run_queued_archive,
            args=[source_id, sensing],
            id=f"{ARCHIVE_JOB_PREFIX}{source_id}-{next(self._job_counter)}",
            executor=ARCHIVE_EXECUTOR,
            misfire_grace_time=None,
        )

    def _run_queued_archive(self, source_id: str, sensing: datetime) -> int:
        with self._download_lock:
            self._archive_queued.discard(source_id)
        if not self._config_store.get().archive.render_all:
            # Queued before "download all sources" was switched off: an FCI run
            # would otherwise backfill every retained raw slot for hours.
            logger.info("Archive %s: download all sources is off, queued run dropped", source_id)
            return 0
        state = self._downloads.get(source_id)
        if state is not None and state.last_sensing is not None and state.last_sensing > sensing:
            sensing = state.last_sensing
        return self.archive_capture(source_id, sensing)

    def archive_sources(self, config: AppConfig) -> list[str]:
        """Enabled sources that are archived (all image types per region)."""
        return [entry.id for entry in config.sources.catalog if entry.enabled]

    def archive_all_now(self) -> int:
        """Archive the newest capture of every enabled source (UI button)."""
        config = self._config_store.get()
        sources = self.archive_sources(config)
        for source_id in sources:
            state = self._downloads.get(source_id)
            sensing = state.last_sensing if state else None
            self._scheduler.add_job(
                self._archive_source,
                args=[source_id, sensing],
                id=f"{ARCHIVE_JOB_PREFIX}manual-{source_id}-{next(self._job_counter)}",
                executor=ARCHIVE_EXECUTOR,
                misfire_grace_time=None,
            )
        logger.info("Archive run requested for %s", ", ".join(sources) or "no source")
        return len(sources)

    def archive_missing(self) -> dict:
        """Count archive images still missing for the available captures.

        MTG FCI: every retained raw slot (within the archive retention) x
        region x image type; other download sources: the newest downloaded
        capture. Placeholder sources have no captures of their own.
        """
        from ha_satimage.config import DEFAULT_FCI_COLLECTION
        from ha_satimage.sources.fci_archive import chunks_for_region, get_archive

        config = self._config_store.get()
        archive = get_render_archive(render_archive_root(config))
        cleared = archive.cleared_before
        retention = config.archive.render_retention_hours
        cutoff = (
            datetime.now(timezone.utc) - timedelta(hours=retention) if retention > 0 else None
        )
        floor = archive.storage_floor(config.archive.render_max_storage_mb)
        result = []
        for entry in config.sources.catalog:
            if not entry.enabled:
                continue
            composites = archive_composites(entry)
            info = {
                "source": entry.id, "driver": entry.driver, "captures": 0,
                "expected": 0, "archived": 0, "missing": 0, "paused": 0,
                "running": self._archive_running(entry.id),
            }
            captures: list[tuple[datetime, list]] = []
            if entry.driver == "mtg_fci":
                raw = get_archive(archive_root(config))
                needed = {r.name: chunks_for_region(r) for r in config.regions}
                for slot in raw.slots(entry.collection or DEFAULT_FCI_COLLECTION):
                    if cleared is not None and slot.sensing_end <= cleared:
                        continue
                    if cutoff is not None and slot.sensing_end < cutoff:
                        break
                    if floor is not None and slot.archive_time < floor:
                        info["over_limit"] = info.get("over_limit", 0) + 1
                        continue
                    chunks = set(slot.chunks)
                    regions = [
                        r for r in config.regions
                        if needed[r.name] and needed[r.name] <= chunks
                    ]
                    captures.append((slot.archive_time, regions))
            elif self._downloads_for(entry.driver):
                state = self._downloads.get(entry.id)
                sensing = state.last_sensing if state else None
                if sensing is not None and (cleared is None or sensing > cleared):
                    captures.append((sensing, list(config.regions)))
            else:
                info["placeholder"] = True
            info["captures"] = len(captures)
            for sensing, regions in captures:
                for region in regions:
                    for composite in composites:
                        info["expected"] += 1
                        if archive.has(region.name, entry.id, composite, sensing):
                            info["archived"] += 1
                        elif self._backoff.blocked_until((region.name, entry.id, composite)):
                            info["paused"] += 1
                            info["missing"] += 1
                        else:
                            info["missing"] += 1
            result.append(info)
        return {
            "sources": result,
            "missing": sum(item["missing"] for item in result),
            "workers": config.archive.render_workers,
            "render_retention_hours": retention,
            "storage_full": floor is not None,
        }

    def _archive_running(self, source_id: str) -> bool:
        guard = self._archive_locks.get(source_id)
        with self._download_lock:
            queued = source_id in self._archive_queued
        return queued or (guard is not None and guard.locked())

    def backfill_archive(self) -> dict:
        """Render every missing archive image now (UI "Render missing images").

        Pauses of archive combinations after earlier failures are lifted
        (a user-requested retry); the runs use ``archive.render_workers``.
        """
        config = self._config_store.get()
        archived = set(self.archive_sources(config))
        lifted = self._backoff.clear_matching(lambda key: key[1] in archived)
        missing = self.archive_missing()
        logger.info(
            "Render missing archive images requested: %d missing, %d worker(s)%s",
            missing["missing"], config.archive.render_workers,
            f", {lifted} paused combination(s) retried" if lifted else "",
        )
        sources = self.archive_all_now()
        return {**missing, "sources_scheduled": sources, "pauses_lifted": lifted}

    def refresh_archived_regions(self, region_names: set[str]) -> None:
        """Update archived images after a region's cut-out or borders changed."""
        self._scheduler.add_job(
            self._refresh_archived_regions,
            args=[region_names],
            id=f"{ARCHIVE_JOB_PREFIX}borders-{next(self._job_counter)}",
            executor=ARCHIVE_EXECUTOR,
            misfire_grace_time=None,
        )

    def _refresh_archived_regions(self, region_names: set[str]) -> None:
        """Sync overlays in place; with "download all sources" fill the gaps.

        Without ``archive.render_all`` nothing is rendered - the archive only
        holds images created right after a download.
        """
        config = self._config_store.get()
        archive = get_render_archive(render_archive_root(config))
        regions = {region.name: region for region in config.regions}
        with self.exclusive(timeout=LOCK_TIMEOUT_SECONDS):
            for name in region_names:
                region = regions.get(name)
                if region is None:
                    continue
                archive.sync_region(name, region_signature(region))
        if not config.archive.render_all:
            return
        for source_id in sorted(self.archive_sources(config)):
            state = self._downloads.get(source_id)
            self._archive_source(
                source_id, state.last_sensing if state else None, allow_disabled=True
            )

    def _archive_source(
        self, source_id: str, sensing: datetime | None, allow_disabled: bool = False
    ) -> None:
        """Fetch the capture first if it is not known yet, then archive it."""
        config = self._config_store.get()
        entry = config.sources.get(source_id)
        if entry is None or (not entry.enabled and not allow_disabled):
            return
        if not self._downloads_for(entry.driver):
            # Placeholder sources have no capture time of their own.
            self.archive_capture(
                source_id, datetime.now(timezone.utc), allow_disabled=allow_disabled
            )
            return
        if allow_disabled and entry.driver == "mtg_fci":
            self.archive_capture(
                source_id, sensing or datetime.now(timezone.utc), allow_disabled=True
            )
            return
        if sensing is None:
            if self._maintenance_window(config, entry) is not None:
                logger.info("Archive %s skipped: source under maintenance", source_id)
                return
            if allow_disabled:
                try:
                    sensing = self._fetch_capture(entry, config)
                except Exception as exc:
                    logger.error("Archive refresh %s could not fetch a capture: %s", source_id, exc)
                    return
            else:
                self.download(source_id)
                state = self._downloads.get(source_id)
                sensing = state.last_sensing if state else None
            if sensing is None:
                return
            # A fresh download already queued the archive run when render_all is on.
            if config.archive.render_all and not allow_disabled:
                return
        self.archive_capture(source_id, sensing, allow_disabled=allow_disabled)

    def archive_capture(
        self, source_id: str, sensing: datetime, allow_disabled: bool = False
    ) -> int:
        """Render every region in every image type of the source (one at a time).

        Runs under the global render lock like any other render, so it never
        competes with the scheduled runs for memory.
        """
        config = self._config_store.get()
        entry = config.sources.get(source_id)
        if entry is None or (not entry.enabled and not allow_disabled) or not config.regions:
            return 0
        archive = get_render_archive(render_archive_root(config))
        composites = archive_composites(entry)
        paused = [
            item["key"] for item in self._backoff.snapshot()
            if item["paused_until"] and item["key"].split("/")[1:2] == [source_id]
        ]
        if paused:
            logger.info(
                "Archive %s: %d combination(s) paused after failures, skipped: %s",
                source_id, len(paused), ", ".join(paused),
            )
        if entry.driver == "mtg_fci":
            stored = self._archive_fci_slots(entry, config, archive, composites)
        else:
            stored = self._archive_newest(entry, config, archive, composites, sensing)
        if stored:
            archive.forget({r.name for r in config.regions})
            archive.prune(
                config.archive.render_retention_hours,
                config.archive.render_max_storage_mb,
            )
        return stored

    def _render_batch(self, jobs: list[Callable[[], RenderedFrame]]) -> list:
        """Run archive renders while the caller holds the render lock.

        One job runs directly; several run in parallel threads (one render
        child process each), every child limited to its share of the memory
        budget. A job that hits its share (large cut-out) is repeated alone
        with the full budget. Returns a frame or the exception per job.
        """
        from ha_satimage.sources.satpy_render import memory_budget_bytes, parallel_render

        def call(job):
            try:
                return job()
            except Exception as exc:  # reported per job by the caller
                return exc

        if len(jobs) <= 1:
            return [call(job) for job in jobs]
        total = memory_budget_bytes()
        share = total // len(jobs) if total else None

        def run(job):
            with parallel_render(share):
                return call(job)

        with futures.ThreadPoolExecutor(len(jobs), thread_name_prefix="archive-render") as pool:
            results = list(pool.map(run, jobs))
        for index, result in enumerate(results):
            if isinstance(result, BaseException) and is_resource_error(result):
                logger.info(
                    "Archive: parallel render stopped at its memory share (%s) - "
                    "repeating it alone with the full budget",
                    f"{share / 2**20:.0f} MiB" if share else "none",
                )
                results[index] = call(jobs[index])
        return results

    def _store_archive_results(
        self, archive, entry, batch, results, started, cutoff=None
    ) -> int:
        """Store rendered archive images, log and pause failures."""
        stored = 0
        seconds = time.monotonic() - started
        for (region, composite, slot_label, archive_time), result in zip(batch, results):
            key = (region.name, entry.id, composite)
            suffix = f" {slot_label}" if slot_label else ""
            if isinstance(result, NoNewData):
                continue
            if isinstance(result, (RenderError, FileNotFoundError)):
                # A memory/time abort would repeat for every capture:
                # pause the combination instead of an OOM storm.
                logger.error(
                    "Archive %s / %s / %s%s failed: %s%s",
                    region.name, entry.id, composite, suffix, result,
                    self._pause_note(key, result),
                )
                continue
            if isinstance(result, BaseException):
                logger.error(
                    "Archive %s / %s / %s%s: unexpected error",
                    region.name, entry.id, composite, suffix, exc_info=result,
                )
                continue
            if cutoff is not None and result.sensing_time <= cutoff:
                continue
            image = archive.store(
                region.name, entry.id, composite, archive_time or result.sensing_time, result.png
            )
            if image is None:
                continue
            self._backoff.success(key)
            stored += 1
            logger.info(
                "Archived %s / %s / %s %s in %.1f s (%d KB)%s",
                region.name, entry.id, composite, image.slot, seconds,
                len(result.png) // 1024,
                f", {len(batch)} in parallel" if len(batch) > 1 else "",
            )
        return stored

    def _archive_newest(self, entry, config, archive, composites, sensing) -> int:
        """Render the newest capture of a source in every region and image type."""
        cutoff = archive.cleared_before
        if cutoff is not None and sensing <= cutoff:
            logger.info("Archive %s: cleared scan skipped", entry.id)
            return 0
        source_id = entry.id
        with self.exclusive(timeout=LOCK_TIMEOUT_SECONDS):
            if self._config_store.get() is not config or archive.cleared_before != cutoff:
                return 0
            for region in config.regions:
                archive.sync_region(region.name, region_signature(region))
        pending = [
            (region, composite)
            for region in config.regions
            for composite in composites
            if not archive.has(region.name, source_id, composite, sensing)
        ]
        workers = config.archive.render_workers
        stored = 0
        while pending:
            if self._storage_problem is not None:
                logger.warning("Archive %s stopped: storage problem", source_id)
                return stored
            batch = []
            while pending and len(batch) < workers:
                region, composite = pending.pop(0)
                if not self._backoff.blocked_until((region.name, source_id, composite)):
                    batch.append((region, composite, None, None))
            if not batch:
                continue
            if not self._acquire_for_archive(LOCK_TIMEOUT_SECONDS):
                logger.warning("Archive %s: render lock busy, skipping", source_id)
                return stored
            started = time.monotonic()
            try:
                if self._config_store.get() is not config or archive.cleared_before != cutoff:
                    return stored
                results = self._render_batch([
                    functools.partial(render_with, entry, region, composite, config)
                    for region, composite, _, _ in batch
                ])
                if self._config_store.get() is not config:
                    return stored
                stored += self._store_archive_results(
                    archive, entry, batch, results, started, cutoff
                )
            finally:
                self._render_lock.release()
        return stored

    def _archive_fci_slots(self, entry, config, archive, composites) -> int:
        """Render **every** archived FCI raw slot that still lacks images.

        Not only the newest capture: slots missed while an archive run lagged
        behind, the render lock was busy, the service restarted or before
        "download all sources" was enabled are rendered as well, each from
        its own slot. Newest slots first; the slot list is re-read after
        every image, so captures arriving meanwhile are picked up by the
        running loop (a second run for the same source just returns).
        """
        from ha_satimage.config import DEFAULT_FCI_COLLECTION
        from ha_satimage.sources.fci_archive import chunks_for_region, get_archive

        with self._download_lock:
            guard = self._archive_locks.setdefault(entry.id, threading.Lock())
        if not guard.acquire(blocking=False):
            logger.debug("Archive %s: run already in progress", entry.id)
            return 0
        try:
            raw = get_archive(archive_root(config))
            cleared = archive.cleared_before
            collection = entry.collection or DEFAULT_FCI_COLLECTION
            retention = config.archive.render_retention_hours
            needed = {region.name: chunks_for_region(region) for region in config.regions}
            with self.exclusive(timeout=LOCK_TIMEOUT_SECONDS):
                if self._config_store.get() is not config:
                    return 0
                for region in config.regions:
                    archive.sync_region(region.name, region_signature(region))
            # Combinations already rendered, existing or failed in this run
            # (keeps the re-scan after every image cheap).
            handled: set[tuple[str, str, str]] = set()

            over_limit: set[str] = set()

            def next_task(floor):
                cutoff = (
                    datetime.now(timezone.utc) - timedelta(hours=retention)
                    if retention > 0 else None
                )
                for slot in raw.slots(collection):
                    if cleared is not None and slot.sensing_end <= cleared:
                        continue
                    if cutoff is not None and slot.sensing_end < cutoff:
                        break  # slots are sorted newest first
                    if floor is not None and slot.archive_time < floor:
                        # Would be pruned by the storage limit right away.
                        over_limit.add(slot.name)
                        continue
                    chunks = set(slot.chunks)
                    for region in config.regions:
                        if not needed[region.name] or not needed[region.name] <= chunks:
                            continue
                        for composite in composites:
                            key = (slot.name, region.name, composite)
                            if key in handled:
                                continue
                            handled.add(key)
                            if self._backoff.blocked_until((region.name, entry.id, composite)):
                                continue
                            if not archive.has(region.name, entry.id, composite, slot.archive_time):
                                return slot, region, composite
                return None

            workers = config.archive.render_workers
            stored = 0
            while True:
                if self._config_store.get() is not config:
                    # Regions/sources changed: the next archive run continues.
                    logger.info("Archive %s: configuration changed, stopping this run", entry.id)
                    break
                if self._storage_problem is not None:
                    logger.warning("Archive %s stopped: storage problem", entry.id)
                    break
                batch = []
                floor = archive.storage_floor(config.archive.render_max_storage_mb)
                while len(batch) < workers and (task := next_task(floor)) is not None:
                    batch.append(task)
                if not batch:
                    break
                if not self._acquire_for_archive(LOCK_TIMEOUT_SECONDS):
                    logger.warning("Archive %s: render lock busy, skipping", entry.id)
                    break
                started = time.monotonic()
                try:
                    if self._config_store.get() is not config or archive.cleared_before != cleared:
                        break
                    # Rendered meanwhile (e.g. another run): skip.
                    batch = [
                        (slot, region, composite) for slot, region, composite in batch
                        if not archive.has(region.name, entry.id, composite, slot.archive_time)
                    ]
                    results = self._render_batch([
                        functools.partial(render_fci_slot, slot, region, composite, collection)
                        for slot, region, composite in batch
                    ])
                    if self._config_store.get() is not config:
                        break
                    # Named after the raw slot, so the viewer finds it as pre-rendered.
                    stored += self._store_archive_results(
                        archive, entry,
                        [
                            (region, composite, slot.name, slot.archive_time)
                            for slot, region, composite in batch
                        ],
                        results, started,
                    )
                finally:
                    self._render_lock.release()
            if over_limit:
                logger.info(
                    "Archive %s: %d older scan(s) skipped, rendered-archive storage limit"
                    " (%d MB) reached", entry.id, len(over_limit),
                    config.archive.render_max_storage_mb,
                )
            return stored
        finally:
            guard.release()

    def _next_run_for(self, config: AppConfig, source_id: str) -> datetime:
        state = self._downloads.get(source_id)
        if state is not None and state.next_expected is not None:
            return max(state.next_expected, datetime.now(timezone.utc))
        return datetime.now(timezone.utc) + timedelta(minutes=config.sources.cycle_for(source_id))

    def _run_region(self, region_name: str) -> None:
        config = self._config_store.get()
        region = config.region(region_name)
        if region is None:
            logger.error("Region %s no longer exists, skipping run", region_name)
            return

        next_run_at = self._next_run_for(config, region.source)
        new_frame = None
        if self._storage_problem is not None:
            logger.warning("Render %s skipped: storage problem", region_name)
            self._status.record_error(
                region.name, f"Paused: {self._storage_problem}", next_run_at
            )
            return
        backoff_key = (region.name, region.source, region.composite)
        paused_until = self._backoff.blocked_until(backoff_key)
        if paused_until is not None:
            logger.info(
                "Render %s paused after resource failures until %s",
                region_name, paused_until.strftime("%H:%M"),
            )
            return
        # Checked before taking the lock: may fetch the schedule page.
        window = self._maintenance_window(config, config.sources.get(region.source))

        with self._preview_lock:
            self._preview_waiting += 1
        try:
            acquired = self._render_lock.acquire(timeout=LOCK_TIMEOUT_SECONDS)
        finally:
            with self._preview_lock:
                self._preview_waiting -= 1
        if not acquired:
            logger.warning("Could not acquire render lock, skipping %s this cycle", region_name)
            return
        try:
            definition = config.sources.get(region.source)
            if definition is None:
                raise RenderError(f"Source '{region.source}' is not in the catalog")
            started = time.monotonic()
            source = get_source(definition.driver)
            buffer = self._buffers.get(
                region.name, config.max_frames_for(region), config.history.max_storage_mb
            )
            latest = buffer.latest()
            if window is not None:
                new_frame = self._add_maintenance_frame(region, buffer, latest, window)
                next_run_at = window.end
            else:
                # Only compare if the newest frame comes from the same source with the
                # same composite - otherwise (source/composite switch) render
                # immediately, even if the capture is older (0° lags Rapid Scan by
                # ~15 min).
                same_origin = (
                    latest is not None
                    and latest.source == region.source
                    and latest.composite == region.composite
                    and bool(latest.borders) == region.borders
                    and latest.regional_borders == region.regional_borders
                )
                last_sensing = _parse_timestamp(latest.created_at) if same_origin else None
                logger.info(
                    "Render %s started (source %s, driver %s, composite %s)",
                    region.name, definition.id, definition.driver, region.composite,
                )
                try:
                    rendered = source.render(region, config, last_sensing)
                except NoNewData as info:
                    logger.info("No new capture for %s: %s", region_name, info)
                else:
                    new_frame = buffer.add_frame(
                        rendered.png,
                        timestamp=rendered.sensing_time,
                        source=region.source,
                        composite=region.composite,
                        borders=region.borders,
                        regional_borders=region.regional_borders,
                    )
                    logger.info(
                        "Render %s finished in %.1f s: %s (%d KB), %d frames in buffer",
                        region.name, time.monotonic() - started, new_frame.filename,
                        len(rendered.png) // 1024, len(buffer),
                    )
            self._status.record_success(region.name, len(buffer), next_run_at)
            self._backoff.success(backoff_key)
        except RenderError as exc:
            message = str(exc)
            if is_resource_error(exc):
                # Same product, same limit: retrying at the next scan would
                # only repeat the memory/time abort (and the disk reads).
                until = self._backoff.failure(backoff_key, message)
                message = f"{message} - paused until {until:%H:%M} UTC"
            logger.error("Rendering for %s failed: %s", region_name, message)
            self._status.record_error(region.name, message, next_run_at)
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Unexpected error while rendering %s", region_name)
            self._status.record_error(region.name, str(exc), next_run_at)
        finally:
            self._render_lock.release()

        if new_frame is not None:
            # Separate job per region (pending ones are coalesced):
            # Uses its own worker; encoding shares the render memory budget.
            self._scheduler.add_job(
                self._prewarm,
                args=[region_name, buffer, config.server.mjpeg_fps],
                id=f"{MEDIA_JOB_PREFIX}{region_name}",
                executor=MEDIA_EXECUTOR,
                replace_existing=True,
                misfire_grace_time=None,
                # One may queue behind a running prewarm; it reads the newest
                # frame when it starts, so no frame is left without a preview.
                max_instances=2,
            )
            # Sources without a download job (placeholders) archive here.
            if (
                config.archive.render_all and window is None
                and region.source not in self.download_sources(config)
            ):
                self._queue_archive(region.source, datetime.now(timezone.utc))

    @staticmethod
    def _add_maintenance_frame(region, buffer, latest, window: Window):
        """Black "unavailable due to maintenance" frame, once per window."""
        if (
            latest is not None
            and latest.composite == MAINTENANCE_COMPOSITE
            and latest.source == region.source
            and (_parse_timestamp(latest.created_at) or window.start) >= window.start
        ):
            return None
        frame = buffer.add_frame(
            render_maintenance_png(region.width, region.height, window),
            timestamp=datetime.now(timezone.utc),
            source=region.source,
            composite=MAINTENANCE_COMPOSITE,
            borders=region.borders,
            regional_borders=region.regional_borders,
        )
        logger.info(
            "Region %s: source %s under maintenance (%s) - maintenance image shown",
            region.name, region.source, window.describe(),
        )
        return frame

    def _prewarm(self, region_name: str, buffer, fps: float) -> None:
        try:
            media.prewarm(buffer, fps)
        except Exception:  # pragma: no cover - defensive
            logger.exception("Could not create preview/animation for %s", region_name)
