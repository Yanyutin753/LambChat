"""独立 arq worker 进程入口：启动面 / 信号退出 / embedded 开关绕过。

拆分动机（2026-09-09 生产断联复盘）：ARQ_EMBEDDED_WORKER=true 时 agent 任务
与 API 共享事件循环——重任务饿死 API（SSE/沙箱通道心跳停发），API 滚动发布
杀运行中任务。worker_main 是分进程部署的进程入口，本文件锁定它的启动面契约：
必须带上任务执行依赖的进程内服务（分布式取消监听、缓存一致性 pubsub），
且不带上 API 职责的服务（周期任务双跑会重复执行）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.infra.task import worker_main


class _FakePubSub:
    def __init__(self) -> None:
        self.started = 0
        self.stopped = 0

    async def start_listener(self) -> None:
        self.started += 1

    async def stop_listener(self) -> None:
        self.stopped += 1


class _FakeTaskManager:
    def __init__(self) -> None:
        self.pubsub = _FakePubSub()

    async def start_pubsub_listener(self) -> None:
        self.pubsub.started += 1

    async def stop_pubsub_listener(self) -> None:
        self.pubsub.stopped += 1


class _FakeArqRuntime:
    def __init__(self) -> None:
        self.started_with: dict | None = None
        self.stopped = 0
        self.is_ready = False

    def set_release_drain(self, enabled):
        return False

    async def start(self, **kwargs) -> None:
        self.started_with = kwargs

    async def stop(self) -> None:
        self.stopped += 1


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """worker_main 全部协作者替换为可观测 fake；返回各 fake 供断言。"""
    import threading

    from src.infra.task import lifecycle

    monkeypatch.setattr(lifecycle, "_shutting_down", threading.Event())
    monkeypatch.setattr(worker_main, "_READINESS_PATH", tmp_path / "worker.ready", raising=False)
    task_manager = _FakeTaskManager()
    runtime = _FakeArqRuntime()
    pubsubs = {
        "settings": _FakePubSub(),
        "model_config": _FakePubSub(),
        "tool_cache": _FakePubSub(),
        "mcp_cache": _FakePubSub(),
        "pricing": _FakePubSub(),
        "memory": _FakePubSub(),
    }
    lag_monitor = SimpleNamespace(calls=0)
    memory_monitor = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
    monkeypatch.setattr(worker_main, "get_memory_monitor", lambda: memory_monitor)
    monkeypatch.setattr(worker_main, "close_memory_monitor", memory_monitor.stop)

    async def fake_lag_monitor() -> None:
        lag_monitor.calls += 1

    monkeypatch.setattr(worker_main, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(worker_main, "get_arq_runtime", lambda: runtime)
    monkeypatch.setattr(worker_main, "start_event_loop_lag_monitor", fake_lag_monitor)
    monkeypatch.setattr(worker_main, "get_settings_pubsub", lambda: pubsubs["settings"])
    monkeypatch.setattr(worker_main, "get_model_config_pubsub", lambda: pubsubs["model_config"])
    monkeypatch.setattr(worker_main, "get_tool_cache_pubsub", lambda: pubsubs["tool_cache"])
    monkeypatch.setattr(worker_main, "get_mcp_cache_pubsub", lambda: pubsubs["mcp_cache"])
    monkeypatch.setattr(worker_main, "get_pricing_pubsub", lambda: pubsubs["pricing"])
    monkeypatch.setattr(worker_main, "get_memory_pubsub", lambda: pubsubs["memory"])

    startup_calls: list[str] = []
    shutdown_calls: list[str] = []

    async def fake_worker_startup(ctx: dict) -> None:
        startup_calls.append("worker_startup")

    async def fake_worker_shutdown(ctx: dict) -> None:
        shutdown_calls.append("worker_shutdown")

    async def fake_initialize_settings() -> None:
        return None

    def fake_validate(s) -> None:
        return None

    monkeypatch.setattr(worker_main, "initialize_settings", fake_initialize_settings)
    monkeypatch.setattr(worker_main, "validate_distributed_runtime_settings", fake_validate)
    monkeypatch.setattr(worker_main, "worker_startup", fake_worker_startup)
    monkeypatch.setattr(worker_main, "worker_shutdown", fake_worker_shutdown)

    return SimpleNamespace(
        task_manager=task_manager,
        runtime=runtime,
        pubsubs=pubsubs,
        lag_monitor=lag_monitor,
        memory_monitor=memory_monitor,
        startup_calls=startup_calls,
        shutdown_calls=shutdown_calls,
    )


async def test_amain_starts_required_services_with_forced_arq_runtime(wired, monkeypatch):
    """启动面契约：循环监控、取消监听、缓存一致性 pubsub、force 启动的 arq。"""
    monkeypatch.setattr(worker_main.settings, "ENABLE_MEMORY", True)

    async def release_stop(stop: asyncio.Event) -> None:
        await asyncio.sleep(0.01)
        stop.set()

    stop = asyncio.Event()
    done = asyncio.create_task(release_stop(stop))
    await worker_main._amain(stop)
    await done

    assert wired.lag_monitor.calls == 1
    assert wired.task_manager.pubsub.started == 1  # 分布式取消信号必须到达执行方
    for name in ("settings", "model_config", "tool_cache", "mcp_cache", "pricing", "memory"):
        assert wired.pubsubs[name].started == 1, name
    # force=True：绕过 ARQ_EMBEDDED_WORKER（该开关只约束 API 进程）
    assert wired.runtime.started_with == {"force": True}
    assert wired.startup_calls == ["worker_startup"]  # 分布式校验 + loop_bridge 登记


@pytest.mark.parametrize("startup_fails", [False, True])
async def test_worker_memory_monitor_spans_runtime_and_closes_on_failure(
    wired, monkeypatch, startup_fails
):
    monkeypatch.setattr(worker_main.settings, "ENABLE_MEMORY", False)

    async def start_runtime(**kwargs):
        wired.memory_monitor.start.assert_awaited_once_with(standalone_worker=True)
        if startup_fails:
            raise RuntimeError("runtime startup failed")

    async def stop_runtime():
        wired.memory_monitor.stop.assert_not_awaited()

    wired.runtime.start = start_runtime
    wired.runtime.stop = stop_runtime
    stop = asyncio.Event()
    stop.set()
    if startup_fails:
        with pytest.raises(RuntimeError, match="runtime startup failed"):
            await worker_main._amain(stop)
    else:
        await worker_main._amain(stop)
    wired.memory_monitor.stop.assert_awaited_once()


async def test_amain_loads_db_settings_before_any_service(wired, monkeypatch):
    """设置契约（2026-09-09 生产 P0）：worker 必须先 initialize_settings 再起服务。

    worker 只跑 pydantic 默认值时与 API 的 DB 生效值分叉：生产开了
    SESSION_EVENT_CHUNK_STORAGE_ENABLED，API 写 chunk、worker 走 legacy 内联，
    事件被 chunk 视图的 merge 覆写蒸发（刷新即丢历史）；SANDBOX_PLATFORM
    同理回落默认，本地 daemon 身份段（#499）不再注入。分布式校验随设置
    加载之后执行，对齐 API lifespan（main.py initialize_settings →
    validate_distributed_runtime_settings）。
    """
    order: list[str] = []

    async def fake_initialize_settings() -> None:
        order.append("initialize_settings")

    def fake_validate(s) -> None:
        order.append("validate")

    async def fake_lag_monitor() -> None:
        order.append("lag_monitor")

    monkeypatch.setattr(worker_main, "initialize_settings", fake_initialize_settings)
    monkeypatch.setattr(worker_main, "validate_distributed_runtime_settings", fake_validate)
    monkeypatch.setattr(worker_main, "start_event_loop_lag_monitor", fake_lag_monitor)

    async def release_stop(stop: asyncio.Event) -> None:
        await asyncio.sleep(0.01)
        stop.set()

    stop = asyncio.Event()
    done = asyncio.create_task(release_stop(stop))
    await worker_main._amain(stop)
    await done

    assert order[:2] == ["initialize_settings", "validate"]
    assert order.index("initialize_settings") < order.index("lag_monitor")
    assert wired.runtime.started_with == {"force": True}


async def test_amain_settings_init_failure_stops_startup(wired, monkeypatch):
    """设置加载失败必须快速失败（k8s CrashLoopBackOff 显性暴露），绝不带
    默认值继续起 worker 吞事件。"""

    async def failing_initialize() -> None:
        raise RuntimeError("db unreachable")

    monkeypatch.setattr(worker_main, "initialize_settings", failing_initialize)

    stop = asyncio.Event()
    with pytest.raises(RuntimeError):
        await worker_main._amain(stop)

    assert wired.runtime.started_with is None  # 未起 worker
    assert wired.startup_calls == []


async def test_amain_shutdown_stops_listeners_and_runtime_in_order(wired, monkeypatch):
    """退出面契约：先停 worker（等任务收尾），再停监听，最后 worker_shutdown。"""
    monkeypatch.setattr(worker_main.settings, "ENABLE_MEMORY", False)
    order: list[str] = []

    real_stop = wired.runtime.stop

    async def recording_runtime_stop() -> None:
        from src.infra.task.lifecycle import is_shutting_down

        assert is_shutting_down(), "planned shutdown must be marked before cancelling jobs"
        order.append("runtime_stop")
        await real_stop()

    wired.runtime.stop = recording_runtime_stop

    async def release_stop(stop: asyncio.Event) -> None:
        await asyncio.sleep(0.01)
        stop.set()

    stop = asyncio.Event()
    done = asyncio.create_task(release_stop(stop))
    await worker_main._amain(stop)
    await done

    assert order == ["runtime_stop"]
    assert wired.runtime.stopped == 1
    assert wired.task_manager.pubsub.stopped == 1
    assert wired.shutdown_calls == ["worker_shutdown"]  # 生命周期收尾（loop/恢复静默）


async def test_amain_skips_memory_pubsub_when_disabled(wired, monkeypatch):
    monkeypatch.setattr(worker_main.settings, "ENABLE_MEMORY", False)

    async def release_stop(stop: asyncio.Event) -> None:
        await asyncio.sleep(0.01)
        stop.set()

    stop = asyncio.Event()
    done = asyncio.create_task(release_stop(stop))
    await worker_main._amain(stop)
    await done

    assert wired.pubsubs["memory"].started == 0
    for name in ("settings", "model_config", "tool_cache", "mcp_cache", "pricing"):
        assert wired.pubsubs[name].started == 1, name


async def test_amain_stops_even_when_services_fail_to_start(wired, monkeypatch):
    """某个监听器启动失败也要走完退出面（不留半启动进程），异常原样上抛。"""
    monkeypatch.setattr(worker_main.settings, "ENABLE_MEMORY", False)

    async def broken_start() -> None:
        raise RuntimeError("redis down")

    wired.pubsubs["pricing"].start_listener = broken_start  # type: ignore[method-assign]

    stop = asyncio.Event()
    with pytest.raises(RuntimeError, match="redis down"):
        await worker_main._amain(stop)

    assert wired.runtime.stopped == 1  # 未启动过也要安全调用停止
    assert wired.task_manager.pubsub.stopped == 1


def test_signal_handler_sets_stop_event(monkeypatch, tmp_path):
    """SIGTERM/SIGINT 置停止事件并立即撤下 readiness。"""
    monkeypatch.setattr(worker_main, "_READINESS_PATH", tmp_path / "worker.ready")
    stop = asyncio.Event()
    handler = worker_main._make_signal_handler(stop)
    assert not stop.is_set()
    handler()
    assert stop.is_set()


async def test_readiness_file_only_tracks_live_consumer_and_disappears_before_drain(
    wired, monkeypatch
):
    import os

    monkeypatch.setattr(worker_main, "_READINESS_POLL_SECONDS", 0.005, raising=False)
    wired.runtime.is_ready = False
    marker = worker_main._READINESS_PATH
    marker.write_text("stale worker")
    stop = asyncio.Event()
    draining = asyncio.Event()
    finish_drain = asyncio.Event()

    async def wait_for_marker(exists):
        async with asyncio.timeout(1):
            while marker.exists() != exists:
                await asyncio.sleep(0.005)

    async def drain():
        assert not marker.exists()
        assert wired.task_manager.pubsub.stopped == 0
        assert all(pubsub.stopped == 0 for pubsub in wired.pubsubs.values())
        draining.set()
        await finish_drain.wait()

    wired.runtime.stop = drain
    main = asyncio.create_task(worker_main._amain(stop))
    try:
        await asyncio.sleep(0.01)
        assert not marker.exists()
        wired.runtime.is_ready = True
        await wait_for_marker(True)
        assert marker.read_text().strip() == str(os.getpid())
        wired.runtime.is_ready = False
        await wait_for_marker(False)
        wired.runtime.is_ready = True
        await wait_for_marker(True)
        worker_main._make_signal_handler(stop)()
        assert not marker.exists()
        await asyncio.wait_for(draining.wait(), 1)
        assert not main.done()
    finally:
        stop.set()
        finish_drain.set()
        await main


async def test_readiness_file_is_removed_on_startup_failure(wired, monkeypatch):
    marker = worker_main._READINESS_PATH
    marker.write_text("stale worker")

    async def fail_settings():
        raise RuntimeError("settings unavailable")

    monkeypatch.setattr(worker_main, "initialize_settings", fail_settings)
    with pytest.raises(RuntimeError, match="settings unavailable"):
        await worker_main._amain(asyncio.Event())

    assert not marker.exists()


async def test_worker_closes_process_storage_after_jobs_stop(wired, monkeypatch):
    from src.infra.storage import checkpoint, mongodb, postgres

    calls = []

    async def reset():
        assert wired.runtime.stopped == 1
        calls.append("checkpoint")

    async def close_mongo():
        calls.append("mongo")

    monkeypatch.setattr(checkpoint, "reset_checkpointer_runtime_state", reset)
    monkeypatch.setattr(mongodb, "close_mongo_client", close_mongo)
    monkeypatch.setattr(postgres, "close_connection_pool", lambda: calls.append("postgres"))
    stop = asyncio.Event()
    stop.set()
    await worker_main._amain(stop)
    assert calls == ["checkpoint", "postgres", "mongo"]


async def test_closing_mongo_also_closes_only_initialized_sync_client(monkeypatch):
    from unittest.mock import Mock

    from src.infra.storage import mongodb

    sync = Mock()
    monkeypatch.setattr(mongodb, "_sync_client", sync)
    await mongodb.close_mongo_client()
    await mongodb.close_mongo_client()
    sync.close.assert_called_once_with()
    assert mongodb._sync_client is None
