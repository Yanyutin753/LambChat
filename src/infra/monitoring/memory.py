"""Process memory monitoring and diagnostics."""

from __future__ import annotations

import asyncio
import ctypes
import gc
import os
import tracemalloc
from collections import Counter, deque
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any

from src.infra.async_utils import run_long_blocking_io
from src.infra.logging import get_logger
from src.infra.utils.datetime import utc_now
from src.kernel.config import settings

try:
    import psutil
except ImportError:  # pragma: no cover - dependency is expected to be installed
    psutil = None

logger = get_logger(__name__)

_BLOCKING_SAMPLE_TIMEOUT_SECONDS = 10.0
_ALERT_AGGREGATION_WINDOW_SECONDS = 24 * 3600.0
_IDLE_TRIM_COOLDOWN_SECONDS = 600.0
_IDLE_TRIM_MAX_COOLDOWN_SECONDS = 3600.0
# A trim that frees less than this share of RSS is not worth repeating soon.
_IDLE_TRIM_MIN_GAIN = 0.02


_LINUX_RSS_FIELDS = {
    "RssAnon": "rss_anon_bytes",
    "RssFile": "rss_file_bytes",
    "RssShmem": "rss_shmem_bytes",
    "VmSwap": "swap_bytes",
}


def _linux_rss_breakdown(path: Path = Path("/proc/self/status")) -> dict[str, int]:
    try:
        lines = path.read_bytes().splitlines()
    except OSError:
        return {}
    result = {}
    for line in lines:
        key, _, raw = line.partition(b":")
        field = _LINUX_RSS_FIELDS.get(key.decode("ascii", errors="replace"))
        if field:
            parts = raw.split()
            if len(parts) == 2 and parts[1] == b"kB" and parts[0].isdigit():
                result[field] = int(parts[0]) * 1024
    return result


def _cgroup_memory() -> dict[str, int]:
    for current, limit in (
        ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max"),
        (
            "/sys/fs/cgroup/memory/memory.usage_in_bytes",
            "/sys/fs/cgroup/memory/memory.limit_in_bytes",
        ),
    ):
        try:
            used, maximum = int(Path(current).read_text()), int(Path(limit).read_text())
            if 0 < maximum < 2**60:
                return {"memory_current_bytes": used, "memory_limit_bytes": maximum}
        except (OSError, ValueError):
            continue
    return {}


def _memory_pressure(sample: dict[str, Any]) -> bool:
    maximum, current = sample.get("memory_limit_bytes"), sample.get("memory_current_bytes")
    return (
        isinstance(maximum, int)
        and maximum > 0
        and isinstance(current, int)
        and current >= maximum * 0.85
    )


def _load_malloc_trim():
    """glibc's ``malloc_trim``, or None where there is no such call (musl, macOS, Windows)."""
    try:
        return ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):
        return None


def _format_trace_location(trace: tracemalloc.Frame) -> str:
    return f"{trace.filename}:{trace.lineno}"


def _format_bytes_as_mb(value: int) -> str:
    return f"{round(value / 1024 / 1024, 2)}MB"


def _optional_summary(label: str, summary: str | None) -> str:
    return f" {label}={summary}" if summary else ""


class MemoryMonitor:
    """Background process memory sampler with on-demand diagnostics."""

    def __init__(
        self,
        *,
        interval_seconds: float | None = None,
        history_limit: int | None = None,
        leak_threshold_bytes: int | None = None,
        min_samples_for_alert: int | None = None,
        alert_cooldown_seconds: float | None = None,
        traceback_limit: int | None = None,
        top_stats_limit: int | None = None,
        gc_object_limit: int | None = None,
        heavy_diagnostics_enabled: bool | None = None,
    ) -> None:
        self.interval_seconds = (
            interval_seconds
            if interval_seconds is not None
            else settings.MEMORY_MONITOR_INTERVAL_SECONDS
        )
        self.history_limit = (
            history_limit if history_limit is not None else settings.MEMORY_MONITOR_HISTORY_LIMIT
        )
        self.leak_threshold_bytes = (
            leak_threshold_bytes
            if leak_threshold_bytes is not None
            else settings.MEMORY_MONITOR_LEAK_THRESHOLD_MB * 1024 * 1024
        )
        self.min_samples_for_alert = (
            min_samples_for_alert
            if min_samples_for_alert is not None
            else settings.MEMORY_MONITOR_MIN_SAMPLES
        )
        self.alert_cooldown_seconds = (
            alert_cooldown_seconds
            if alert_cooldown_seconds is not None
            else settings.MEMORY_MONITOR_ALERT_COOLDOWN_SECONDS
        )
        self.traceback_limit = (
            traceback_limit
            if traceback_limit is not None
            else settings.MEMORY_MONITOR_TRACEBACK_LIMIT
        )
        self.top_stats_limit = (
            top_stats_limit
            if top_stats_limit is not None
            else settings.MEMORY_MONITOR_TOP_STATS_LIMIT
        )
        self.gc_object_limit = (
            gc_object_limit
            if gc_object_limit is not None
            else settings.MEMORY_MONITOR_GC_OBJECT_LIMIT
        )
        self.heavy_diagnostics_enabled = (
            heavy_diagnostics_enabled
            if heavy_diagnostics_enabled is not None
            else settings.MEMORY_MONITOR_HEAVY_DIAGNOSTICS or settings.DEBUG
        )

        self._history: deque[dict[str, Any]] = deque(maxlen=max(1, self.history_limit))
        self._running = False
        self.standalone_worker = False
        self._last_run_collection: tuple[float, int] | None = None
        self._task: asyncio.Task[None] | None = None
        self._state_lock = asyncio.Lock()
        self._process = psutil.Process(os.getpid()) if psutil is not None else None
        self._baseline_snapshot: tracemalloc.Snapshot | None = None
        self._baseline_reset_at: datetime | None = None
        self._started_tracemalloc = False
        self._last_alert: dict[str, Any] | None = None
        self._last_alert_at: datetime | None = None
        self._alert_timestamps: deque[datetime] = deque()
        self._last_error: str | None = None
        self._last_alert_rss: int | None = None
        self.reactive_diagnostics_enabled = settings.MEMORY_MONITOR_REACTIVE_DIAGNOSTICS
        self.reactive_window_seconds = settings.MEMORY_MONITOR_REACTIVE_WINDOW_SECONDS
        self.reactive_cooldown_seconds = settings.MEMORY_MONITOR_REACTIVE_COOLDOWN_SECONDS
        self._reactive: dict[str, Any] | None = None
        self._reactive_not_before: datetime | None = None
        self._reactive_started_tracemalloc = False
        self.idle_trim_enabled = settings.MEMORY_MONITOR_IDLE_TRIM
        self._idle_trim_at: datetime | None = None
        self._idle_trim_cooldown = _IDLE_TRIM_COOLDOWN_SECONDS

    async def _run_monitor_blocking(
        self, func, *, timeout: float = _BLOCKING_SAMPLE_TIMEOUT_SECONDS
    ):
        return await run_long_blocking_io(func, timeout=timeout)

    async def start(self, *, standalone_worker: bool = False) -> None:
        """Start the background monitor if enabled."""
        if self._running or not settings.MEMORY_MONITOR_ENABLED:
            return
        self._running = True
        self.standalone_worker = standalone_worker

        if psutil is None:
            self._last_error = "psutil is not installed"
            logger.warning("[MemoryMonitor] psutil is unavailable; monitoring disabled")
            return

        if self.heavy_diagnostics_enabled and not tracemalloc.is_tracing():
            tracemalloc.start(self.traceback_limit)
            self._started_tracemalloc = True

        self._task = asyncio.create_task(self._run_loop())
        self._task.add_done_callback(
            lambda task: task.exception() if not task.cancelled() else None
        )
        logger.info(
            "[MemoryMonitor] started interval=%ss threshold=%sMB",
            self.interval_seconds,
            round(self.leak_threshold_bytes / 1024 / 1024, 2),
        )

    async def stop(self) -> None:
        """Stop the background monitor."""
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

        if self._started_tracemalloc and tracemalloc.is_tracing():
            tracemalloc.stop()
            self._started_tracemalloc = False
        if self._reactive is not None:
            self._reactive = None
            self._stop_reactive_tracemalloc()

    def _stop_reactive_tracemalloc(self) -> None:
        if self._reactive_started_tracemalloc and tracemalloc.is_tracing():
            tracemalloc.stop()
        self._reactive_started_tracemalloc = False

    async def _run_loop(self) -> None:
        if not self._history:
            try:
                await self.reset_baseline()
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning(
                    "[MemoryMonitor] initial baseline capture failed: %s",
                    exc,
                    exc_info=True,
                )

        while self._running:
            try:
                await asyncio.sleep(self.interval_seconds)
                await self._sample_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # pragma: no cover - defensive logging path
                self._last_error = str(exc)
                logger.warning(
                    "[MemoryMonitor] sampling failed: %s: %s",
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )

    async def _sample_once(self) -> None:
        distributed_snapshot: dict[str, Any] | None = None
        emitted_alert = False
        async with self._state_lock:
            sample = await self._run_monitor_blocking(self._collect_process_sample)
            sample.setdefault("timestamp", utc_now())
            self._history.append(sample)

            pressure = _memory_pressure(sample)
            if self._is_suspicious_growth(sample["timestamp"]) or pressure:
                now = sample["timestamp"]
                if self._should_emit_alert(now, rss=sample["rss_bytes"], pressure=pressure):
                    emitted_alert = True
                    self._last_alert = None
                    self._last_alert_rss = int(sample["rss_bytes"])
                    if self.heavy_diagnostics_enabled:
                        try:
                            self._last_alert = await self._run_monitor_blocking(
                                self._capture_diagnostics_snapshot
                            )
                        except asyncio.TimeoutError:
                            self._last_error = "heavy diagnostics timed out"
                            self._last_alert = self._build_timeout_diagnostics_snapshot(
                                captured_at=now
                            )
                            logger.warning(
                                "[MemoryMonitor] heavy diagnostics timed out after %ss",
                                _BLOCKING_SAMPLE_TIMEOUT_SECONDS,
                            )
                    self._last_alert_at = now
                    # #1217：报警自带滚动 24h 计数，巡检可与 agent 活动量对账
                    self._alert_timestamps.append(now)
                    alert_parts = [
                        f"rss={_format_bytes_as_mb(sample['rss_bytes'])}",
                        f"growth={_format_bytes_as_mb(self._growth_bytes())}",
                        f"alerts_24h={self._count_recent_alerts(now)}",
                        f"memory_pressure={pressure}",
                        f"memory_current_bytes={sample.get('memory_current_bytes')}",
                        f"memory_limit_bytes={sample.get('memory_limit_bytes')}",
                        f"active_runs={sample.get('active_runs')}",
                        f"window_seconds={(now - self._history[0]['timestamp']).total_seconds()}",
                    ]
                    alert_parts.extend(
                        f"{field}={sample[field]}"
                        for field in _LINUX_RSS_FIELDS.values()
                        if field in sample
                    )
                    growth_summary = self._format_growth_summary(self._last_alert)
                    if growth_summary is not None:
                        alert_parts.append(f"top_growth={growth_summary}")
                    allocation_summary = self._format_allocation_summary(self._last_alert)
                    if allocation_summary is not None:
                        alert_parts.append(f"top_allocations={allocation_summary}")
                    object_summary = self._format_object_summary(self._last_alert)
                    if object_summary is not None:
                        alert_parts.append(f"top_objects={object_summary}")
                    logger.warning(
                        "[MemoryMonitor] suspicious memory growth detected %s",
                        " ".join(alert_parts),
                    )
            await self._advance_reactive_trace_locked(sample, emitted_alert)
            await self._maybe_trim_idle_heap_locked(sample)
            distributed_snapshot = await self._build_distributed_snapshot_locked()

        await self._publish_distributed_snapshot(distributed_snapshot)
        if emitted_alert and distributed_snapshot is not None:
            from src.infra.monitoring.distributed_memory_health import publish_memory_incident

            try:
                await publish_memory_incident(distributed_snapshot)
            except Exception as exc:
                logger.warning("[MemoryMonitor] failed to retain incident snapshot: %s", exc)

    def _collect_process_sample(self) -> dict[str, Any]:
        if self._process is None:
            raise RuntimeError("psutil process is unavailable")

        memory = self._process.memory_info()
        try:
            open_file_count = self._process.num_fds()  # type: ignore[attr-defined]
        except (AttributeError, NotImplementedError):
            open_file_count = len(self._process.open_files())

        from src.infra.async_utils.blocking import blocking_io_stats
        from src.infra.task.manager import get_local_task_counts

        return {
            "timestamp": utc_now(),
            "rss_bytes": int(memory.rss),
            "vms_bytes": int(memory.vms),
            "thread_count": int(self._process.num_threads()),
            "open_file_count": int(open_file_count),
            "blocking_io_lanes": blocking_io_stats(),
            "process_started_at": getattr(self._process, "create_time", lambda: None)(),
            **get_local_task_counts(),
            **_cgroup_memory(),
            **_linux_rss_breakdown(),
        }

    def _capture_diagnostics_snapshot(self) -> dict[str, Any]:
        return {
            "captured_at": utc_now().isoformat(),
            "heavy_diagnostics_enabled": self.heavy_diagnostics_enabled,
            "top_growth": self._build_growth_stats(),
            "top_allocations": self._build_allocation_stats(),
            "top_object_types": self._build_object_type_stats(),
        }

    async def reset_baseline(self) -> None:
        """Re-anchor growth tracking to the current process state."""
        distributed_snapshot: dict[str, Any] | None = None
        async with self._state_lock:
            sample = await self._run_monitor_blocking(self._collect_process_sample)
            sample.setdefault("timestamp", utc_now())

            if tracemalloc.is_tracing():
                try:
                    self._baseline_snapshot = await self._run_monitor_blocking(
                        tracemalloc.take_snapshot
                    )
                except RuntimeError:
                    self._baseline_snapshot = None
            else:
                self._baseline_snapshot = None

            self._baseline_reset_at = sample["timestamp"]
            self._history = deque([sample], maxlen=max(1, self.history_limit))
            self._last_alert = None
            self._last_alert_at = None
            self._last_alert_rss = None
            self._alert_timestamps.clear()
            distributed_snapshot = await self._build_distributed_snapshot_locked()

        await self._publish_distributed_snapshot(distributed_snapshot)

    def _format_growth_summary(self, diagnostics: dict[str, Any] | None) -> str | None:
        if not diagnostics:
            return None
        rows = diagnostics.get("top_growth") or []
        if not rows:
            return None
        return ", ".join(
            f"{row['location']} (+{_format_bytes_as_mb(int(row['size_diff_bytes']))})"
            for row in rows[:3]
        )

    def _format_allocation_summary(self, diagnostics: dict[str, Any] | None) -> str | None:
        if not diagnostics:
            return None
        rows = diagnostics.get("top_allocations") or []
        if not rows:
            return None
        return ", ".join(
            f"{row['location']} ({_format_bytes_as_mb(int(row['size_bytes']))})" for row in rows[:3]
        )

    def _format_object_summary(self, diagnostics: dict[str, Any] | None) -> str | None:
        if not diagnostics:
            return None
        rows = diagnostics.get("top_object_types") or []
        if not rows:
            return None
        return ", ".join(f"{row['type']}={int(row['count'])}" for row in rows[:3])

    def _build_growth_stats(self) -> list[dict[str, Any]]:
        if self._baseline_snapshot is None or not tracemalloc.is_tracing():
            return []

        return self._growth_rows(self._baseline_snapshot, tracemalloc.take_snapshot())

    def _growth_rows(
        self, baseline: "tracemalloc.Snapshot | None", snapshot: "tracemalloc.Snapshot"
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for stat in snapshot.compare_to(baseline, "lineno"):  # type: ignore[arg-type]
            if stat.size_diff <= 0:
                continue
            rows.append(
                {
                    "location": _format_trace_location(stat.traceback[0]),
                    "size_diff_bytes": int(stat.size_diff),
                    "count_diff": int(stat.count_diff),
                }
            )
            if len(rows) >= self.top_stats_limit:
                break

        return rows

    def _build_allocation_stats(self) -> list[dict[str, Any]]:
        if not tracemalloc.is_tracing():
            return []

        return self._allocation_rows(tracemalloc.take_snapshot())

    def _allocation_rows(self, snapshot: "tracemalloc.Snapshot") -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []

        for stat in snapshot.statistics("lineno")[: self.top_stats_limit]:
            rows.append(
                {
                    "location": _format_trace_location(stat.traceback[0]),
                    "size_bytes": int(stat.size),
                    "count": int(stat.count),
                }
            )

        return rows

    def _build_object_type_stats(self) -> list[dict[str, Any]]:
        counts = Counter(type(obj).__name__ for obj in gc.get_objects())
        return [
            {"type": object_type, "count": count}
            for object_type, count in counts.most_common(self.gc_object_limit)
        ]

    def _growth_bytes(self) -> int:
        if len(self._history) < 2:
            return 0
        return int(self._history[-1]["rss_bytes"] - self._history[0]["rss_bytes"])

    def _is_suspicious_growth(self, sampled_at: datetime) -> bool:
        del sampled_at
        if len(self._history) < self.min_samples_for_alert:
            return False

        growth_bytes = self._growth_bytes()
        if growth_bytes < self.leak_threshold_bytes:
            return False

        rss_series = [sample["rss_bytes"] for sample in self._history]
        # A small GC dip must not erase a sustained rise near the window's high-water mark.
        return max(rss_series) - rss_series[-1] <= self.leak_threshold_bytes / 4

    async def _maybe_trim_idle_heap_locked(self, sample: dict[str, Any]) -> None:
        """Hand free heap pages back to the OS once a peak is over.

        CPython and glibc keep freed memory for reuse, so RSS ratchets up with
        every peak and never falls back while idle (#1187). glibc can at least
        return the pages that are free right now; the log line shows what that
        was worth on this workload, and a useless trim halves the frequency.
        """
        if not self.idle_trim_enabled or len(self._history) < self.min_samples_for_alert:
            return
        now = sample["timestamp"]
        if (
            self._idle_trim_at is not None
            and (now - self._idle_trim_at).total_seconds() < self._idle_trim_cooldown
        ):
            return
        if sample.get("active_runs") != 0 or sample.get("queued_runs") != 0:
            return
        if not _memory_pressure(sample) and self._growth_bytes() < self.leak_threshold_bytes:
            return
        trim = _load_malloc_trim()
        if trim is None:
            self.idle_trim_enabled = False
            return
        before = int(sample["rss_bytes"])
        await self._run_monitor_blocking(lambda: trim(0))
        self._idle_trim_at = now
        after = self._current_rss()
        gain = (before - after) / before if after is not None and before else 0.0
        if gain >= _IDLE_TRIM_MIN_GAIN:
            self._idle_trim_cooldown = _IDLE_TRIM_COOLDOWN_SECONDS
        else:
            self._idle_trim_cooldown = min(
                self._idle_trim_cooldown * 2, _IDLE_TRIM_MAX_COOLDOWN_SECONDS
            )
        logger.info(
            "[MemoryMonitor] idle heap trim rss_before=%s rss_after=%s next_in=%ss",
            _format_bytes_as_mb(before),
            _format_bytes_as_mb(after) if after is not None else "unknown",
            int(self._idle_trim_cooldown),
        )

    async def reclaim_finished_run(self) -> None:
        """Release completed graph cycles before the next large checkpoint restore."""
        if not self.standalone_worker or not self.idle_trim_enabled:
            return
        from src.infra.task.manager import get_local_task_counts

        async with self._state_lock:
            if any(get_local_task_counts().values()):
                return
            before = self._current_rss()
            limit = _cgroup_memory().get("memory_limit_bytes")
            if not before or not limit or before * 2 < limit:
                return
            now = monotonic()
            if self._last_run_collection is not None:
                last_time, last_rss = self._last_run_collection
                if (
                    now - last_time < _IDLE_TRIM_COOLDOWN_SECONDS
                    and before < last_rss + self.leak_threshold_bytes
                ):
                    return
            trim = _load_malloc_trim()
            if trim is None:
                return

            def collect_and_trim() -> int:
                collected = gc.collect()
                trim(0)
                return collected

            self._last_run_collection = (now, before)
            collected = await self._run_monitor_blocking(collect_and_trim)
            after = self._current_rss()
            self._last_run_collection = (now, after if after is not None else before)
            logger.info(
                "[MemoryMonitor] completed run heap collection objects=%d "
                "rss_before=%s rss_after=%s elapsed_ms=%.0f",
                collected,
                _format_bytes_as_mb(before),
                _format_bytes_as_mb(after) if after is not None else "unknown",
                (monotonic() - now) * 1000,
            )

    def _current_rss(self) -> int | None:
        if self._process is None:
            return None
        try:
            return int(self._process.memory_info().rss)
        except Exception:
            return None

    def _should_emit_alert(
        self, now: datetime, *, rss: int | None = None, pressure: bool = False
    ) -> bool:
        if self._last_alert_at is None:
            return True
        if (now - self._last_alert_at).total_seconds() < self.alert_cooldown_seconds:
            return False
        if pressure:
            # Pressure is about the distance to the limit, not about new growth.
            return True
        # An idle high-water mark is not new growth: without this guard a plateau
        # re-alerted at every cooldown until the window slid past it (#1217 noise).
        if rss is None or self._last_alert_rss is None:
            return True
        return rss - self._last_alert_rss >= self.leak_threshold_bytes / 4

    async def _advance_reactive_trace_locked(
        self, sample: dict[str, Any], emitted_alert: bool
    ) -> None:
        """Trace allocations for a bounded window opened by a growth alert.

        Opt-in only (MEMORY_MONITOR_REACTIVE_DIAGNOSTICS): measured in production
        on 2026-12-02, tracing slowed an API pod's proxied 8 MiB download from 5s
        to 71s while a window was open, and the closing snapshot held the event
        loop past the blocking timeout. Use it on a dedicated diagnostic instance,
        not on user-facing processes. Only allocations made inside the window are
        traced, and the window ends as soon as the next alert shows what grew.
        """
        if self.heavy_diagnostics_enabled or not self.reactive_diagnostics_enabled:
            return
        now = sample["timestamp"]
        state = self._reactive
        if state is None:
            if (
                not emitted_alert
                or _memory_pressure(sample)
                or (self._reactive_not_before is not None and now < self._reactive_not_before)
            ):
                # Never add tracing overhead to a process already near its limit.
                return
            if not tracemalloc.is_tracing():
                tracemalloc.start(self.traceback_limit)
                self._reactive_started_tracemalloc = True
            state = {
                "started_at": now,
                "baseline": await self._run_monitor_blocking(tracemalloc.take_snapshot),
                "growth_captured": False,
            }
            self._reactive = state
            logger.info(
                "[MemoryMonitor] reactive trace window opened for %ss",
                int(self.reactive_window_seconds),
            )
            return

        traced_seconds = (now - state["started_at"]).total_seconds()
        # One full interval of traced allocations makes the comparison meaningful.
        capture = emitted_alert and traced_seconds >= self.interval_seconds
        expired = traced_seconds >= self.reactive_window_seconds
        if not capture and not expired:
            return
        try:
            snapshot = await self._run_monitor_blocking(tracemalloc.take_snapshot)
        except asyncio.TimeoutError:
            # The abandoned snapshot thread keeps tracemalloc's lock and the GIL for
            # long stretches. Close the window once instead of retrying the snapshot
            # on every sample, and keep the stop off the event loop: it waits for
            # that same lock.
            self._reactive = None
            self._reactive_not_before = now + timedelta(seconds=self.reactive_cooldown_seconds)
            try:
                await self._run_monitor_blocking(self._stop_reactive_tracemalloc)
            except asyncio.TimeoutError:
                self._reactive_started_tracemalloc = False
            logger.warning(
                "[MemoryMonitor] reactive trace snapshot timed out after %ss; window closed "
                "without a report, next window not before %s seconds",
                int(_BLOCKING_SAMPLE_TIMEOUT_SECONDS),
                int(self.reactive_cooldown_seconds),
            )
            return
        try:
            object_types = await self._run_monitor_blocking(self._build_object_type_stats)
        except asyncio.TimeoutError:
            object_types = []
        report: dict[str, Any] = {
            "captured_at": now.isoformat(),
            "heavy_diagnostics_enabled": False,
            "reason": "reactive_trace",
            "top_growth": self._growth_rows(state["baseline"], snapshot),
            "top_allocations": self._allocation_rows(snapshot),
            "top_object_types": object_types,
        }
        self._reactive = None
        self._reactive_not_before = now + timedelta(seconds=self.reactive_cooldown_seconds)
        self._stop_reactive_tracemalloc()
        if report["top_growth"]:
            self._last_alert = report
        logger.warning(
            "[MemoryMonitor] reactive trace window closed%s traced_seconds=%s%s%s%s",
            "" if report["top_growth"] else " (no further growth)",
            int(traced_seconds),
            _optional_summary("top_growth", self._format_growth_summary(report)),
            _optional_summary("top_allocations", self._format_allocation_summary(report)),
            _optional_summary("top_objects", self._format_object_summary(report)),
        )

    def _count_recent_alerts(self, now: datetime) -> int:
        """滚动 24h 窗口内的报警次数（丢弃窗口外记录，哨兵自身可对账）。"""
        cutoff = now.timestamp() - _ALERT_AGGREGATION_WINDOW_SECONDS
        while self._alert_timestamps and self._alert_timestamps[0].timestamp() < cutoff:
            self._alert_timestamps.popleft()
        return len(self._alert_timestamps)

    def _get_summary_locked(self) -> dict[str, Any]:
        if not settings.MEMORY_MONITOR_ENABLED:
            return {"available": False, "reason": "disabled"}

        if psutil is None:
            return {
                "available": False,
                "reason": "psutil_unavailable",
                "last_error": self._last_error,
            }

        if not self._history:
            return {"available": False, "reason": "no_samples", "last_error": self._last_error}

        latest = self._history[-1]
        no_run_start = None
        for sample in reversed(self._history):
            if sample.get("active_runs") != 0 or sample.get("queued_runs") != 0:
                break
            no_run_start = sample
        try:
            from src.infra.storage.checkpoint import get_checkpointer_diagnostics

            checkpointer = get_checkpointer_diagnostics()
        except Exception as exc:
            checkpointer = {"available": False, "last_error": str(exc)}
        return {
            "available": True,
            "rss_bytes": latest["rss_bytes"],
            **{k: latest[k] for k in _LINUX_RSS_FIELDS.values() if k in latest},
            "vms_bytes": latest["vms_bytes"],
            "thread_count": latest["thread_count"],
            "open_file_count": latest["open_file_count"],
            "history_size": len(self._history),
            "history_window_seconds": (
                latest["timestamp"] - self._history[0]["timestamp"]
            ).total_seconds(),
            "peak_rss_bytes": max(sample["rss_bytes"] for sample in self._history),
            "process_started_at": latest.get("process_started_at"),
            "active_runs": latest.get("active_runs"),
            "queued_runs": latest.get("queued_runs"),
            # Task-count samples do not cover HTTP/background work or work between samples.
            "idle_seconds": None,
            "idle_rss_change_bytes": None,
            "sampled_no_run_window_seconds": (
                latest["timestamp"] - no_run_start["timestamp"]
            ).total_seconds()
            if no_run_start
            else None,
            "sampled_no_run_rss_change_bytes": latest["rss_bytes"] - no_run_start["rss_bytes"]
            if no_run_start
            else None,
            "memory_current_bytes": latest.get("memory_current_bytes"),
            "memory_limit_bytes": latest.get("memory_limit_bytes"),
            "memory_pressure": _memory_pressure(latest),
            "growth_bytes": self._growth_bytes(),
            "suspected_leak": self._is_suspicious_growth(latest["timestamp"]),
            "alerts_24h": self._count_recent_alerts(latest["timestamp"]),
            "heavy_diagnostics_enabled": self.heavy_diagnostics_enabled,
            "reactive_tracing": self._reactive is not None,
            "tracemalloc_tracing": tracemalloc.is_tracing(),
            "sample_interval_seconds": self.interval_seconds,
            "baseline_reset_at": self._baseline_reset_at,
            "last_sample_at": latest["timestamp"],
            "last_error": self._last_error,
            "checkpointer": checkpointer,
        }

    def _build_disabled_current_snapshot_locked(
        self,
        *,
        captured_at: datetime | None = None,
    ) -> dict[str, Any]:
        return {
            "captured_at": (captured_at or utc_now()).isoformat(),
            "heavy_diagnostics_enabled": False,
            "reason": "heavy_diagnostics_disabled",
            "top_growth": [],
            "top_allocations": [],
            "top_object_types": [],
        }

    def _build_timeout_diagnostics_snapshot(
        self,
        *,
        captured_at: datetime | None = None,
    ) -> dict[str, Any]:
        return {
            "captured_at": (captured_at or utc_now()).isoformat(),
            "heavy_diagnostics_enabled": True,
            "reason": "heavy_diagnostics_timeout",
            "top_growth": [],
            "top_allocations": [],
            "top_object_types": [],
        }

    async def _resolve_snapshot_details_locked(self) -> dict[str, Any] | None:
        if not self._history:
            return None
        if self._last_alert is not None:
            return self._last_alert
        latest = self._history[-1]
        return self._build_disabled_current_snapshot_locked(
            captured_at=latest.get("timestamp") if isinstance(latest, dict) else None
        )

    async def _build_distributed_snapshot_locked(self) -> dict[str, Any] | None:
        if not self._history:
            return None

        from src.infra.monitoring.distributed_memory_health import build_instance_snapshot

        summary = self._get_summary_locked()
        details = await self._resolve_snapshot_details_locked()
        captured_at = details.get("captured_at") if isinstance(details, dict) else None
        return build_instance_snapshot(
            captured_at=captured_at,
            summary=summary,
            details=details,
        )

    async def _publish_distributed_snapshot(
        self,
        snapshot: dict[str, Any] | None,
    ) -> None:
        if snapshot is None:
            return

        try:
            from src.infra.monitoring.distributed_memory_health import publish_instance_snapshot

            await publish_instance_snapshot(snapshot, interval_seconds=self.interval_seconds)
        except Exception as exc:
            logger.warning(
                "[MemoryMonitor] failed to publish distributed snapshot: %s",
                exc,
                exc_info=True,
            )

    async def get_summary(self) -> dict[str, Any]:
        async with self._state_lock:
            return self._get_summary_locked()

    async def get_diagnostics(self, refresh: bool = False) -> dict[str, Any]:
        async with self._state_lock:
            summary = self._get_summary_locked()
            current_snapshot = self._last_alert
            if refresh and self._history and self.heavy_diagnostics_enabled:
                current_snapshot = await self._run_monitor_blocking(
                    self._capture_diagnostics_snapshot
                )
            elif refresh and self._history and not self.heavy_diagnostics_enabled:
                current_snapshot = self._build_disabled_current_snapshot_locked()

        diagnostics = {
            "summary": summary,
            "last_alert": self._last_alert,
            "last_error": self._last_error,
            "current_snapshot": current_snapshot,
        }

        return diagnostics


_memory_monitor: MemoryMonitor | None = None


def get_memory_monitor() -> MemoryMonitor:
    global _memory_monitor
    if _memory_monitor is None:
        _memory_monitor = MemoryMonitor()
    return _memory_monitor


async def close_memory_monitor() -> None:
    """Stop and release the singleton memory monitor without creating it."""
    global _memory_monitor
    monitor = _memory_monitor
    _memory_monitor = None
    if monitor is not None:
        await monitor.stop()
