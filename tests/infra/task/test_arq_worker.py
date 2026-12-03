from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arq import Retry

from src.infra.task import arq_worker
from src.infra.task.exceptions import TaskInterruptedError
from src.infra.task.status import TaskStatus


class _FakePayloadStore:
    def __init__(self, payload: dict, key: str | None = None) -> None:
        self.payload = payload
        self.key = key or payload["run_id"]
        self.deleted: list[str] = []

    async def load(self, run_id: str):
        return self.payload if run_id == self.key else None

    async def delete(self, run_id: str) -> bool:
        self.deleted.append(run_id)
        return True


class _SearchIndexPayloadStore:
    def __init__(self, payload: dict | None) -> None:
        self.payload = payload
        self.deleted: list[str] = []

    async def load(self, run_id: str):
        return self.payload

    async def delete(self, run_id: str) -> bool:
        self.deleted.append(run_id)
        return True


class _FakeTaskExecutor:
    def __init__(self) -> None:
        self.run_calls: list[dict] = []
        self.status_calls: list[tuple] = []

    async def run_task(self, **kwargs) -> None:
        self.run_calls.append(kwargs)

    async def _update_session_status(self, *args, **kwargs) -> None:
        self.status_calls.append((args, kwargs))


class _StatusFailingTaskExecutor(_FakeTaskExecutor):
    async def _update_session_status(self, *args, **kwargs) -> None:
        self.status_calls.append((args, kwargs))
        raise RuntimeError("mongo unavailable")


class _SuspendedTaskExecutor(_FakeTaskExecutor):
    async def run_task(self, **kwargs) -> bool:
        self.run_calls.append(kwargs)
        return True


class _CancelledTaskExecutor:
    def __init__(self) -> None:
        self.run_calls: list[dict] = []

    async def run_task(self, **kwargs) -> None:
        self.run_calls.append(kwargs)
        raise asyncio.CancelledError()


class _InterruptedTaskExecutor:
    def __init__(self) -> None:
        self.run_calls: list[dict] = []

    async def run_task(self, **kwargs) -> None:
        self.run_calls.append(kwargs)
        raise TaskInterruptedError("Task interrupted: run_id=run-1")


class _HangingTaskExecutor:
    """run_task that never finishes until cancelled (simulates an LLM hang)."""

    def __init__(self) -> None:
        self.run_calls: list[dict] = []
        self.status_calls: list[tuple] = []

    async def run_task(self, **kwargs):
        self.run_calls.append(kwargs)
        await asyncio.Event().wait()
        return False

    async def _update_session_status(self, *args, **kwargs) -> None:
        self.status_calls.append((args, kwargs))


class _GenericFailingTaskExecutor:
    def __init__(self) -> None:
        self.run_calls: list[dict] = []

    async def run_task(self, **kwargs) -> None:
        self.run_calls.append(kwargs)
        raise RuntimeError("boom")


class _ResumeStartupRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(self, key: str, value: str, *, ex: int, nx: bool = False):
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    async def eval(self, _script: str, _numkeys: int, key: str, token: str) -> int:
        if self.values.get(key) != token:
            return 0
        del self.values[key]
        return 1


@pytest.fixture(autouse=True)
def fake_resume_startup_redis(monkeypatch: pytest.MonkeyPatch) -> _ResumeStartupRedis:
    redis = _ResumeStartupRedis()
    monkeypatch.setattr(arq_worker, "get_redis_client", lambda: redis)
    return redis


class _FakeStorage:
    def __init__(self, metadata: dict | None = None) -> None:
        self.metadata = metadata or {}

    async def get_by_session_id(self, session_id: str):
        return SimpleNamespace(metadata=self.metadata)


class _RecoveryStorage(_FakeStorage):
    async def claim_run_recovery(self, session_id, run_id, metadata):
        # Match the shared storage admission contract against current state,
        # including state changed while the worker awaited heartbeat I/O.
        current = self.metadata
        allowed = current.get("task_status") in {
            "running",
            "starting",
            "recovering",
            "pending",
            "queued",
        } or (current.get("task_status") == "failed" and current.get("task_recoverable") is True)
        if current.get("current_run_id") != run_id or not allowed:
            return False
        if current.get("verification_required") or current.get("task_error_code") in {
            "cancelled",
            "task_recovery_uncertain_effect",
        }:
            return False
        self.metadata.update(metadata)
        return True


class _FakeLimiter:
    def __init__(self, *, can_acquire: bool = True) -> None:
        self.release_calls: list[tuple[str, str, bool]] = []
        self.acquire_calls: list[tuple[str, str]] = []
        self.can_acquire = can_acquire

    async def try_acquire_run_slot(self, user_id: str, run_id: str) -> bool:
        self.acquire_calls.append((user_id, run_id))
        return self.can_acquire

    async def release(self, user_id: str, run_id: str, dequeue: bool = True) -> None:
        self.release_calls.append((user_id, run_id, dequeue))


@pytest.mark.parametrize(
    "current_run, status, finish_during_heartbeat",
    [
        ("run-1", TaskStatus.COMPLETED.value, False),
        ("new-human-run", TaskStatus.QUEUED.value, False),
        ("run-1", TaskStatus.COMPLETED.value, True),
    ],
)
async def test_late_interrupted_resume_cannot_readmit_finished_or_replaced_run(
    monkeypatch: pytest.MonkeyPatch, current_run, status, finish_during_heartbeat
) -> None:
    from src.infra.task.heartbeat import TaskHeartbeat

    dispatch_id = "recovery-dispatch-old"
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-old",
        "agent_id": "fast",
        "message": "",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "interrupted_resume": True,
        "user_message_written": True,
    }
    payload_store = _FakePayloadStore(payload, key=dispatch_id)
    final_metadata = {
        "current_run_id": current_run,
        "task_status": status,
        "task_recoverable": False,
        "task_error_code": None,
        "last_completed_run_id": "run-1",
    }

    storage = _RecoveryStorage(dict(final_metadata))
    if finish_during_heartbeat:
        storage.metadata.update(task_status=TaskStatus.RUNNING.value)

    async def stale(_self, _run_id):
        storage.metadata.update(final_metadata)
        return True

    task_executor = _FakeTaskExecutor()
    live_run_info = {current_run: {"session_id": "session-1", "owner": "current-worker"}}
    task_manager = SimpleNamespace(
        storage=storage,
        _tasks={},
        _run_info=dict(live_run_info),
        _ensure_executor=lambda: task_executor,
    )
    limiter = _FakeLimiter()

    async def execute(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(TaskHeartbeat, "is_stale", stale)
    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda _key: execute)

    await arq_worker.run_agent_task({"payload_store": payload_store}, dispatch_id)

    assert limiter.acquire_calls == []
    assert limiter.release_calls == []
    assert task_executor.status_calls == []
    assert task_executor.run_calls == []
    assert storage.metadata == final_metadata
    assert task_manager._run_info == live_run_info
    assert payload_store.deleted == [dispatch_id]


@pytest.mark.parametrize(
    "status, recoverable",
    [
        (TaskStatus.RUNNING.value, False),
        (TaskStatus.FAILED.value, True),
    ],
)
async def test_interrupted_resume_admits_current_active_or_recoverable_failed_run(
    monkeypatch: pytest.MonkeyPatch, status, recoverable
) -> None:
    from src.infra.task.heartbeat import TaskHeartbeat

    dispatch_id = "recovery-dispatch-current"
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "fast",
        "message": "",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "interrupted_resume": True,
    }
    storage = _RecoveryStorage(
        {
            "current_run_id": "run-1",
            "task_status": status,
            "task_recoverable": recoverable,
            "task_error": "Worker stopped",
        }
    )
    payload_store = _FakePayloadStore(payload, key=dispatch_id)
    task_executor = _FakeTaskExecutor()
    task_manager = SimpleNamespace(
        storage=storage,
        _tasks={},
        _run_info={},
        _ensure_executor=lambda: task_executor,
    )
    limiter = _FakeLimiter()
    monkeypatch.setattr(TaskHeartbeat, "is_stale", AsyncMock(return_value=True))
    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda _key: object())

    await arq_worker.run_agent_task({"payload_store": payload_store}, dispatch_id)

    assert limiter.acquire_calls == [("user-1", "run-1")]
    assert len(task_executor.run_calls) == 1
    assert task_executor.run_calls[0]["interrupted_resume"] is True
    assert task_executor.status_calls == []  # Admission writes through storage CAS.
    assert storage.metadata["task_status"] == TaskStatus.PENDING.value
    assert storage.metadata["task_recoverable"] is False
    assert storage.metadata["task_error"] is None
    assert storage.metadata["verification_required"] is False
    assert payload_store.deleted == [dispatch_id]


@pytest.mark.asyncio
async def test_worker_settings_validate_distributed_runtime_on_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    def _fake_validate(settings):
        calls.append(settings)

    monkeypatch.setattr(arq_worker, "validate_distributed_runtime_settings", _fake_validate)

    await arq_worker.WorkerSettings.on_startup({})

    assert calls == [arq_worker.settings]


@pytest.mark.asyncio
async def test_update_user_message_search_index_runs_on_any_worker_and_deletes_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload_store = _SearchIndexPayloadStore({"session_id": "session-1", "content": "hello"})
    updates: list[tuple[str, str]] = []

    class _SessionStorage:
        async def append_user_message_search_content(
            self,
            session_id: str,
            content: str,
        ) -> bool:
            updates.append((session_id, content))
            return True

    monkeypatch.setattr("src.infra.session.storage.SessionStorage", _SessionStorage)

    await arq_worker.update_user_message_search_index(
        {"search_index_payload_store": payload_store},
        "run-1",
    )

    assert updates == [("session-1", "hello")]
    assert payload_store.deleted == ["run-1"]


@pytest.mark.asyncio
async def test_update_user_message_search_index_retains_payload_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload_store = _SearchIndexPayloadStore({"session_id": "session-1", "content": "hello"})

    class _FailingSessionStorage:
        async def append_user_message_search_content(
            self,
            session_id: str,
            content: str,
        ) -> bool:
            raise RuntimeError("mongo unavailable")

    monkeypatch.setattr("src.infra.session.storage.SessionStorage", _FailingSessionStorage)

    with pytest.raises(Retry):
        await arq_worker.update_user_message_search_index(
            {"search_index_payload_store": payload_store},
            "run-1",
        )

    assert payload_store.deleted == []


def test_worker_settings_registers_distributed_search_index_job() -> None:
    assert arq_worker.update_user_message_search_index in arq_worker.WorkerSettings.functions


@pytest.mark.asyncio
async def test_run_agent_task_loads_payload_and_invokes_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "hello",
        "display_message": "hello display",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "user_message_written": True,
        "attachment_references_claimed": True,
        "agent_options": {"model": "test"},
        "team_id": "team-1",
        "active_goal": {"objective": "finish docs", "rubric": "- docs updated"},
        "auto_mode": True,
    }
    payload_store = _FakePayloadStore(payload)
    task_executor = _FakeTaskExecutor()
    task_manager = SimpleNamespace(
        _tasks={},
        _run_info={},
        _ensure_executor=lambda: task_executor,
    )

    async def _executor_fn(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda key: _executor_fn)

    await arq_worker.run_agent_task({"payload_store": payload_store}, "run-1")

    assert task_executor.run_calls
    assert task_executor.run_calls[0]["session_id"] == "session-1"
    assert task_executor.run_calls[0]["existing_trace_id"] == "trace-1"
    assert task_executor.run_calls[0]["executor"] is _executor_fn
    assert task_executor.run_calls[0]["team_id"] == "team-1"
    assert task_executor.run_calls[0]["auto_mode"] is True
    assert task_executor.run_calls[0]["attachment_references_claimed"] is True
    assert task_executor.run_calls[0]["active_goal"] == {
        "objective": "finish docs",
        "rubric": "- docs updated",
    }
    assert task_manager._run_info == {}
    assert payload_store.deleted == ["run-1"]


@pytest.mark.asyncio
async def test_run_agent_task_uses_dispatch_key_but_executes_logical_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_id = "hitl-resume:approval-1:attempt-1"
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "user_message_written": True,
        "hitl_resume": {
            "approval_id": "approval-1",
            "resume_attempt_id": dispatch_id,
            "resume_value": {"approved": True},
        },
    }
    payload_store = _FakePayloadStore(payload, key=dispatch_id)
    task_executor = _FakeTaskExecutor()
    task_manager = SimpleNamespace(_tasks={}, _run_info={}, _ensure_executor=lambda: task_executor)

    async def _executor_fn(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda _key: _executor_fn)
    activation = AsyncMock(return_value=True)
    monkeypatch.setattr(arq_worker, "wait_for_hitl_resume_activation", activation)
    limiter = _FakeLimiter()
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)
    release_checks: list[str] = []

    async def _wait_for_release(run_id: str, user_id: str | None) -> bool:
        release_checks.append(f"{run_id}:{user_id}")
        return True

    monkeypatch.setattr(arq_worker, "wait_for_hitl_source_release", _wait_for_release)

    await arq_worker.run_agent_task({"payload_store": payload_store}, dispatch_id)

    assert task_executor.run_calls[0]["run_id"] == "run-1"
    assert task_executor.run_calls[0]["existing_trace_id"] == "trace-1"
    assert task_executor.run_calls[0]["hitl_resume"] == payload["hitl_resume"]
    assert payload_store.deleted == [dispatch_id]
    assert release_checks == ["run-1:user-1"]
    assert limiter.acquire_calls == [("user-1", "run-1")]
    activation.assert_awaited_once_with("approval-1", dispatch_id)


@pytest.mark.asyncio
async def test_parallel_resume_worker_retries_during_same_run_source_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def payload(approval_id: str) -> dict:
        return {
            "session_id": "session-1",
            "run_id": "run-1",
            "trace_id": "trace-1",
            "agent_id": "search",
            "message": "",
            "user_id": "user-1",
            "executor_key": "agent_stream",
            "hitl_resume": {
                "approval_id": approval_id,
                "resume_value": {"approved": True},
            },
        }

    task_executor = _FakeTaskExecutor()
    task_manager = SimpleNamespace(_tasks={}, _run_info={}, _ensure_executor=lambda: task_executor)
    limiter = _FakeLimiter()
    redis = _ResumeStartupRedis()
    first_waiting = asyncio.Event()
    release_first = asyncio.Event()
    wait_calls = 0

    async def wait_for_release(_run_id: str, _user_id: str | None) -> bool:
        nonlocal wait_calls
        wait_calls += 1
        if wait_calls == 1:
            first_waiting.set()
            await release_first.wait()
        return True

    async def executor_fn(*_args, **_kwargs):
        if False:
            yield None

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda _key: executor_fn)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)
    monkeypatch.setattr(arq_worker, "wait_for_hitl_source_release", wait_for_release)
    monkeypatch.setattr(arq_worker, "get_redis_client", lambda: redis, raising=False)

    first = asyncio.create_task(
        arq_worker.run_agent_task(
            {"payload_store": _FakePayloadStore(payload("approval-1"), key="dispatch-1")},
            "dispatch-1",
        )
    )
    await first_waiting.wait()

    with pytest.raises(Retry):
        await arq_worker.run_agent_task(
            {"payload_store": _FakePayloadStore(payload("approval-2"), key="dispatch-2")},
            "dispatch-2",
        )

    assert wait_calls == 1
    assert task_executor.run_calls == []

    release_first.set()
    await first
    assert len(task_executor.run_calls) == 1


@pytest.mark.asyncio
async def test_hitl_resume_retries_without_running_when_concurrency_slot_is_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_id = "hitl-resume:approval-1:attempt-busy"
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "user_message_written": True,
        "hitl_resume": {"approval_id": "approval-1", "resume_value": {"approved": True}},
    }
    payload_store = _FakePayloadStore(payload, key=dispatch_id)
    task_executor = _FakeTaskExecutor()
    task_manager = SimpleNamespace(_tasks={}, _run_info={}, _ensure_executor=lambda: task_executor)
    limiter = _FakeLimiter(can_acquire=False)

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)
    monkeypatch.setattr(arq_worker, "wait_for_hitl_source_release", AsyncMock(return_value=True))

    with pytest.raises(Retry):
        await arq_worker.run_agent_task({"payload_store": payload_store}, dispatch_id)

    assert limiter.acquire_calls == [("user-1", "run-1")]
    assert task_executor.run_calls == []
    assert payload_store.deleted == []


@pytest.mark.asyncio
async def test_hitl_resume_releases_slot_when_pending_status_update_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_id = "hitl-resume:approval-1:status-failure"
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "hitl_resume": {"approval_id": "approval-1", "resume_value": {"approved": True}},
    }
    payload_store = _FakePayloadStore(payload, key=dispatch_id)
    task_executor = _StatusFailingTaskExecutor()
    task_manager = SimpleNamespace(_tasks={}, _run_info={}, _ensure_executor=lambda: task_executor)
    limiter = _FakeLimiter()

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)
    monkeypatch.setattr(arq_worker, "wait_for_hitl_source_release", AsyncMock(return_value=True))

    with pytest.raises(RuntimeError, match="mongo unavailable"):
        await arq_worker.run_agent_task({"payload_store": payload_store}, dispatch_id)

    assert limiter.acquire_calls == [("user-1", "run-1")]
    assert limiter.release_calls == [("user-1", "run-1", False)]
    assert task_executor.run_calls == []
    assert payload_store.deleted == []


@pytest.mark.asyncio
async def test_hitl_resume_releases_slot_when_executor_resolution_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_id = "hitl-resume:approval-1:executor-import-failure"
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "hitl_resume": {"approval_id": "approval-1", "resume_value": {"approved": True}},
    }
    payload_store = _FakePayloadStore(payload, key=dispatch_id)
    task_executor = _FakeTaskExecutor()
    task_manager = SimpleNamespace(_tasks={}, _run_info={}, _ensure_executor=lambda: task_executor)
    limiter = _FakeLimiter()

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)
    monkeypatch.setattr(arq_worker, "wait_for_hitl_source_release", AsyncMock(return_value=True))
    monkeypatch.setattr(
        arq_worker,
        "_resolve_executor",
        lambda _key: (_ for _ in ()).throw(RuntimeError("executor import failed")),
    )

    with pytest.raises(RuntimeError, match="executor import failed"):
        await arq_worker.run_agent_task({"payload_store": payload_store}, dispatch_id)

    assert limiter.release_calls == [("user-1", "run-1", False)]
    assert task_executor.run_calls == []
    assert payload_store.deleted == []


@pytest.mark.asyncio
async def test_hitl_resume_retries_without_claiming_capacity_while_source_is_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_id = "hitl-resume:approval-1:source-active"
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "hitl_resume": {"approval_id": "approval-1", "resume_value": {"approved": True}},
    }
    payload_store = _FakePayloadStore(payload, key=dispatch_id)
    task_executor = _FakeTaskExecutor()
    task_manager = SimpleNamespace(_tasks={}, _run_info={}, _ensure_executor=lambda: task_executor)
    limiter = _FakeLimiter()

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)
    monkeypatch.setattr(arq_worker, "wait_for_hitl_source_release", AsyncMock(return_value=False))

    with pytest.raises(Retry):
        await arq_worker.run_agent_task({"payload_store": payload_store}, dispatch_id)

    assert limiter.acquire_calls == []
    assert task_executor.status_calls == []
    assert task_executor.run_calls == []
    assert payload_store.deleted == []


@pytest.mark.asyncio
async def test_unactivated_prepared_hitl_resume_is_deleted_without_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_id = "hitl-resume:approval-1:orphan"
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "hitl_resume": {
            "approval_id": "approval-1",
            "resume_attempt_id": dispatch_id,
            "resume_value": {"approved": True},
        },
    }
    payload_store = _FakePayloadStore(payload, key=dispatch_id)
    manager_calls: list[bool] = []

    monkeypatch.setattr(
        arq_worker,
        "wait_for_hitl_resume_activation",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        arq_worker,
        "get_task_manager",
        lambda: manager_calls.append(True),
    )

    await arq_worker.run_agent_task({"payload_store": payload_store}, dispatch_id)

    assert payload_store.deleted == [dispatch_id]
    assert manager_calls == []


@pytest.mark.asyncio
async def test_suspended_arq_source_publishes_handoff_after_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "hello",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "user_message_written": True,
    }
    payload_store = _FakePayloadStore(payload)
    task_executor = _SuspendedTaskExecutor()
    task_manager = SimpleNamespace(_tasks={}, _run_info={}, _ensure_executor=lambda: task_executor)
    order: list[str] = []

    class _OrderedLimiter:
        async def release(self, _user_id, _run_id, dequeue=True):
            order.append("release")

    original_delete = payload_store.delete

    async def _delete(key: str) -> bool:
        order.append("delete")
        return await original_delete(key)

    async def _mark(run_id: str) -> None:
        order.append(f"mark:{run_id}")

    payload_store.delete = _delete  # type: ignore[method-assign]

    async def _executor_fn(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda _key: _executor_fn)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: _OrderedLimiter())
    monkeypatch.setattr(arq_worker, "mark_hitl_source_released", _mark)

    await arq_worker.run_agent_task({"payload_store": payload_store}, "run-1")

    assert order == ["delete", "release", "mark:run-1"]


@pytest.mark.asyncio
async def test_run_agent_task_imports_default_executor_when_registry_is_cold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "hello",
        "display_message": "hello display",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "user_message_written": True,
    }
    payload_store = _FakePayloadStore(payload)
    task_executor = _FakeTaskExecutor()
    limiter = _FakeLimiter()
    task_manager = SimpleNamespace(
        _tasks={},
        _run_info={},
        _ensure_executor=lambda: task_executor,
    )
    calls = {"registry": 0, "imports": []}

    async def _executor_fn(*args, **kwargs):
        if False:
            yield None

    def _get_registered_executor(key: str):
        calls["registry"] += 1
        return None if calls["registry"] == 1 else _executor_fn

    def _import_module(name: str):
        calls["imports"].append(name)
        return SimpleNamespace()

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_registered_executor", _get_registered_executor)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)
    monkeypatch.setattr(arq_worker, "import_module", _import_module, raising=False)

    await arq_worker.run_agent_task({"payload_store": payload_store}, "run-1")

    assert calls["imports"] == ["src.api.routes.chat"]
    assert task_executor.run_calls
    assert payload_store.deleted == ["run-1"]
    assert limiter.release_calls == [("user-1", "run-1", True)]


@pytest.mark.asyncio
async def test_run_agent_task_cleans_up_when_executor_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "hello",
        "display_message": "hello display",
        "user_id": "user-1",
        "executor_key": "missing_executor",
        "user_message_written": True,
    }
    payload_store = _FakePayloadStore(payload)
    task_executor = _FakeTaskExecutor()
    limiter = _FakeLimiter()
    task_manager = SimpleNamespace(
        _tasks={},
        _run_info={},
        _ensure_executor=lambda: task_executor,
    )

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda key: None)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)

    await arq_worker.run_agent_task({"payload_store": payload_store}, "run-1")

    assert task_executor.run_calls == []
    assert task_executor.status_calls
    assert payload_store.deleted == ["run-1"]
    assert limiter.release_calls == [("user-1", "run-1", True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("planned_shutdown", [False, True])
async def test_run_agent_task_marks_recoverable_and_deletes_payload_when_cancelled(
    monkeypatch: pytest.MonkeyPatch,
    planned_shutdown: bool,
) -> None:
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "hello",
        "display_message": "hello display",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "user_message_written": True,
    }
    payload_store = _FakePayloadStore(payload)
    task_executor = _CancelledTaskExecutor()
    recoverable_failures: list[tuple[str, str, str]] = []
    limiter = _FakeLimiter()

    async def _fake_mark_recoverable_failure(
        session_id: str,
        run_id: str,
        error_message: str,
    ) -> None:
        recoverable_failures.append((session_id, run_id, error_message))

    task_manager = SimpleNamespace(
        _tasks={},
        _run_info={},
        _ensure_executor=lambda: task_executor,
        _mark_run_recoverable_failure=_fake_mark_recoverable_failure,
    )

    async def _executor_fn(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda key: _executor_fn)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)

    monkeypatch.setattr("src.infra.task.lifecycle.is_shutting_down", lambda: planned_shutdown)

    with pytest.raises(asyncio.CancelledError):
        await arq_worker.run_agent_task({"payload_store": payload_store}, "run-1")

    assert task_executor.run_calls
    reason = "Server shutdown" if planned_shutdown else "Worker task interrupted"
    assert recoverable_failures == [("session-1", "run-1", reason)]
    assert payload_store.deleted == ["run-1"]
    assert limiter.release_calls == [("user-1", "run-1", False)]


@pytest.mark.asyncio
async def test_run_agent_task_does_not_mark_user_cancelled_run_recoverable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "hello",
        "display_message": "hello display",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "user_message_written": True,
    }
    payload_store = _FakePayloadStore(payload)
    task_executor = _CancelledTaskExecutor()
    recoverable_failures: list[tuple[str, str, str]] = []
    limiter = _FakeLimiter()

    async def _fake_mark_recoverable_failure(
        session_id: str,
        run_id: str,
        error_message: str,
    ) -> None:
        recoverable_failures.append((session_id, run_id, error_message))

    task_manager = SimpleNamespace(
        _tasks={},
        _run_info={},
        _ensure_executor=lambda: task_executor,
        _mark_run_recoverable_failure=_fake_mark_recoverable_failure,
        storage=_FakeStorage(
            {
                "current_run_id": "run-1",
                "task_status": "cancelled",
                "task_error_code": "cancelled",
                "task_recoverable": False,
            }
        ),
    )

    async def _executor_fn(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda key: _executor_fn)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)

    await arq_worker.run_agent_task({"payload_store": payload_store}, "run-1")

    assert task_executor.run_calls
    assert recoverable_failures == []
    assert payload_store.deleted == ["run-1"]
    assert limiter.release_calls == [("user-1", "run-1", True)]


@pytest.mark.asyncio
async def test_run_agent_task_deletes_payload_after_task_interrupted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "hello",
        "display_message": "hello display",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "user_message_written": True,
    }
    payload_store = _FakePayloadStore(payload)
    task_executor = _InterruptedTaskExecutor()
    limiter = _FakeLimiter()
    task_manager = SimpleNamespace(
        _tasks={},
        _run_info={},
        _ensure_executor=lambda: task_executor,
    )

    async def _executor_fn(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda key: _executor_fn)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)

    await arq_worker.run_agent_task({"payload_store": payload_store}, "run-1")

    assert task_executor.run_calls
    assert payload_store.deleted == ["run-1"]
    assert limiter.release_calls == [("user-1", "run-1", True)]


@pytest.mark.asyncio
async def test_run_agent_task_marks_failed_and_deletes_payload_when_watchdog_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "hello",
        "display_message": "hello display",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "user_message_written": True,
    }
    payload_store = _FakePayloadStore(payload)
    task_executor = _HangingTaskExecutor()
    limiter = _FakeLimiter()
    task_manager = SimpleNamespace(
        _tasks={},
        _run_info={},
        _ensure_executor=lambda: task_executor,
    )

    async def _executor_fn(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda key: _executor_fn)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)
    monkeypatch.setattr(arq_worker, "_run_watchdog_timeout", lambda: 0.05)

    await arq_worker.run_agent_task({"payload_store": payload_store}, "run-1")

    assert task_executor.run_calls
    failed_calls = [call for call in task_executor.status_calls if call[0][1] is TaskStatus.FAILED]
    assert failed_calls, task_executor.status_calls
    assert "watchdog" in str(failed_calls[0])
    assert payload_store.deleted == ["run-1"]
    assert limiter.release_calls == [("user-1", "run-1", True)]


@pytest.mark.asyncio
async def test_run_watchdog_timeout_returns_none_when_config_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(arq_worker.settings, "TASK_RUN_WATCHDOG_TIMEOUT", 0.0, raising=False)
    assert arq_worker._run_watchdog_timeout() is None

    monkeypatch.setattr(arq_worker.settings, "TASK_RUN_WATCHDOG_TIMEOUT", 120.0, raising=False)
    assert arq_worker._run_watchdog_timeout() == 120.0


@pytest.mark.asyncio
async def test_run_agent_task_keeps_payload_for_non_cancel_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "hello",
        "display_message": "hello display",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "user_message_written": True,
    }
    payload_store = _FakePayloadStore(payload)
    task_executor = _GenericFailingTaskExecutor()
    task_manager = SimpleNamespace(
        _tasks={},
        _run_info={},
        _ensure_executor=lambda: task_executor,
    )

    async def _executor_fn(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda key: _executor_fn)

    with pytest.raises(RuntimeError, match="boom"):
        await arq_worker.run_agent_task({"payload_store": payload_store}, "run-1")

    assert task_executor.run_calls
    assert payload_store.deleted == []


@pytest.mark.asyncio
async def test_run_agent_task_deletes_payload_after_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "session_id": "session-1",
        "run_id": "run-1",
        "trace_id": "trace-1",
        "agent_id": "search",
        "message": "hello",
        "display_message": "hello display",
        "user_id": "user-1",
        "executor_key": "agent_stream",
        "user_message_written": True,
    }
    payload_store = _FakePayloadStore(payload)
    task_executor = _FakeTaskExecutor()
    limiter = _FakeLimiter()
    task_manager = SimpleNamespace(
        _tasks={},
        _run_info={},
        _ensure_executor=lambda: task_executor,
    )

    async def _executor_fn(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(arq_worker, "get_task_manager", lambda: task_manager)
    monkeypatch.setattr(arq_worker, "get_registered_executor", lambda key: _executor_fn)
    monkeypatch.setattr(arq_worker, "get_concurrency_limiter", lambda: limiter)

    reclaimed = []

    async def reclaim():
        assert not task_manager._tasks
        assert payload_store.deleted == ["run-1"]
        reclaimed.append(True)

    monkeypatch.setattr(
        arq_worker, "get_memory_monitor", lambda: SimpleNamespace(reclaim_finished_run=reclaim)
    )
    await arq_worker.run_agent_task({"payload_store": payload_store}, "run-1")

    assert reclaimed == [True]
    assert payload_store.deleted == ["run-1"]
    assert limiter.release_calls == [("user-1", "run-1", True)]
