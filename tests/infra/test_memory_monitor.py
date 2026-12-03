from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import src.infra.monitoring.distributed_memory_health as distributed_memory_health

_CHECKPOINTER_SUMMARY = {
    "configured_backend": "mongodb",
    "backend_enabled": True,
    "mongo_checkpointer_active": False,
    "postgres_checkpointer_active": False,
    "postgres_pool_active": False,
    "memory_saver_singleton_active": False,
    "memory_saver_cache_active": False,
    "memory_saver_cache_size": 0,
    "memory_saver_cache_limit": 200,
    "memory_saver_ttl_seconds": 3600,
}


@pytest.fixture(autouse=True)
def _enable_memory_monitor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.infra.monitoring.memory.settings.MEMORY_MONITOR_ENABLED", True)
    # Reactive tracing is opt-in here: the tests below that cover it turn it on.
    monkeypatch.setattr(
        "src.infra.monitoring.memory.settings.MEMORY_MONITOR_REACTIVE_DIAGNOSTICS", False
    )
    monkeypatch.setattr(
        "src.infra.monitoring.memory.psutil",
        SimpleNamespace(Process=lambda _pid: object()),
    )
    monkeypatch.setattr(
        "src.infra.storage.checkpoint.get_checkpointer_diagnostics",
        lambda: _CHECKPOINTER_SUMMARY,
    )

    async def _noop_publish_instance_snapshot(
        snapshot: dict[str, object],
        *,
        interval_seconds: float,
        redis_client: object | None = None,
    ) -> dict[str, object]:
        del interval_seconds, redis_client
        return snapshot

    monkeypatch.setattr(
        distributed_memory_health,
        "publish_instance_snapshot",
        _noop_publish_instance_snapshot,
    )

    async def _noop_incident(snapshot, **kwargs):
        return None

    monkeypatch.setattr(distributed_memory_health, "publish_memory_incident", _noop_incident)


@pytest.mark.asyncio
async def test_monitor_marks_suspicious_growth_when_rss_keeps_rising() -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    rss_values = iter([100 * 1024 * 1024, 150 * 1024 * 1024, 230 * 1024 * 1024])
    diagnostics_calls: list[int] = []

    monitor = MemoryMonitor(
        interval_seconds=60.0,
        history_limit=10,
        leak_threshold_bytes=64 * 1024 * 1024,
        min_samples_for_alert=3,
        alert_cooldown_seconds=0.0,
        heavy_diagnostics_enabled=True,
    )

    def _fake_process_sample() -> dict[str, int]:
        return {
            "rss_bytes": next(rss_values),
            "vms_bytes": 400 * 1024 * 1024,
            "thread_count": 12,
            "open_file_count": 3,
        }

    def _fake_capture_diagnostics() -> dict[str, object]:
        diagnostics_calls.append(1)
        return {
            "top_growth": [{"location": "src/example.py:10", "size_diff_bytes": 1024}],
            "top_allocations": [{"location": "src/example.py:10", "size_bytes": 2048}],
            "top_object_types": [{"type": "dict", "count": 42}],
        }

    monitor._collect_process_sample = _fake_process_sample  # type: ignore[method-assign]
    monitor._capture_diagnostics_snapshot = _fake_capture_diagnostics  # type: ignore[method-assign]
    monitor._build_distributed_snapshot_locked = lambda: asyncio.sleep(0, result=None)  # type: ignore[method-assign]

    await monitor._sample_once()
    await monitor._sample_once()
    await monitor._sample_once()

    summary = await monitor.get_summary()
    diagnostics = await monitor.get_diagnostics()

    assert summary["suspected_leak"] is True
    assert summary["growth_bytes"] == 130 * 1024 * 1024
    assert diagnostics_calls == [1]
    assert diagnostics["last_alert"]["top_growth"][0]["location"] == "src/example.py:10"


@pytest.mark.asyncio
async def test_monitor_logs_hotspot_summary_when_alert_fires(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    rss_values = iter([100 * 1024 * 1024, 150 * 1024 * 1024, 230 * 1024 * 1024])

    monitor = MemoryMonitor(
        interval_seconds=60.0,
        history_limit=10,
        leak_threshold_bytes=64 * 1024 * 1024,
        min_samples_for_alert=3,
        alert_cooldown_seconds=0.0,
        heavy_diagnostics_enabled=True,
    )

    def _fake_process_sample() -> dict[str, int]:
        return {
            "rss_bytes": next(rss_values),
            "vms_bytes": 400 * 1024 * 1024,
            "thread_count": 12,
            "open_file_count": 3,
        }

    def _fake_capture_diagnostics() -> dict[str, object]:
        return {
            "top_growth": [{"location": "src/leaky.py:88", "size_diff_bytes": 64 * 1024 * 1024}],
            "top_allocations": [{"location": "src/cache.py:21", "size_bytes": 32 * 1024 * 1024}],
            "top_object_types": [{"type": "dict", "count": 4200}],
        }

    monitor._collect_process_sample = _fake_process_sample  # type: ignore[method-assign]
    monitor._capture_diagnostics_snapshot = _fake_capture_diagnostics  # type: ignore[method-assign]
    monitor._build_distributed_snapshot_locked = lambda: asyncio.sleep(0, result=None)  # type: ignore[method-assign]

    with caplog.at_level("WARNING", logger="src.infra.monitoring.memory"):
        await monitor._sample_once()
        await monitor._sample_once()
        await monitor._sample_once()

    assert "src/leaky.py:88" in caplog.text
    assert "src/cache.py:21" in caplog.text
    assert "dict=4200" in caplog.text


@pytest.mark.asyncio
async def test_monitor_omits_empty_hotspot_fields_from_alert_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    rss_values = iter([100 * 1024 * 1024, 150 * 1024 * 1024, 230 * 1024 * 1024])

    monitor = MemoryMonitor(
        interval_seconds=60.0,
        history_limit=10,
        leak_threshold_bytes=64 * 1024 * 1024,
        min_samples_for_alert=3,
        alert_cooldown_seconds=0.0,
        heavy_diagnostics_enabled=True,
    )

    def _fake_process_sample() -> dict[str, int]:
        return {
            "rss_bytes": next(rss_values),
            "vms_bytes": 400 * 1024 * 1024,
            "thread_count": 12,
            "open_file_count": 3,
        }

    def _fake_capture_diagnostics() -> dict[str, object]:
        return {
            "top_growth": [],
            "top_allocations": [],
            "top_object_types": [],
        }

    monitor._collect_process_sample = _fake_process_sample  # type: ignore[method-assign]
    monitor._capture_diagnostics_snapshot = _fake_capture_diagnostics  # type: ignore[method-assign]
    monitor._build_distributed_snapshot_locked = lambda: asyncio.sleep(0, result=None)  # type: ignore[method-assign]

    with caplog.at_level("WARNING", logger="src.infra.monitoring.memory"):
        await monitor._sample_once()
        await monitor._sample_once()
        await monitor._sample_once()

    assert "[MemoryMonitor] suspicious memory growth detected rss=" in caplog.text
    assert "top_growth=" not in caplog.text
    assert "top_allocations=" not in caplog.text
    assert "top_objects=" not in caplog.text


@pytest.mark.asyncio
async def test_monitor_summary_reports_not_available_before_sampling() -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    monitor = MemoryMonitor()

    assert (await monitor.get_summary())["available"] is False


@pytest.mark.asyncio
async def test_reset_baseline_reanchors_growth_window() -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    monitor = MemoryMonitor(interval_seconds=60.0, history_limit=10)

    first_timestamp = datetime(2026, 4, 30, 3, 20, tzinfo=timezone.utc)
    samples = iter(
        [
            {
                "timestamp": first_timestamp,
                "rss_bytes": 100 * 1024 * 1024,
                "vms_bytes": 400 * 1024 * 1024,
                "thread_count": 12,
                "open_file_count": 3,
            },
            {
                "timestamp": first_timestamp + timedelta(minutes=1),
                "rss_bytes": 180 * 1024 * 1024,
                "vms_bytes": 420 * 1024 * 1024,
                "thread_count": 12,
                "open_file_count": 3,
            },
            {
                "timestamp": first_timestamp + timedelta(minutes=2),
                "rss_bytes": 210 * 1024 * 1024,
                "vms_bytes": 430 * 1024 * 1024,
                "thread_count": 12,
                "open_file_count": 3,
            },
        ]
    )

    monitor._collect_process_sample = lambda: next(samples)  # type: ignore[method-assign]
    monitor._build_distributed_snapshot_locked = lambda: asyncio.sleep(0, result=None)  # type: ignore[method-assign]

    await monitor._sample_once()
    await monitor._sample_once()

    assert (await monitor.get_summary())["growth_bytes"] == 80 * 1024 * 1024

    await monitor.reset_baseline()
    summary = await monitor.get_summary()

    assert summary["growth_bytes"] == 0
    assert summary["history_size"] == 1
    assert summary["baseline_reset_at"] == first_timestamp + timedelta(minutes=2)


@pytest.mark.asyncio
async def test_reset_baseline_clears_previous_alert_state() -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    monitor = MemoryMonitor(interval_seconds=60.0, history_limit=10)
    reset_timestamp = datetime(2026, 4, 30, 3, 25, tzinfo=timezone.utc)

    monitor._collect_process_sample = lambda: {
        "timestamp": reset_timestamp,
        "rss_bytes": 220 * 1024 * 1024,
        "vms_bytes": 440 * 1024 * 1024,
        "thread_count": 12,
        "open_file_count": 4,
    }  # type: ignore[method-assign]
    monitor._build_distributed_snapshot_locked = lambda: asyncio.sleep(0, result=None)  # type: ignore[method-assign]
    monitor._last_alert = {"captured_at": "2026-04-30T03:24:00+00:00"}
    monitor._last_alert_at = reset_timestamp - timedelta(minutes=1)

    await monitor.reset_baseline()

    diagnostics = await monitor.get_diagnostics()

    assert diagnostics["last_alert"] is None
    assert diagnostics["summary"]["baseline_reset_at"] == reset_timestamp


@pytest.mark.asyncio
async def test_reset_baseline_publishes_fresh_instance_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    reset_timestamp = datetime(2026, 4, 30, 3, 25, tzinfo=timezone.utc)
    published_calls: list[tuple[dict[str, object], float]] = []
    built_snapshots: list[dict[str, object]] = []

    monitor = MemoryMonitor(
        interval_seconds=45.0,
        history_limit=10,
        heavy_diagnostics_enabled=True,
    )
    monitor._collect_process_sample = lambda: {  # type: ignore[method-assign]
        "timestamp": reset_timestamp,
        "rss_bytes": 220 * 1024 * 1024,
        "vms_bytes": 440 * 1024 * 1024,
        "thread_count": 12,
        "open_file_count": 4,
    }
    monitor._capture_diagnostics_snapshot = lambda: {  # type: ignore[method-assign]
        "captured_at": "2026-04-30T03:25:30+00:00",
        "top_growth": [{"location": "src/reset.py:10", "size_diff_bytes": 1024}],
        "top_allocations": [{"location": "src/reset.py:10", "size_bytes": 2048}],
        "top_object_types": [{"type": "dict", "count": 10}],
    }
    monitor._last_alert = {"captured_at": "2026-04-30T03:24:00+00:00"}
    monitor._last_alert_at = reset_timestamp - timedelta(minutes=1)

    def _fake_build_instance_snapshot(
        *,
        instance_id: str | None = None,
        captured_at: object | None = None,
        summary: dict[str, object] | None = None,
        details: dict[str, object] | None = None,
    ) -> dict[str, object]:
        snapshot = {
            "instance_id": instance_id,
            "captured_at": captured_at,
            "summary": summary,
            "details": details,
        }
        built_snapshots.append(snapshot)
        return snapshot

    async def _fake_publish_instance_snapshot(
        snapshot: dict[str, object],
        *,
        interval_seconds: float,
        redis_client: object | None = None,
    ) -> dict[str, object]:
        del redis_client
        published_calls.append((snapshot, interval_seconds))
        return snapshot

    monkeypatch.setattr(
        distributed_memory_health,
        "build_instance_snapshot",
        _fake_build_instance_snapshot,
    )
    monkeypatch.setattr(
        distributed_memory_health,
        "publish_instance_snapshot",
        _fake_publish_instance_snapshot,
    )

    await monitor.reset_baseline()

    assert len(built_snapshots) == 1
    assert built_snapshots[0]["captured_at"] == "2026-04-30T03:25:00+00:00"
    assert built_snapshots[0]["summary"] == {
        "available": True,
        "rss_bytes": 220 * 1024 * 1024,
        "vms_bytes": 440 * 1024 * 1024,
        "thread_count": 12,
        "open_file_count": 4,
        "history_size": 1,
        "growth_bytes": 0,
        "suspected_leak": False,
        "alerts_24h": 0,
        "heavy_diagnostics_enabled": True,
        "reactive_tracing": False,
        "tracemalloc_tracing": False,
        "sample_interval_seconds": 45.0,
        "baseline_reset_at": reset_timestamp,
        "last_sample_at": reset_timestamp,
        "last_error": None,
        "history_window_seconds": 0.0,
        "peak_rss_bytes": 220 * 1024 * 1024,
        "process_started_at": None,
        "active_runs": None,
        "queued_runs": None,
        "idle_seconds": None,
        "idle_rss_change_bytes": None,
        "sampled_no_run_window_seconds": None,
        "sampled_no_run_rss_change_bytes": None,
        "memory_current_bytes": None,
        "memory_limit_bytes": None,
        "memory_pressure": False,
        "checkpointer": _CHECKPOINTER_SUMMARY,
    }
    assert built_snapshots[0]["details"] == {
        "captured_at": "2026-04-30T03:25:00+00:00",
        "heavy_diagnostics_enabled": False,
        "reason": "heavy_diagnostics_disabled",
        "top_growth": [],
        "top_allocations": [],
        "top_object_types": [],
    }
    assert published_calls == [(built_snapshots[0], 45.0)]


@pytest.mark.asyncio
async def test_sample_once_publishes_current_snapshot_when_no_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    sample_timestamp = datetime(2026, 4, 30, 3, 25, tzinfo=timezone.utc)
    published_calls: list[tuple[dict[str, object], float]] = []
    built_snapshots: list[dict[str, object]] = []

    monitor = MemoryMonitor(
        interval_seconds=60.0,
        history_limit=10,
        leak_threshold_bytes=1024 * 1024 * 1024,
        min_samples_for_alert=2,
        heavy_diagnostics_enabled=True,
    )
    monitor._collect_process_sample = lambda: {  # type: ignore[method-assign]
        "timestamp": sample_timestamp,
        "rss_bytes": 220 * 1024 * 1024,
        "vms_bytes": 440 * 1024 * 1024,
        "thread_count": 12,
        "open_file_count": 4,
    }
    monitor._capture_diagnostics_snapshot = lambda: {  # type: ignore[method-assign]
        "captured_at": "2026-04-30T03:25:30+00:00",
        "top_growth": [{"location": "src/current.py:10", "size_diff_bytes": 4096}],
        "top_allocations": [{"location": "src/current.py:10", "size_bytes": 8192}],
        "top_object_types": [{"type": "list", "count": 6}],
    }

    def _fake_build_instance_snapshot(
        *,
        instance_id: str | None = None,
        captured_at: object | None = None,
        summary: dict[str, object] | None = None,
        details: dict[str, object] | None = None,
    ) -> dict[str, object]:
        snapshot = {
            "instance_id": instance_id,
            "captured_at": captured_at,
            "summary": summary,
            "details": details,
        }
        built_snapshots.append(snapshot)
        return snapshot

    async def _fake_publish_instance_snapshot(
        snapshot: dict[str, object],
        *,
        interval_seconds: float,
        redis_client: object | None = None,
    ) -> dict[str, object]:
        del redis_client
        published_calls.append((snapshot, interval_seconds))
        return snapshot

    monkeypatch.setattr(
        distributed_memory_health,
        "build_instance_snapshot",
        _fake_build_instance_snapshot,
    )
    monkeypatch.setattr(
        distributed_memory_health,
        "publish_instance_snapshot",
        _fake_publish_instance_snapshot,
    )

    await monitor._sample_once()

    assert len(built_snapshots) == 1
    assert built_snapshots[0]["captured_at"] == "2026-04-30T03:25:00+00:00"
    assert built_snapshots[0]["summary"] == {
        "available": True,
        "rss_bytes": 220 * 1024 * 1024,
        "vms_bytes": 440 * 1024 * 1024,
        "thread_count": 12,
        "open_file_count": 4,
        "history_size": 1,
        "growth_bytes": 0,
        "suspected_leak": False,
        "alerts_24h": 0,
        "heavy_diagnostics_enabled": True,
        "reactive_tracing": False,
        "tracemalloc_tracing": False,
        "sample_interval_seconds": 60.0,
        "baseline_reset_at": None,
        "last_sample_at": sample_timestamp,
        "last_error": None,
        "history_window_seconds": 0.0,
        "peak_rss_bytes": 220 * 1024 * 1024,
        "process_started_at": None,
        "active_runs": None,
        "queued_runs": None,
        "idle_seconds": None,
        "idle_rss_change_bytes": None,
        "sampled_no_run_window_seconds": None,
        "sampled_no_run_rss_change_bytes": None,
        "memory_current_bytes": None,
        "memory_limit_bytes": None,
        "memory_pressure": False,
        "checkpointer": _CHECKPOINTER_SUMMARY,
    }
    assert built_snapshots[0]["details"] == {
        "captured_at": "2026-04-30T03:25:00+00:00",
        "heavy_diagnostics_enabled": False,
        "reason": "heavy_diagnostics_disabled",
        "top_growth": [],
        "top_allocations": [],
        "top_object_types": [],
    }
    assert published_calls == [(built_snapshots[0], 60.0)]


@pytest.mark.asyncio
async def test_sample_once_publishes_last_alert_snapshot_when_alert_fires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    first_timestamp = datetime(2026, 4, 30, 3, 25, tzinfo=timezone.utc)
    second_timestamp = first_timestamp + timedelta(minutes=1)
    samples = iter(
        [
            {
                "timestamp": first_timestamp,
                "rss_bytes": 100 * 1024 * 1024,
                "vms_bytes": 400 * 1024 * 1024,
                "thread_count": 12,
                "open_file_count": 3,
            },
            {
                "timestamp": second_timestamp,
                "rss_bytes": 220 * 1024 * 1024,
                "vms_bytes": 440 * 1024 * 1024,
                "thread_count": 12,
                "open_file_count": 4,
            },
        ]
    )
    alert_snapshot = {
        "captured_at": "2026-04-30T03:26:30+00:00",
        "top_growth": [{"location": "src/leaky.py:88", "size_diff_bytes": 64 * 1024 * 1024}],
        "top_allocations": [{"location": "src/cache.py:21", "size_bytes": 32 * 1024 * 1024}],
        "top_object_types": [{"type": "dict", "count": 4200}],
    }
    diagnostics_calls: list[int] = []
    published_calls: list[tuple[dict[str, object], float]] = []
    built_snapshots: list[dict[str, object]] = []

    monitor = MemoryMonitor(
        interval_seconds=60.0,
        history_limit=10,
        leak_threshold_bytes=64 * 1024 * 1024,
        min_samples_for_alert=2,
        alert_cooldown_seconds=0.0,
        heavy_diagnostics_enabled=True,
    )
    monitor._collect_process_sample = lambda: next(samples)  # type: ignore[method-assign]

    def _capture() -> dict[str, object]:
        diagnostics_calls.append(1)
        return alert_snapshot

    monitor._capture_diagnostics_snapshot = _capture  # type: ignore[method-assign]

    def _fake_build_instance_snapshot(
        *,
        instance_id: str | None = None,
        captured_at: object | None = None,
        summary: dict[str, object] | None = None,
        details: dict[str, object] | None = None,
    ) -> dict[str, object]:
        snapshot = {
            "instance_id": instance_id,
            "captured_at": captured_at,
            "summary": summary,
            "details": details,
        }
        built_snapshots.append(snapshot)
        return snapshot

    async def _fake_publish_instance_snapshot(
        snapshot: dict[str, object],
        *,
        interval_seconds: float,
        redis_client: object | None = None,
    ) -> dict[str, object]:
        del redis_client
        published_calls.append((snapshot, interval_seconds))
        return snapshot

    monkeypatch.setattr(
        distributed_memory_health,
        "build_instance_snapshot",
        _fake_build_instance_snapshot,
    )
    monkeypatch.setattr(
        distributed_memory_health,
        "publish_instance_snapshot",
        _fake_publish_instance_snapshot,
    )

    await monitor._sample_once()
    await monitor._sample_once()

    assert diagnostics_calls == [1]
    assert len(built_snapshots) == 2
    assert built_snapshots[-1]["captured_at"] == "2026-04-30T03:26:30+00:00"
    assert built_snapshots[-1]["summary"] == {
        "available": True,
        "rss_bytes": 220 * 1024 * 1024,
        "vms_bytes": 440 * 1024 * 1024,
        "thread_count": 12,
        "open_file_count": 4,
        "history_size": 2,
        "growth_bytes": 120 * 1024 * 1024,
        "suspected_leak": True,
        "alerts_24h": 1,
        "heavy_diagnostics_enabled": True,
        "reactive_tracing": False,
        "tracemalloc_tracing": False,
        "sample_interval_seconds": 60.0,
        "baseline_reset_at": None,
        "last_sample_at": second_timestamp,
        "last_error": None,
        "history_window_seconds": 60.0,
        "peak_rss_bytes": 220 * 1024 * 1024,
        "process_started_at": None,
        "active_runs": None,
        "queued_runs": None,
        "idle_seconds": None,
        "idle_rss_change_bytes": None,
        "sampled_no_run_window_seconds": None,
        "sampled_no_run_rss_change_bytes": None,
        "memory_current_bytes": None,
        "memory_limit_bytes": None,
        "memory_pressure": False,
        "checkpointer": _CHECKPOINTER_SUMMARY,
    }
    assert built_snapshots[-1]["details"] == alert_snapshot
    assert published_calls[-1] == (built_snapshots[-1], 60.0)


@pytest.mark.asyncio
async def test_sample_once_records_alert_when_heavy_diagnostics_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    first_timestamp = datetime(2026, 4, 30, 3, 25, tzinfo=timezone.utc)
    second_timestamp = first_timestamp + timedelta(minutes=1)
    samples = iter(
        [
            {
                "timestamp": first_timestamp,
                "rss_bytes": 100 * 1024 * 1024,
                "vms_bytes": 400 * 1024 * 1024,
                "thread_count": 12,
                "open_file_count": 3,
            },
            {
                "timestamp": second_timestamp,
                "rss_bytes": 220 * 1024 * 1024,
                "vms_bytes": 440 * 1024 * 1024,
                "thread_count": 12,
                "open_file_count": 4,
            },
        ]
    )
    built_snapshots: list[dict[str, object]] = []
    published_calls: list[tuple[dict[str, object], float]] = []

    monitor = MemoryMonitor(
        interval_seconds=60.0,
        history_limit=10,
        leak_threshold_bytes=64 * 1024 * 1024,
        min_samples_for_alert=2,
        alert_cooldown_seconds=300.0,
        heavy_diagnostics_enabled=True,
    )
    monitor._collect_process_sample = lambda: next(samples)  # type: ignore[method-assign]

    def _capture() -> dict[str, object]:
        raise AssertionError("timeout is injected before diagnostics run")

    async def _run_monitor_blocking(func, *, timeout: float = 10.0):  # type: ignore[no-untyped-def]
        del timeout
        if func is _capture:
            raise asyncio.TimeoutError
        return func()

    monitor._capture_diagnostics_snapshot = _capture  # type: ignore[method-assign]
    monitor._run_monitor_blocking = _run_monitor_blocking  # type: ignore[method-assign]

    def _fake_build_instance_snapshot(
        *,
        instance_id: str | None = None,
        captured_at: object | None = None,
        summary: dict[str, object] | None = None,
        details: dict[str, object] | None = None,
    ) -> dict[str, object]:
        snapshot = {
            "instance_id": instance_id,
            "captured_at": captured_at,
            "summary": summary,
            "details": details,
        }
        built_snapshots.append(snapshot)
        return snapshot

    async def _fake_publish_instance_snapshot(
        snapshot: dict[str, object],
        *,
        interval_seconds: float,
        redis_client: object | None = None,
    ) -> dict[str, object]:
        del redis_client
        published_calls.append((snapshot, interval_seconds))
        return snapshot

    monkeypatch.setattr(
        distributed_memory_health,
        "build_instance_snapshot",
        _fake_build_instance_snapshot,
    )
    monkeypatch.setattr(
        distributed_memory_health,
        "publish_instance_snapshot",
        _fake_publish_instance_snapshot,
    )

    await monitor._sample_once()
    await monitor._sample_once()

    diagnostics = await monitor.get_diagnostics()

    assert diagnostics["last_error"] == "heavy diagnostics timed out"
    assert diagnostics["last_alert"] == {
        "captured_at": "2026-04-30T03:26:00+00:00",
        "heavy_diagnostics_enabled": True,
        "reason": "heavy_diagnostics_timeout",
        "top_growth": [],
        "top_allocations": [],
        "top_object_types": [],
    }
    assert built_snapshots[-1]["details"] == diagnostics["last_alert"]
    assert built_snapshots[-1]["summary"]["last_error"] == "heavy diagnostics timed out"
    assert published_calls[-1] == (built_snapshots[-1], 60.0)


@pytest.mark.asyncio
async def test_sample_once_swallow_publish_failures_without_breaking_sampling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    sample_timestamp = datetime(2026, 4, 30, 3, 25, tzinfo=timezone.utc)
    built_snapshots: list[dict[str, object]] = []
    publish_attempts: list[tuple[dict[str, object], float]] = []

    monitor = MemoryMonitor(
        interval_seconds=30.0,
        history_limit=10,
        leak_threshold_bytes=1024 * 1024 * 1024,
        min_samples_for_alert=2,
        heavy_diagnostics_enabled=False,
    )
    monitor._collect_process_sample = lambda: {  # type: ignore[method-assign]
        "timestamp": sample_timestamp,
        "rss_bytes": 220 * 1024 * 1024,
        "vms_bytes": 440 * 1024 * 1024,
        "thread_count": 12,
        "open_file_count": 4,
    }

    def _fake_build_instance_snapshot(
        *,
        instance_id: str | None = None,
        captured_at: object | None = None,
        summary: dict[str, object] | None = None,
        details: dict[str, object] | None = None,
    ) -> dict[str, object]:
        snapshot = {
            "instance_id": instance_id,
            "captured_at": captured_at,
            "summary": summary,
            "details": details,
        }
        built_snapshots.append(snapshot)
        return snapshot

    async def _failing_publish_instance_snapshot(
        snapshot: dict[str, object],
        *,
        interval_seconds: float,
        redis_client: object | None = None,
    ) -> dict[str, object]:
        del snapshot, interval_seconds, redis_client
        publish_attempts.append((built_snapshots[-1], 30.0))
        raise RuntimeError("redis unavailable")

    monkeypatch.setattr(
        distributed_memory_health,
        "build_instance_snapshot",
        _fake_build_instance_snapshot,
    )
    monkeypatch.setattr(
        distributed_memory_health,
        "publish_instance_snapshot",
        _failing_publish_instance_snapshot,
    )

    await monitor._sample_once()

    summary = await monitor.get_summary()
    diagnostics = await monitor.get_diagnostics(refresh=True)

    assert len(built_snapshots) == 1
    assert publish_attempts == [(built_snapshots[0], 30.0)]
    assert summary["available"] is True
    assert summary["rss_bytes"] == 220 * 1024 * 1024
    assert summary["history_size"] == 1
    assert diagnostics["last_alert"] is None
    assert diagnostics["current_snapshot"] == {
        "captured_at": diagnostics["current_snapshot"]["captured_at"],
        "heavy_diagnostics_enabled": False,
        "reason": "heavy_diagnostics_disabled",
        "top_growth": [],
        "top_allocations": [],
        "top_object_types": [],
    }


@pytest.mark.asyncio
async def test_get_diagnostics_skips_live_snapshot_when_refresh_is_false() -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    monitor = MemoryMonitor(interval_seconds=60.0, history_limit=10)
    monitor._history.append(
        {
            "timestamp": datetime(2026, 4, 30, 3, 25, tzinfo=timezone.utc),
            "rss_bytes": 220 * 1024 * 1024,
            "vms_bytes": 440 * 1024 * 1024,
            "thread_count": 12,
            "open_file_count": 4,
        }
    )
    called = False

    def _capture() -> dict[str, object]:
        nonlocal called
        called = True
        return {"captured_at": "2026-04-30T03:26:00+00:00"}

    monitor._capture_diagnostics_snapshot = _capture  # type: ignore[method-assign]

    diagnostics = await monitor.get_diagnostics(refresh=False)

    assert diagnostics["current_snapshot"] is None
    assert called is False


@pytest.mark.asyncio
async def test_get_diagnostics_refreshes_live_snapshot_when_requested() -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    monitor = MemoryMonitor(
        interval_seconds=60.0,
        history_limit=10,
        heavy_diagnostics_enabled=True,
    )
    monitor._history.append(
        {
            "timestamp": datetime(2026, 4, 30, 3, 25, tzinfo=timezone.utc),
            "rss_bytes": 220 * 1024 * 1024,
            "vms_bytes": 440 * 1024 * 1024,
            "thread_count": 12,
            "open_file_count": 4,
        }
    )

    monitor._capture_diagnostics_snapshot = lambda: {  # type: ignore[method-assign]
        "captured_at": "2026-04-30T03:26:00+00:00"
    }

    diagnostics = await monitor.get_diagnostics(refresh=True)

    assert diagnostics["current_snapshot"] == {"captured_at": "2026-04-30T03:26:00+00:00"}


@pytest.mark.asyncio
async def test_monitor_skips_heavy_diagnostics_when_disabled() -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    rss_values = iter([100 * 1024 * 1024, 150 * 1024 * 1024, 230 * 1024 * 1024])
    diagnostics_calls: list[int] = []

    monitor = MemoryMonitor(
        interval_seconds=60.0,
        history_limit=10,
        leak_threshold_bytes=64 * 1024 * 1024,
        min_samples_for_alert=3,
        alert_cooldown_seconds=0.0,
        heavy_diagnostics_enabled=False,
    )

    monitor._collect_process_sample = lambda: {  # type: ignore[method-assign]
        "rss_bytes": next(rss_values),
        "vms_bytes": 400 * 1024 * 1024,
        "thread_count": 12,
        "open_file_count": 3,
    }

    def _fake_capture_diagnostics() -> dict[str, object]:
        diagnostics_calls.append(1)
        return {"captured_at": "unexpected"}

    monitor._capture_diagnostics_snapshot = _fake_capture_diagnostics  # type: ignore[method-assign]

    await monitor._sample_once()
    await monitor._sample_once()
    await monitor._sample_once()

    summary = await monitor.get_summary()
    diagnostics = await monitor.get_diagnostics(refresh=True)

    assert summary["suspected_leak"] is True
    assert summary["heavy_diagnostics_enabled"] is False
    assert diagnostics_calls == []
    assert diagnostics["last_alert"] is None
    assert diagnostics["current_snapshot"]["reason"] == "heavy_diagnostics_disabled"


@pytest.mark.asyncio
async def test_start_does_not_enable_tracemalloc_when_heavy_diagnostics_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    monitor = MemoryMonitor(heavy_diagnostics_enabled=False)
    start_calls: list[int] = []
    stop_calls: list[int] = []
    release_loop = asyncio.Event()
    loop_started = asyncio.Event()

    monkeypatch.setattr("src.infra.monitoring.memory.tracemalloc.is_tracing", lambda: False)
    monkeypatch.setattr(
        "src.infra.monitoring.memory.tracemalloc.start",
        lambda *_args, **_kwargs: start_calls.append(1),
    )
    monkeypatch.setattr(
        "src.infra.monitoring.memory.tracemalloc.stop",
        lambda: stop_calls.append(1),
    )

    async def _fake_run_loop() -> None:
        loop_started.set()
        await release_loop.wait()

    monkeypatch.setattr(monitor, "_run_loop", _fake_run_loop)

    await monitor.start()
    await asyncio.wait_for(loop_started.wait(), timeout=0.05)
    release_loop.set()
    await monitor.stop()

    assert start_calls == []
    assert stop_calls == []


@pytest.mark.asyncio
async def test_close_memory_monitor_stops_and_releases_singleton() -> None:
    from src.infra.monitoring import memory as memory_module
    from src.infra.monitoring.memory import MemoryMonitor

    monitor = MemoryMonitor(interval_seconds=60.0, history_limit=10)
    memory_module._memory_monitor = monitor

    await memory_module.close_memory_monitor()

    assert memory_module._memory_monitor is None


@pytest.mark.asyncio
async def test_close_memory_monitor_does_not_create_monitor_when_unused() -> None:
    from src.infra.monitoring import memory as memory_module

    memory_module._memory_monitor = None

    await memory_module.close_memory_monitor()

    assert memory_module._memory_monitor is None


@pytest.mark.asyncio
async def test_start_returns_without_waiting_for_initial_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.infra.monitoring.memory import MemoryMonitor

    monitor = MemoryMonitor(interval_seconds=60.0, history_limit=10)
    release_loop = asyncio.Event()
    loop_started = asyncio.Event()

    def _blocking_reset_baseline() -> None:
        time.sleep(0.2)

    async def _fake_run_loop() -> None:
        loop_started.set()
        await release_loop.wait()

    monkeypatch.setattr(monitor, "reset_baseline", _blocking_reset_baseline)
    monkeypatch.setattr(monitor, "_run_loop", _fake_run_loop)

    await asyncio.wait_for(monitor.start(), timeout=0.05)
    await asyncio.wait_for(loop_started.wait(), timeout=0.05)

    release_loop.set()
    await monitor.stop()


@pytest.mark.asyncio
async def test_alert_log_and_summary_track_rolling_24h_alert_count(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#1217：每条报警与 summary 携带滚动 24h 报警数，供巡检与 agent 活动量对账。"""
    from src.infra.monitoring.memory import MemoryMonitor
    from src.infra.utils.datetime import utc_now

    rss_values = iter([100, 150, 230, 260])
    started = utc_now()
    timestamps = iter(
        [
            started,
            started + timedelta(minutes=10),
            started + timedelta(minutes=20),
            started + timedelta(minutes=30),
        ]
    )

    monitor = MemoryMonitor(
        interval_seconds=60.0,
        history_limit=10,
        leak_threshold_bytes=64 * 1024 * 1024,
        min_samples_for_alert=3,
        alert_cooldown_seconds=0.0,
        heavy_diagnostics_enabled=False,
    )

    def _fake_process_sample() -> dict[str, object]:
        return {
            "timestamp": next(timestamps),
            "rss_bytes": next(rss_values) * 1024 * 1024,
            "vms_bytes": 400 * 1024 * 1024,
            "thread_count": 12,
            "open_file_count": 3,
        }

    monitor._collect_process_sample = _fake_process_sample  # type: ignore[method-assign]
    monitor._build_distributed_snapshot_locked = lambda: asyncio.sleep(0, result=None)  # type: ignore[method-assign]

    with caplog.at_level("WARNING", logger="src.infra.monitoring.memory"):
        await monitor._sample_once()
        await monitor._sample_once()
        await monitor._sample_once()

    assert "alerts_24h=1" in caplog.text

    await monitor._sample_once()

    assert "alerts_24h=2" in caplog.text
    summary = await monitor.get_summary()
    assert summary["alerts_24h"] == 2


@pytest.mark.asyncio
async def test_alert_count_window_drops_entries_older_than_24h() -> None:
    from src.infra.monitoring.memory import MemoryMonitor
    from src.infra.utils.datetime import utc_now

    monitor = MemoryMonitor(heavy_diagnostics_enabled=False)
    now = utc_now()
    monitor._alert_timestamps.append(now - timedelta(hours=25))
    monitor._alert_timestamps.append(now - timedelta(hours=1))
    monitor._alert_timestamps.append(now)

    assert monitor._count_recent_alerts(now) == 2


@pytest.mark.asyncio
async def test_reset_baseline_clears_rolling_alert_count() -> None:
    from src.infra.monitoring.memory import MemoryMonitor
    from src.infra.utils.datetime import utc_now

    monitor = MemoryMonitor(heavy_diagnostics_enabled=False)

    def _fake_process_sample() -> dict[str, object]:
        return {
            "rss_bytes": 100 * 1024 * 1024,
            "vms_bytes": 200 * 1024 * 1024,
            "thread_count": 4,
            "open_file_count": 5,
        }

    monitor._collect_process_sample = _fake_process_sample  # type: ignore[method-assign]
    monitor._alert_timestamps.append(utc_now())

    await monitor.reset_baseline()

    assert monitor._count_recent_alerts(utc_now()) == 0


# ── Alert noise and evidence without heavy diagnostics (#1217, #1244) ──────────


def _sample_series(memory_module, rss_values, *, minutes: int = 10, **extra):
    """A monitor fed a fixed RSS series, one sample every `minutes`."""
    from src.infra.utils.datetime import utc_now

    started = utc_now()
    timestamps = iter(
        started + timedelta(minutes=minutes * index) for index in range(len(rss_values))
    )
    rss = iter(rss_values)
    monitor = memory_module.MemoryMonitor(
        interval_seconds=60.0,
        history_limit=10,
        leak_threshold_bytes=64 * 1024 * 1024,
        min_samples_for_alert=3,
        alert_cooldown_seconds=0.0,
        heavy_diagnostics_enabled=False,
    )

    def _fake_process_sample() -> dict[str, object]:
        return {
            "timestamp": next(timestamps),
            "rss_bytes": next(rss) * 1024 * 1024,
            "vms_bytes": 400 * 1024 * 1024,
            "thread_count": 12,
            "open_file_count": 3,
            **extra,
        }

    monitor._collect_process_sample = _fake_process_sample  # type: ignore[method-assign]
    monitor._build_distributed_snapshot_locked = lambda: asyncio.sleep(0, result=None)  # type: ignore[method-assign]
    return monitor


def _growth_log_count(caplog: pytest.LogCaptureFixture) -> int:
    return sum(
        "suspicious memory growth detected" in record.getMessage() for record in caplog.records
    )


def _fake_tracemalloc(monkeypatch: pytest.MonkeyPatch, *, growth: bool = False) -> SimpleNamespace:
    """Stand-in tracemalloc whose snapshots report growth only when asked to."""
    from src.infra.monitoring import memory as memory_module

    monkeypatch.setattr(memory_module.settings, "MEMORY_MONITOR_REACTIVE_DIAGNOSTICS", True)
    # The real one walks the whole pytest heap; it is not what these tests are about.
    monkeypatch.setattr(memory_module.MemoryMonitor, "_build_object_type_stats", lambda self: [])
    calls = SimpleNamespace(started=0, stopped=0, tracing=False)

    def start(_limit: int) -> None:
        calls.started += 1
        calls.tracing = True

    def stop() -> None:
        calls.stopped += 1
        calls.tracing = False

    def take_snapshot() -> SimpleNamespace:
        stats = [
            SimpleNamespace(
                size_diff=40 * 1024 * 1024,
                count_diff=3,
                traceback=[SimpleNamespace(filename="src/grow.py", lineno=9)],
            )
        ]
        snapshot = SimpleNamespace(
            compare_to=lambda *_args, **_kwargs: stats if growth else [],
            statistics=lambda *_args, **_kwargs: [],
        )
        return snapshot

    monkeypatch.setattr(
        memory_module,
        "tracemalloc",
        SimpleNamespace(
            start=start, stop=stop, is_tracing=lambda: calls.tracing, take_snapshot=take_snapshot
        ),
    )
    return calls


@pytest.mark.asyncio
async def test_plateau_after_an_alert_does_not_re_alert_until_rss_rises_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src.infra.monitoring import memory as memory_module

    monitor = _sample_series(memory_module, [100, 150, 230, 230, 230, 280])

    with caplog.at_level("WARNING", logger="src.infra.monitoring.memory"):
        await monitor._sample_once()
        await monitor._sample_once()
        await monitor._sample_once()
        await monitor._sample_once()
        await monitor._sample_once()
        assert _growth_log_count(caplog) == 1
        await monitor._sample_once()

    assert _growth_log_count(caplog) == 2
    assert (await monitor.get_summary())["alerts_24h"] == 2


@pytest.mark.asyncio
async def test_memory_pressure_keeps_reminding_on_a_plateau(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src.infra.monitoring import memory as memory_module

    monitor = _sample_series(
        memory_module,
        [100, 150, 230, 230, 230],
        memory_current_bytes=900 * 1024 * 1024,
        memory_limit_bytes=1000 * 1024 * 1024,
    )

    with caplog.at_level("WARNING", logger="src.infra.monitoring.memory"):
        for _ in range(5):
            await monitor._sample_once()

    assert _growth_log_count(caplog) == 5


@pytest.mark.asyncio
async def test_growth_alert_opens_a_bounded_tracemalloc_window_when_heavy_diagnostics_are_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from src.infra.monitoring import memory as memory_module

    tracemalloc_calls = _fake_tracemalloc(monkeypatch, growth=True)
    monitor = _sample_series(memory_module, [100, 150, 230, 260])

    with caplog.at_level("WARNING", logger="src.infra.monitoring.memory"):
        await monitor._sample_once()
        await monitor._sample_once()
        assert tracemalloc_calls.started == 0
        await monitor._sample_once()  # first alert: tracing starts for a bounded window
        assert tracemalloc_calls.started == 1
        assert (await monitor.get_summary())["reactive_tracing"] is True
        await monitor._sample_once()  # the next alert is what the window was opened for

    assert tracemalloc_calls.stopped == 1
    assert "reactive trace window closed" in caplog.text
    assert "top_growth=src/grow.py:9 (+40.0MB)" in caplog.text
    assert (await monitor.get_diagnostics())["last_alert"]["reason"] == "reactive_trace"


@pytest.mark.asyncio
async def test_reactive_window_closes_at_its_deadline_and_waits_before_reopening(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from src.infra.monitoring import memory as memory_module

    tracemalloc_calls = _fake_tracemalloc(monkeypatch)
    # Alert at :20 opens the window; it reaches its 15-minute deadline on the
    # flat :40 sample. Alerts every 10 minutes after that stay inside the
    # one-hour reopen cooldown; the alert at :100 may open the next window.
    monitor = _sample_series(memory_module, [100, 150, 230, 230, 230, 280, 330, 380, 430, 480, 530])

    with caplog.at_level("WARNING", logger="src.infra.monitoring.memory"):
        for _ in range(5):
            await monitor._sample_once()
        assert tracemalloc_calls.started == 1
        assert tracemalloc_calls.stopped == 1
        for _ in range(5):
            await monitor._sample_once()
        assert tracemalloc_calls.started == 1
        await monitor._sample_once()

    assert tracemalloc_calls.started == 2
    closed = [
        record.getMessage() for record in caplog.records if "window closed" in record.getMessage()
    ]
    assert len(closed) == 1
    assert "no further growth" in closed[0]


@pytest.mark.asyncio
async def test_reactive_window_never_opens_under_memory_pressure_or_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.infra.monitoring import memory as memory_module

    tracemalloc_calls = _fake_tracemalloc(monkeypatch)
    pressured = _sample_series(
        memory_module,
        [100, 150, 230],
        memory_current_bytes=900 * 1024 * 1024,
        memory_limit_bytes=1000 * 1024 * 1024,
    )
    for _ in range(3):
        await pressured._sample_once()
    assert tracemalloc_calls.started == 0

    monkeypatch.setattr(memory_module.settings, "MEMORY_MONITOR_REACTIVE_DIAGNOSTICS", False)
    monitor = _sample_series(memory_module, [100, 150, 230])
    for _ in range(3):
        await monitor._sample_once()

    assert tracemalloc_calls.started == 0


@pytest.mark.asyncio
async def test_stop_ends_a_reactive_trace_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.infra.monitoring import memory as memory_module

    tracemalloc_calls = _fake_tracemalloc(monkeypatch)
    monitor = _sample_series(memory_module, [100, 150, 230])
    for _ in range(3):
        await monitor._sample_once()
    assert tracemalloc_calls.started == 1

    await monitor.stop()

    assert tracemalloc_calls.stopped == 1


# ── Idle heap trim (#1187: RSS never falls back after a peak) ───────────────────


class _FakeLibc:
    def __init__(self, available: bool = True) -> None:
        self.available = available
        self.calls = 0

    def malloc_trim(self, _pad: int) -> int:
        self.calls += 1
        return 1


def _idle_series(memory_module, monkeypatch, rss_values, *, counts, libc=None, enabled=True):
    monkeypatch.setattr(memory_module.settings, "MEMORY_MONITOR_IDLE_TRIM", enabled, raising=False)
    monitor = _sample_series(memory_module, rss_values, **counts)
    fake_libc = libc if libc is not None else _FakeLibc()
    monkeypatch.setattr(
        memory_module,
        "_load_malloc_trim",
        lambda: fake_libc.malloc_trim if fake_libc.available else None,
    )
    return monitor, fake_libc


@pytest.mark.asyncio
async def test_idle_process_above_its_window_start_gets_its_heap_trimmed(monkeypatch, caplog):
    from src.infra.monitoring import memory as memory_module

    monitor, libc = _idle_series(
        memory_module,
        monkeypatch,
        [100, 150, 230, 230],
        counts={"active_runs": 0, "queued_runs": 0},
    )

    with caplog.at_level("INFO", logger="src.infra.monitoring.memory"):
        await monitor._sample_once()
        await monitor._sample_once()
        assert libc.calls == 0  # below min_samples_for_alert: not enough evidence yet
        await monitor._sample_once()
        assert libc.calls == 1
        await monitor._sample_once()  # ten minutes later: inside the trim cooldown

    assert libc.calls == 1
    assert "idle heap trim" in caplog.text


@pytest.mark.asyncio
async def test_busy_process_is_never_trimmed(monkeypatch):
    from src.infra.monitoring import memory as memory_module

    monitor, libc = _idle_series(
        memory_module,
        monkeypatch,
        [100, 150, 230, 260, 290],
        counts={"active_runs": 1, "queued_runs": 0},
    )
    for _ in range(5):
        await monitor._sample_once()

    assert libc.calls == 0


@pytest.mark.asyncio
async def test_idle_trim_waits_for_the_cooldown_and_backs_off_when_useless(monkeypatch):
    from src.infra.monitoring import memory as memory_module

    monitor, libc = _idle_series(
        memory_module,
        monkeypatch,
        [100, 150, 230, 230, 230, 230, 230, 230, 230, 230],
        counts={"active_runs": 0, "queued_runs": 0},
    )
    # RSS as sampled never changes, so every trim looks useless and the wait doubles:
    # trims at :20, :40 and :80 instead of one every ten minutes.
    for _ in range(10):
        await monitor._sample_once()

    assert libc.calls == 3
    assert monitor._idle_trim_cooldown == 3600


@pytest.mark.asyncio
async def test_idle_trim_is_skipped_without_glibc_or_when_disabled(monkeypatch):
    from src.infra.monitoring import memory as memory_module

    monitor, libc = _idle_series(
        memory_module,
        monkeypatch,
        [100, 150, 230, 230],
        counts={"active_runs": 0, "queued_runs": 0},
        libc=_FakeLibc(available=False),
    )
    for _ in range(4):
        await monitor._sample_once()
    assert libc.calls == 0

    monitor, libc = _idle_series(
        memory_module,
        monkeypatch,
        [100, 150, 230, 230],
        counts={"active_runs": 0, "queued_runs": 0},
        enabled=False,
    )
    for _ in range(4):
        await monitor._sample_once()
    assert libc.calls == 0


# ── Reactive tracing is opt-in; a stuck snapshot must not stall every sample ──────


def test_reactive_tracing_is_opt_in() -> None:
    # Measured in production (2026-12-02): while a window was open on an API pod an
    # 8 MiB proxied download took 71s instead of 5s, and the closing snapshot held
    # the loop for more than the 10s blocking timeout.
    from src.kernel.config.base import Settings

    assert Settings().MEMORY_MONITOR_REACTIVE_DIAGNOSTICS is False


@pytest.mark.asyncio
async def test_snapshot_timeout_closes_the_window_instead_of_stalling_every_sample(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from src.infra.monitoring import memory as memory_module

    tracemalloc_calls = _fake_tracemalloc(monkeypatch, growth=True)
    monitor = _sample_series(memory_module, [100, 150, 230, 260, 290, 320])
    run_blocking = monitor._run_monitor_blocking
    snapshots = {"count": 0}

    async def snapshot_hangs_on_capture(
        func, *, timeout=memory_module._BLOCKING_SAMPLE_TIMEOUT_SECONDS
    ):
        if func is memory_module.tracemalloc.take_snapshot:
            snapshots["count"] += 1
            if snapshots["count"] > 1:  # the baseline succeeds, the capture never returns
                raise asyncio.TimeoutError
        return await run_blocking(func, timeout=timeout)

    monkeypatch.setattr(monitor, "_run_monitor_blocking", snapshot_hangs_on_capture)

    with caplog.at_level("WARNING", logger="src.infra.monitoring.memory"):
        for _ in range(6):  # :20 opens the window, :30 times out, :40 and :50 alert again
            await monitor._sample_once()

    assert snapshots["count"] == 2  # one capture attempt, no retry on later samples
    assert monitor._reactive is None
    assert tracemalloc_calls.stopped == 1
    assert any("snapshot timed out" in message for message in caplog.messages)


def test_linux_rss_breakdown_reports_only_kernel_memory_counters(tmp_path):
    from src.infra.monitoring.memory import _linux_rss_breakdown

    status = tmp_path / "status"
    assert _linux_rss_breakdown(status) == {}
    status.write_text(
        "Name:\tworker\nRssAnon:\t100 kB\nRssFile:\t20 kB\n"
        "RssShmem:\t3 kB\nVmSwap:\t9 kB\nVmRSS:\t123 kB\n"
    )
    assert _linux_rss_breakdown(status) == {
        "rss_anon_bytes": 102400,
        "rss_file_bytes": 20480,
        "rss_shmem_bytes": 3072,
        "swap_bytes": 9216,
    }


async def test_idle_process_at_cgroup_pressure_trims_even_with_a_flat_window(monkeypatch):
    from src.infra.monitoring import memory as memory_module

    monitor, libc = _idle_series(
        memory_module, monkeypatch, [220, 220, 220], counts={"active_runs": 0, "queued_runs": 0}
    )
    collect = monitor._collect_process_sample
    monitor._collect_process_sample = lambda: {
        **collect(),
        "memory_current_bytes": 900,
        "memory_limit_bytes": 1000,
    }
    for _ in range(3):
        await monitor._sample_once()
    assert libc.calls == 1


async def test_finished_worker_run_collects_cycles_before_trim_only_when_idle_and_large(
    monkeypatch,
):
    from src.infra.monitoring import memory as memory

    monitor = memory.MemoryMonitor()
    calls = []
    counts = {"active_runs": 0, "queued_runs": 0}
    rss = [1400]
    monkeypatch.setattr(monitor, "_current_rss", lambda: rss[0])
    monkeypatch.setattr(memory, "_cgroup_memory", lambda: {"memory_limit_bytes": 2000})
    monkeypatch.setattr("src.infra.task.manager.get_local_task_counts", lambda: counts)
    monkeypatch.setattr(memory.gc, "collect", lambda: calls.append("collect") or 12)
    monkeypatch.setattr(memory, "_load_malloc_trim", lambda: lambda pad: calls.append("trim"))
    await monitor.reclaim_finished_run()
    monitor.standalone_worker = True
    rss[0] = 700
    monitor.idle_trim_enabled = True
    await monitor.reclaim_finished_run()
    rss[0] = 1400
    counts["active_runs"] = 1
    await monitor.reclaim_finished_run()
    assert calls == []
    counts["active_runs"] = 0
    await monitor.reclaim_finished_run()
    await monitor.reclaim_finished_run()
    assert calls == ["collect", "trim"]
