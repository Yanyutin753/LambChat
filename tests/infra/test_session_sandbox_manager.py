from __future__ import annotations

import asyncio
from collections import OrderedDict
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from src.infra.backend.lazy_sandbox import LazySandboxBackend
from src.infra.sandbox import session_manager as sandbox_module


@pytest.fixture(autouse=True)
def sandbox_account_authority(monkeypatch):
    from src.infra.envvar.storage import EnvVarStorage
    from src.infra.role.storage import RoleStorage
    from src.infra.user.storage import UserStorage

    account = SimpleNamespace(id="user-1", username="runner", roles=["runner"], is_active=True)
    role = SimpleNamespace(name="runner", permissions=["sandbox:execute", "sandbox:read"])
    monkeypatch.setattr(EnvVarStorage, "get_decrypted_vars", AsyncMock(return_value={}))
    monkeypatch.setattr(UserStorage, "get_by_id", AsyncMock(return_value=account))
    monkeypatch.setattr(RoleStorage, "get_by_names", AsyncMock(return_value=[role]))
    monkeypatch.setattr(sandbox_module.SessionSandboxManager, "_verify_cloud_storage", AsyncMock())
    monkeypatch.setattr(
        sandbox_module.SessionSandboxManager,
        "_prepare_cloud_storage",
        AsyncMock(
            return_value={"volume_id": "test-volume", "name": "test", "mount_path": "/home/user"}
        ),
    )


class _FakeE2BAdapter:
    def __init__(self) -> None:
        self.method_calls: list[str] = []
        self.connected: list[str] = []
        self.created = type("FakeE2BSandbox", (), {"sandbox_id": "created-e2b-sandbox"})()

    def sandbox_is_running(self, _provider_obj) -> bool:
        self.method_calls.append("sandbox_is_running")
        return True

    def extend_timeout(self, _provider_obj, _timeout: int) -> None:
        self.method_calls.append("extend_timeout")

    def get_work_dir(self, _provider_obj) -> str:
        self.method_calls.append("get_work_dir")
        return "/home/user"

    def get_sandbox_info(self, _provider_obj) -> dict:
        self.method_calls.append("get_sandbox_info")
        return {"sandbox_id": "sandbox-1", "state": "running"}

    def get_sandbox(self, sandbox_id: str):
        self.method_calls.append("get_sandbox")
        self.connected.append(sandbox_id)
        return object()

    def get_sandbox_id(self, _sandbox) -> str:
        return "created-e2b-sandbox"

    def create_sandbox(self, user_id=None, envs=None, *, storage=None):
        self.method_calls.append("create_sandbox")
        return self.created, "/home/user"


class _FakeCubeAdapter(_FakeE2BAdapter):
    ASLEEP_STATES = frozenset({"paused", "pausing"})

    def __init__(self) -> None:
        super().__init__()
        self.connected: list[str] = []
        self.killed: list[str] = []
        self.stopped: list[str] = []
        self.statuses: dict[str, str] = {}
        self.created = type("FakeCubeSandbox", (), {"sandbox_id": "created-sandbox"})()

    def get_sandbox(self, sandbox_id: str):
        self.method_calls.append("get_sandbox")
        self.connected.append(sandbox_id)
        return object()

    def get_status(self, sandbox_id: str) -> str | None:
        self.method_calls.append(f"get_status:{sandbox_id}")
        return self.statuses.get(sandbox_id, "running")

    def handle_for(self, sandbox_id: str):
        return SimpleNamespace(sandbox_id=sandbox_id)

    def stop_sandbox(self, sandbox) -> None:
        self.method_calls.append("stop_sandbox")
        self.stopped.append(sandbox.sandbox_id)

    def get_sandbox_id(self, _sandbox) -> str:
        return "created-sandbox"

    def create_sandbox(self, user_id=None, envs=None, *, storage=None):
        self.method_calls.append("create_sandbox")
        return self.created, "/home/user"

    def list_user_sandboxes(self, user_id: str) -> list[dict]:
        self.method_calls.append("list_user_sandboxes")
        return []

    def kill_sandbox(self, sandbox) -> None:
        self.method_calls.append("kill_sandbox")
        self.killed.append(sandbox)


class _FakeMongoClient:
    def __init__(self, collection: Any) -> None:
        self._collection = collection

    def __getitem__(self, name: str):
        if name == sandbox_module.BINDING_COLLECTION:
            return self._collection
        return self


class _MemoryBindingCollection:
    def __init__(self) -> None:
        self.doc: dict[str, Any] | None = None

    async def find_one(self, query: dict[str, Any]) -> dict[str, Any] | None:
        if self.doc is None or self.doc.get("user_id") != query.get("user_id"):
            return None
        return dict(self.doc)

    async def update_one(self, query: dict[str, Any], update: dict[str, Any], upsert: bool = False):
        if self.doc is None:
            if not upsert:
                return None
            self.doc = {"user_id": query["user_id"]}
        for key, value in update.get("$setOnInsert", {}).items():
            self.doc.setdefault(key, value)
        for key, value in update.get("$set", {}).items():
            target = self.doc
            parts = key.split(".")
            for part in parts[:-1]:
                target = target.setdefault(part, {})
            target[parts[-1]] = value
        return None


class _RecordingPresenter:
    def __init__(self) -> None:
        self.attempts: list[str] = []

    async def emit_sandbox_starting(self) -> None:
        self.attempts.append("starting")

    async def emit_sandbox_ready(self, sandbox_id: str, work_dir: str) -> None:
        del sandbox_id, work_dir
        self.attempts.append("ready")

    async def emit_sandbox_error(self, error: str) -> None:
        del error
        self.attempts.append("error")


async def _cancel_lazy_creation_and_finish_manager(
    manager: sandbox_module.SessionSandboxManager,
    *,
    create_entered: asyncio.Event,
    release_create: asyncio.Event,
) -> _RecordingPresenter:
    presenter = _RecordingPresenter()
    backend = LazySandboxBackend(
        session_id="session-1",
        user_id="user-1",
        presenter=presenter,
        manager_factory=lambda: manager,
    )
    operation = asyncio.create_task(backend.aresolve_path("report.txt"))
    await asyncio.wait_for(create_entered.wait(), timeout=5)

    operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation
    release_create.set()

    initialization_task = backend._initialization_task  # noqa: SLF001
    assert initialization_task is not None
    await initialization_task
    with pytest.raises(RuntimeError, match="Lazy sandbox is closed"):
        await backend.aresolve_path("later.txt")
    return presenter


@pytest.mark.asyncio
async def test_cancelled_lazy_e2b_create_completes_manager_binding_and_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_entered = asyncio.Event()
    release_create = asyncio.Event()
    collection = _MemoryBindingCollection()
    adapter = _FakeE2BAdapter()
    manager = sandbox_module.SessionSandboxManager()
    manager._e2b_adapter = adapter
    manager._cube_adapter = None
    manager._collection = collection

    async def gated_run_blocking_io(func, *args, **kwargs):
        del kwargs
        if func.__name__ == "_sync_create":
            create_entered.set()
            await release_create.wait()
        return func(*args)

    async def no_user_env_vars(_user_id: str) -> dict[str, str]:
        return {}

    async def no_async_side_effect(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "e2b")
    monkeypatch.setattr(sandbox_module, "run_blocking_io", gated_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", gated_run_blocking_io)
    monkeypatch.setattr(manager, "_get_user_env_vars", no_user_env_vars)
    monkeypatch.setattr(manager, "_ensure_work_dir", no_async_side_effect)
    monkeypatch.setattr(
        "src.infra.sandbox._e2b_helpers.sync_sandbox_env_vars",
        no_async_side_effect,
    )

    presenter = await _cancel_lazy_creation_and_finish_manager(
        manager,
        create_entered=create_entered,
        release_create=release_create,
    )

    assert manager._cache["user-1"][0] == "created-e2b-sandbox"
    assert collection.doc is not None
    assert collection.doc["sandboxes"]["e2b"]["sandbox_id"] == "created-e2b-sandbox"
    assert presenter.attempts == ["starting"]


@pytest.mark.asyncio
async def test_cancelled_lazy_cubesandbox_create_completes_manager_binding_and_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_entered = asyncio.Event()
    release_create = asyncio.Event()
    collection = _MemoryBindingCollection()
    adapter = _FakeCubeAdapter()
    manager = sandbox_module.SessionSandboxManager()
    manager._e2b_adapter = None
    manager._cube_adapter = adapter
    manager._collection = collection

    async def gated_run_blocking_io(func, *args, **kwargs):
        del kwargs
        if func.__name__ == "_sync_create":
            create_entered.set()
            await release_create.wait()
        return func(*args)

    async def no_user_env_vars(_user_id: str) -> dict[str, str]:
        return {}

    async def no_async_side_effect(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "cubesandbox")
    monkeypatch.setattr(sandbox_module, "run_blocking_io", gated_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", gated_run_blocking_io)
    monkeypatch.setattr(manager, "_get_user_env_vars", no_user_env_vars)
    monkeypatch.setattr(manager, "_ensure_work_dir", no_async_side_effect)
    monkeypatch.setattr(
        "src.infra.sandbox._cubesandbox_helpers.sync_sandbox_env_vars",
        no_async_side_effect,
    )

    presenter = await _cancel_lazy_creation_and_finish_manager(
        manager,
        create_entered=create_entered,
        release_create=release_create,
    )

    assert manager._cache["user-1"][0] == "created-sandbox"
    assert collection.doc is not None
    assert collection.doc["sandboxes"]["cubesandbox"]["sandbox_id"] == "created-sandbox"
    assert presenter.attempts == ["starting"]


@pytest.mark.asyncio
async def test_cancelled_lazy_daytona_create_completes_manager_binding_and_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _DaytonaSandbox:
        id = "created-daytona-sandbox"

        def get_work_dir(self) -> str:
            return "/home/daytona"

    class _DaytonaClient:
        def create(self, _params) -> _DaytonaSandbox:
            return _DaytonaSandbox()

    create_entered = asyncio.Event()
    release_create = asyncio.Event()
    collection = _MemoryBindingCollection()
    manager = sandbox_module.SessionSandboxManager()
    manager._e2b_adapter = None
    manager._cube_adapter = None
    manager._daytona_client = _DaytonaClient()
    manager._collection = collection

    async def gated_run_blocking_io(func, *args, **kwargs):
        del kwargs
        if func.__name__ == "_sync_create":
            create_entered.set()
            await release_create.wait()
        return func(*args)

    async def no_user_env_vars(_user_id: str) -> dict[str, str]:
        return {}

    async def no_async_side_effect(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "daytona")
    monkeypatch.setattr(sandbox_module, "run_blocking_io", gated_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", gated_run_blocking_io)
    monkeypatch.setattr(manager, "_get_user_env_vars", no_user_env_vars)
    monkeypatch.setattr(manager, "_ensure_work_dir", no_async_side_effect)
    monkeypatch.setattr(
        "src.infra.sandbox._daytona_helpers.sync_sandbox_env_vars",
        no_async_side_effect,
    )

    presenter = await _cancel_lazy_creation_and_finish_manager(
        manager,
        create_entered=create_entered,
        release_create=release_create,
    )

    assert manager._cache["user-1"][0] == "created-daytona-sandbox"
    assert collection.doc is not None
    assert collection.doc["sandboxes"]["daytona"]["sandbox_id"] == "created-daytona-sandbox"
    assert presenter.attempts == ["starting"]


@pytest.mark.asyncio
async def test_binding_is_scoped_by_sandbox_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = _MemoryBindingCollection()
    monkeypatch.setattr(
        "src.infra.storage.mongodb.get_mongo_client",
        lambda: _FakeMongoClient(collection),
    )

    manager = sandbox_module.SessionSandboxManager()
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "e2b")
    await manager._save_binding("user-1", "e2b-sandbox", "running", is_new=True)

    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "cubesandbox")
    await manager._save_binding("user-1", "cube-sandbox", "running", is_new=True)

    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "e2b")
    e2b_binding = await manager._get_binding("user-1")
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "cubesandbox")
    cube_binding = await manager._get_binding("user-1")

    assert e2b_binding["sandbox_id"] == "e2b-sandbox"
    assert cube_binding["sandbox_id"] == "cube-sandbox"


@pytest.mark.asyncio
async def test_legacy_e2b_binding_is_reused_without_platform_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = _MemoryBindingCollection()
    collection.doc = {
        "user_id": "user-1",
        "sandbox_id": "legacy-e2b-sandbox",
        "sandbox_state": "running",
    }
    monkeypatch.setattr(
        "src.infra.storage.mongodb.get_mongo_client",
        lambda: _FakeMongoClient(collection),
    )
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "e2b")

    manager = sandbox_module.SessionSandboxManager()

    binding = await manager._get_binding("user-1")

    assert binding["sandbox_id"] == "legacy-e2b-sandbox"


@pytest.mark.asyncio
async def test_e2b_reconnects_legacy_binding_without_creating_new_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = _MemoryBindingCollection()
    collection.doc = {
        "user_id": "user-1",
        "sandbox_id": "legacy-e2b-sandbox",
        "sandbox_state": "running",
    }
    adapter = _FakeE2BAdapter()
    manager = sandbox_module.SessionSandboxManager()
    manager._e2b_adapter = adapter
    manager._cube_adapter = None

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        return func(*args)

    async def fake_ensure_work_dir(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(
        "src.infra.storage.mongodb.get_mongo_client",
        lambda: _FakeMongoClient(collection),
    )
    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(manager, "_ensure_work_dir", fake_ensure_work_dir)
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "e2b")
    monkeypatch.setattr(sandbox_module.settings, "E2B_TIMEOUT", 123)

    _backend, work_dir = await manager._get_or_create_e2b("session-1", "user-1")

    assert work_dir == "/home/user/sessions/session-1"
    assert adapter.connected == ["legacy-e2b-sandbox"]
    assert "create_sandbox" not in adapter.method_calls
    assert collection.doc["sandboxes"]["e2b"]["sandbox_id"] == "legacy-e2b-sandbox"


@pytest.mark.asyncio
async def test_e2b_cache_hit_runs_sync_sdk_calls_in_blocking_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _FakeE2BAdapter()
    manager = sandbox_module.SessionSandboxManager()
    manager._e2b_adapter = adapter
    manager._cache = OrderedDict(
        {"user-1": ("sandbox-1", SimpleNamespace(default=object()), object())}
    )

    blocking_calls: list[str] = []

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        blocking_calls.append(func.__name__)
        return func(*args)

    async def fake_save_binding(*_args, **_kwargs) -> None:
        return None

    async def fake_ensure_work_dir(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(manager, "_save_binding", fake_save_binding)
    monkeypatch.setattr(manager, "_get_binding", AsyncMock(return_value=None))
    monkeypatch.setattr(manager, "_ensure_work_dir", fake_ensure_work_dir)
    monkeypatch.setattr(sandbox_module.settings, "E2B_TIMEOUT", 123)

    _backend, work_dir = await manager._get_or_create_e2b("session-1", "user-1")

    assert work_dir == "/home/user/sessions/session-1"
    assert blocking_calls == ["sandbox_is_running", "extend_timeout", "get_work_dir"]
    assert adapter.method_calls == ["sandbox_is_running", "extend_timeout", "get_work_dir"]


@pytest.mark.asyncio
async def test_cubesandbox_cache_hit_uses_cube_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _FakeCubeAdapter()
    manager = sandbox_module.SessionSandboxManager()
    manager._cube_adapter = adapter
    manager._e2b_adapter = None
    manager._cache = OrderedDict(
        {"user-1": ("sandbox-1", SimpleNamespace(default=object()), object())}
    )

    blocking_calls: list[str] = []

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        blocking_calls.append(func.__name__)
        return func(*args)

    async def fake_save_binding(*_args, **_kwargs) -> None:
        return None

    async def fake_ensure_work_dir(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(manager, "_save_binding", fake_save_binding)
    monkeypatch.setattr(manager, "_get_binding", AsyncMock(return_value=None))
    monkeypatch.setattr(manager, "_ensure_work_dir", fake_ensure_work_dir)
    monkeypatch.setattr(sandbox_module.settings, "CUBE_TIMEOUT", 456, raising=False)

    _backend, work_dir = await manager._get_or_create_cubesandbox("session-1", "user-1")
    await asyncio.sleep(0)

    assert work_dir == "/home/user/sessions/session-1"
    assert blocking_calls == [
        "sandbox_is_running",
        "extend_timeout",
        "get_work_dir",
        "list_user_sandboxes",
    ]
    assert adapter.method_calls == [
        "sandbox_is_running",
        "extend_timeout",
        "get_work_dir",
        "list_user_sandboxes",
    ]


@pytest.mark.asyncio
async def test_cubesandbox_unbound_user_reuses_running_sandbox_found_by_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _FakeCubeAdapter()
    manager = sandbox_module.SessionSandboxManager()
    manager._cube_adapter = adapter
    manager._e2b_adapter = None

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        return func(*args)

    async def fake_get_binding(_user_id: str):
        return None

    async def fake_save_binding(*_args, **_kwargs) -> None:
        return None

    async def fake_ensure_work_dir(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(manager, "_get_binding", fake_get_binding)
    monkeypatch.setattr(manager, "_save_binding", fake_save_binding)
    monkeypatch.setattr(manager, "_ensure_work_dir", fake_ensure_work_dir)
    monkeypatch.setattr(
        adapter,
        "get_sandbox",
        lambda sandbox_id: object() if sandbox_id == "usable-existing-sandbox" else None,
    )
    monkeypatch.setattr(
        adapter,
        "list_user_sandboxes",
        lambda user_id: [
            {"sandboxID": "usable-existing-sandbox", "state": "running"},
        ],
    )

    backend, work_dir = await manager._get_or_create_cubesandbox("session-1", "user-1")

    assert work_dir == "/home/user/sessions/session-1"
    assert "user-1" in manager._cache
    assert manager._cache["user-1"][0] == "usable-existing-sandbox"
    assert getattr(backend.default, "work_dir", None) == "/home/user/sessions/session-1"
    assert "create_sandbox" not in adapter.method_calls


@pytest.mark.asyncio
async def test_cubesandbox_create_retains_other_user_sandboxes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _FakeCubeAdapter()
    manager = sandbox_module.SessionSandboxManager()
    manager._cube_adapter = adapter
    manager._e2b_adapter = None

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        return func(*args)

    async def fake_save_binding(*_args, **_kwargs) -> None:
        return None

    async def fake_get_user_env_vars(_user_id: str) -> dict[str, str]:
        return {}

    async def fake_ensure_work_dir(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(manager, "_save_binding", fake_save_binding)
    monkeypatch.setattr(manager, "_get_user_env_vars", fake_get_user_env_vars)
    monkeypatch.setattr(manager, "_ensure_work_dir", fake_ensure_work_dir)
    monkeypatch.setattr(
        adapter,
        "list_user_sandboxes",
        lambda user_id: [
            {"sandboxID": "old-1", "state": "running"},
            {"sandboxID": "created-sandbox", "state": "running"},
        ],
    )
    monkeypatch.setattr(
        adapter,
        "get_sandbox",
        lambda sandbox_id: sandbox_id,
    )

    await manager._create_and_bind_cubesandbox("session-1", "user-1")

    assert adapter.killed == []


@pytest.mark.asyncio
async def test_cubesandbox_reconnect_retains_other_user_sandboxes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _FakeCubeAdapter()
    manager = sandbox_module.SessionSandboxManager()
    manager._cube_adapter = adapter
    manager._e2b_adapter = None

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        return func(*args)

    async def fake_get_binding(_user_id: str):
        return {"sandbox_id": "bound-sandbox"}

    async def fake_save_binding(*_args, **_kwargs) -> None:
        return None

    async def fake_ensure_work_dir(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(manager, "_get_binding", fake_get_binding)
    monkeypatch.setattr(manager, "_save_binding", fake_save_binding)
    monkeypatch.setattr(manager, "_ensure_work_dir", fake_ensure_work_dir)
    monkeypatch.setattr(
        adapter,
        "get_sandbox",
        lambda sandbox_id: sandbox_id,
    )
    monkeypatch.setattr(
        adapter,
        "list_user_sandboxes",
        lambda user_id: [
            {"sandboxID": "old-1", "state": "running"},
            {"sandboxID": "bound-sandbox", "state": "running"},
        ],
    )

    await manager._get_or_create_cubesandbox("session-1", "user-1")
    await asyncio.sleep(0)

    assert adapter.killed == []


@pytest.mark.asyncio
async def test_ensure_work_dir_skips_already_ready_directory() -> None:
    manager = sandbox_module.SessionSandboxManager()
    commands: list[str] = []

    class _Backend:
        id = "sandbox-1"

        async def aexecute(self, command: str):
            commands.append(command)
            return type("Result", (), {"exit_code": 0, "output": command})()

    backend = type("Composite", (), {"default": _Backend()})()

    await manager._ensure_work_dir(backend, "/home/user/sessions/session-1")
    await manager._ensure_work_dir(backend, "/home/user/sessions/session-1")

    assert commands == [
        "mkdir -p /home/user/sessions/session-1 /home/user/shared",
    ]


def test_session_work_dir_uses_safe_session_specific_subdirectory() -> None:
    manager = sandbox_module.SessionSandboxManager()

    work_dir = manager._session_work_dir("/home/user", "../session with spaces/中文")

    assert work_dir == "/home/user/sessions/session-with-spaces"


@pytest.mark.asyncio
async def test_close_session_sandbox_manager_does_not_create_unused_singleton(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox_module._session_sandbox_manager = None

    def _raise_if_created() -> None:
        raise AssertionError("unused sandbox manager should not be created during close")

    monkeypatch.setattr(sandbox_module, "SessionSandboxManager", _raise_if_created)

    await sandbox_module.close_session_sandbox_manager()

    assert sandbox_module._session_sandbox_manager is None


@pytest.mark.asyncio
async def test_close_session_sandbox_manager_closes_existing_singleton() -> None:
    class _Manager:
        def __init__(self) -> None:
            self.close_calls = 0

        async def close_all(self) -> None:
            self.close_calls += 1

    manager = _Manager()
    sandbox_module._session_sandbox_manager = manager

    await sandbox_module.close_session_sandbox_manager()

    assert manager.close_calls == 1
    assert sandbox_module._session_sandbox_manager is None


@pytest.mark.asyncio
async def test_close_all_clears_collection_reference() -> None:
    manager = sandbox_module.SessionSandboxManager()
    manager._collection = object()

    await manager.close_all()

    assert manager._collection is None


@pytest.mark.asyncio
async def test_bindings_reuses_inflight_index_task_across_instances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowIndexCollection:
        def __init__(self) -> None:
            self.create_index_calls = 0

        async def create_index(self, *_args, **_kwargs) -> None:
            self.create_index_calls += 1
            started.set()
            await release.wait()

    collection = _SlowIndexCollection()
    monkeypatch.setattr(
        "src.infra.storage.mongodb.get_mongo_client",
        lambda: _FakeMongoClient(collection),
    )
    monkeypatch.setattr(sandbox_module.SessionSandboxManager, "_index_task", None, raising=False)
    monkeypatch.setattr(
        sandbox_module.SessionSandboxManager,
        "_index_ensured",
        False,
        raising=False,
    )

    first = sandbox_module.SessionSandboxManager()
    second = sandbox_module.SessionSandboxManager()

    first._bindings
    await asyncio.wait_for(started.wait(), timeout=1)
    second._bindings
    await asyncio.sleep(0)

    release.set()
    task = sandbox_module.SessionSandboxManager._index_task
    if task is not None:
        await task

    assert collection.create_index_calls == 1


@pytest.mark.asyncio
async def test_e2b_dead_binding_is_retained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unavailable bound sandbox must not be replaced with an empty workspace."""
    collection = _MemoryBindingCollection()
    collection.doc = {
        "user_id": "user-1",
        "sandbox_id": "expired-e2b-sandbox",
        "sandbox_state": "paused",
    }
    adapter = _FakeE2BAdapter()
    adapter.get_sandbox = lambda sandbox_id: None  # connect 失败（沙箱已被回收）
    manager = sandbox_module.SessionSandboxManager()
    manager._e2b_adapter = adapter
    manager._cube_adapter = None

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        return func(*args)

    async def fake_ensure_work_dir(*_args, **_kwargs) -> None:
        return None

    async def no_env_vars(_backend, _user_id) -> None:
        return None

    monkeypatch.setattr(
        "src.infra.storage.mongodb.get_mongo_client",
        lambda: _FakeMongoClient(collection),
    )
    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(manager, "_ensure_work_dir", fake_ensure_work_dir)
    monkeypatch.setattr("src.infra.sandbox._e2b_helpers.sync_sandbox_env_vars", no_env_vars)
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "e2b")
    monkeypatch.setattr(sandbox_module.settings, "E2B_TIMEOUT", 123)

    with pytest.raises(sandbox_module.SandboxPeekError, match="recycled"):
        await manager._get_or_create_e2b("session-1", "user-1")
    assert collection.doc["sandbox_id"] == "expired-e2b-sandbox"
    assert "create_sandbox" not in adapter.method_calls


@pytest.mark.asyncio
async def test_e2b_fresh_user_create_has_no_startup_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = _MemoryBindingCollection()
    adapter = _FakeE2BAdapter()
    manager = sandbox_module.SessionSandboxManager()
    manager._e2b_adapter = adapter
    manager._cube_adapter = None

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        return func(*args)

    async def fake_ensure_work_dir(*_args, **_kwargs) -> None:
        return None

    async def no_env_vars(_backend, _user_id) -> None:
        return None

    monkeypatch.setattr(
        "src.infra.storage.mongodb.get_mongo_client",
        lambda: _FakeMongoClient(collection),
    )
    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(manager, "_ensure_work_dir", fake_ensure_work_dir)
    monkeypatch.setattr("src.infra.sandbox._e2b_helpers.sync_sandbox_env_vars", no_env_vars)
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "e2b")
    monkeypatch.setattr(sandbox_module.settings, "E2B_TIMEOUT", 123)

    backend, _work_dir = await manager._get_or_create_e2b("session-1", "user-1")

    assert getattr(backend.default, "sandbox_startup_notice", None) is None


@pytest.mark.asyncio
async def test_cubesandbox_dead_binding_is_retained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = _MemoryBindingCollection()
    collection.doc = {
        "user_id": "user-1",
        "sandbox_id": "expired-cube-sandbox",
        "sandbox_state": "paused",
    }
    adapter = _FakeCubeAdapter()
    adapter.get_sandbox = lambda sandbox_id: None
    manager = sandbox_module.SessionSandboxManager()
    manager._cube_adapter = adapter
    manager._e2b_adapter = None

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        return func(*args)

    async def fake_ensure_work_dir(*_args, **_kwargs) -> None:
        return None

    async def no_env_vars(_backend, _user_id) -> None:
        return None

    monkeypatch.setattr(
        "src.infra.storage.mongodb.get_mongo_client",
        lambda: _FakeMongoClient(collection),
    )
    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(manager, "_ensure_work_dir", fake_ensure_work_dir)
    monkeypatch.setattr("src.infra.sandbox._cubesandbox_helpers.sync_sandbox_env_vars", no_env_vars)
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "cubesandbox")
    monkeypatch.setattr(sandbox_module.settings, "CUBE_TIMEOUT", 456, raising=False)

    with pytest.raises(sandbox_module.SandboxPeekError, match="recycled"):
        await manager._get_or_create_cubesandbox("session-1", "user-1")
    assert collection.doc["sandbox_id"] == "expired-cube-sandbox"
    assert "create_sandbox" not in adapter.method_calls


@pytest.mark.asyncio
async def test_e2b_stop_pauses_via_binding_when_cache_missed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跨 pod 场景：stop 时本进程无缓存，回退按 binding 暂停沙箱。"""
    collection = _MemoryBindingCollection()
    collection.doc = {
        "user_id": "user-1",
        "sandbox_id": "bound-e2b-sandbox",
        "sandbox_state": "running",
    }
    adapter = _FakeE2BAdapter()
    adapter.stopped: list[object] = []
    adapter.stop_sandbox = lambda sandbox: adapter.stopped.append(sandbox)
    manager = sandbox_module.SessionSandboxManager()
    manager._e2b_adapter = adapter
    manager._cube_adapter = None

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        return func(*args)

    monkeypatch.setattr(
        "src.infra.storage.mongodb.get_mongo_client",
        lambda: _FakeMongoClient(collection),
    )
    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "e2b")

    # 缓存为空（模拟其它 pod 处理的对话）
    assert "user-1" not in manager._cache

    assert await manager.stop("user-1") is True
    assert adapter.stopped == [object] or len(adapter.stopped) == 1
    state = collection.doc["sandboxes"]["e2b"]["sandbox_state"]
    assert state == "paused"


@pytest.mark.asyncio
async def test_e2b_stop_without_binding_returns_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = _MemoryBindingCollection()
    adapter = _FakeE2BAdapter()
    adapter.stopped: list[object] = []
    adapter.stop_sandbox = lambda sandbox: adapter.stopped.append(sandbox)
    manager = sandbox_module.SessionSandboxManager()
    manager._e2b_adapter = adapter
    manager._cube_adapter = None

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        return func(*args)

    monkeypatch.setattr(
        "src.infra.storage.mongodb.get_mongo_client",
        lambda: _FakeMongoClient(collection),
    )
    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)

    assert await manager.stop("user-1") is False
    assert adapter.stopped == []


@pytest.mark.asyncio
async def test_runtime_platform_switch_takes_effect_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """平台切换必须在运行时立即生效（2026-10-14 生产事故根因）。

    管理器构造于 cubesandbox 期、面板切回 e2b 后，get_or_create/stop 必须
    立即改走 e2b 分支；旧平台适配器与缓存后端一并作废，绝不能继续用旧
    平台处理新 run。
    """
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "cubesandbox")
    manager = sandbox_module.SessionSandboxManager()
    assert manager._cube_adapter is not None
    assert manager._e2b_adapter is None
    # Cube 期有用户缓存后端
    manager._cache["user-1"] = ("cube-sid", object(), object())

    dispatched: list[str] = []

    async def fake_cube(session_id, user_id, *, create=True):
        dispatched.append("cube")
        return object(), "/w"

    async def fake_e2b(session_id, user_id, *, create=True):
        dispatched.append("e2b")
        return object(), "/w"

    monkeypatch.setattr(manager, "_get_or_create_cubesandbox", fake_cube)
    monkeypatch.setattr(manager, "_get_or_create_e2b", fake_e2b)

    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "e2b")
    await manager.get_or_create("session-1", "user-1")

    assert dispatched == ["e2b"]
    assert manager._e2b_adapter is not None
    assert manager._cube_adapter is None
    assert "user-1" not in manager._cache  # 旧平台缓存后端已作废

    # stop 同样按当前平台分发
    async def fake_stop_e2b(user_id):
        dispatched.append("stop-e2b")
        return True

    monkeypatch.setattr(manager, "_stop_e2b", fake_stop_e2b)
    assert await manager.stop("user-1") is True
    assert dispatched[-1] == "stop-e2b"


@pytest.mark.asyncio
@pytest.mark.parametrize(("configured_timeout", "expected_timeout"), [(120.0, 10.0), (3.0, 3.0)])
async def test_cube_discovery_after_hot_switch_fails_fast_without_creating_workspace(
    monkeypatch: pytest.MonkeyPatch, configured_timeout: float, expected_timeout: float
) -> None:
    from cubesandbox.sandbox import requests

    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "e2b")
    monkeypatch.setattr(sandbox_module.settings, "CUBE_REQUEST_TIMEOUT", configured_timeout)
    manager = sandbox_module.SessionSandboxManager()
    binding = AsyncMock(return_value=None)
    monkeypatch.setattr(manager, "_get_binding", binding)
    create = AsyncMock()
    monkeypatch.setattr(manager, "_create_and_bind_cubesandbox", create)
    timeout_error = requests.exceptions.ReadTimeout("Cube API did not respond")
    observed_timeouts = []

    def timeout_on_list(self, url, *, headers, timeout):
        assert url.endswith("/sandboxes")
        observed_timeouts.append(timeout)
        raise timeout_error

    monkeypatch.setattr(requests.Session, "get", timeout_on_list)
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "cubesandbox")

    with pytest.raises(requests.exceptions.ReadTimeout) as error:
        await manager.get_or_create("session-1", "user-1")

    assert error.value is timeout_error
    assert observed_timeouts == [expected_timeout]
    create.assert_not_awaited()


class _FakeBoxdAdapter:
    def __init__(self) -> None:
        from src.infra.backend.boxd import BoxdMachine

        self.method_calls: list[str] = []
        self.stopped: list[str] = []
        self.deleted: list[str] = []
        self.existing: set[str] = set()
        self.statuses: dict[str, str] = {}
        self.usable = True
        self._machine_cls = BoxdMachine
        self._client = SimpleNamespace(machines=SimpleNamespace())

    def _machine(self, machine_id: str):
        return self._machine_cls(client=self._client, machine_id=machine_id)

    def create_sandbox(self, user_id=None, envs=None, *, storage=None):
        self.method_calls.append("create_sandbox")
        self.existing.add("boxd-new")
        return self._machine("boxd-new"), "/home/boxd"

    def get_sandbox(self, machine_id: str):
        self.method_calls.append(f"get_sandbox:{machine_id}")
        return self._machine(machine_id) if machine_id in self.existing else None

    def get_sandbox_id(self, machine) -> str:
        return machine.machine_id

    def get_work_dir(self, _machine) -> str:
        return "/home/boxd"

    ASLEEP_STATES = frozenset({"hibernated", "stopped"})

    def sandbox_is_running(self, _machine) -> bool:
        self.method_calls.append("sandbox_is_running")
        return self.usable

    def stop_sandbox(self, machine) -> None:
        self.method_calls.append("stop_sandbox")
        self.stopped.append(machine.machine_id)

    def kill_sandbox(self, machine) -> None:
        self.method_calls.append("kill_sandbox")
        self.deleted.append(machine.machine_id)

    def get_status(self, machine_id: str):
        self.method_calls.append(f"get_status:{machine_id}")
        if machine_id not in self.existing:
            return None
        return self.statuses.get(machine_id, "running")

    def machine_for(self, machine_id: str):
        return self._machine(machine_id)


def _boxd_manager(
    monkeypatch: pytest.MonkeyPatch, collection: _MemoryBindingCollection
) -> tuple[sandbox_module.SessionSandboxManager, _FakeBoxdAdapter, list[str]]:
    adapter = _FakeBoxdAdapter()
    manager = sandbox_module.SessionSandboxManager()
    manager._e2b_adapter = None
    manager._cube_adapter = None
    manager._boxd_adapter = adapter  # type: ignore[assignment]
    synced: list[str] = []

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        return func(*args)

    async def fake_ensure_work_dir(*_args, **_kwargs) -> None:
        return None

    async def record_env_sync(backend, user_id) -> None:
        synced.append(f"{user_id}:{backend.default.work_dir}")

    monkeypatch.setattr(
        "src.infra.storage.mongodb.get_mongo_client",
        lambda: _FakeMongoClient(collection),
    )
    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(manager, "_ensure_work_dir", fake_ensure_work_dir)
    monkeypatch.setattr("src.infra.sandbox._boxd_helpers.sync_sandbox_env_vars", record_env_sync)
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "boxd")
    return manager, adapter, synced


@pytest.mark.asyncio
async def test_boxd_first_use_creates_binds_and_caches_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.infra.backend.boxd import BoxdBackend

    collection = _MemoryBindingCollection()
    manager, adapter, synced = _boxd_manager(monkeypatch, collection)

    backend, work_dir = await manager.get_or_create("session-1", "user-1")

    assert work_dir == "/home/boxd/sessions/session-1"
    assert isinstance(backend.default, BoxdBackend)
    assert backend.default.work_dir == work_dir
    assert backend.default.id == "boxd-new"
    assert adapter.method_calls == ["create_sandbox"]
    assert synced == ["user-1:/home/boxd/sessions/session-1"]
    assert manager._cache["user-1"][0] == "boxd-new"
    assert collection.doc is not None
    assert collection.doc["sandboxes"]["boxd"]["sandbox_id"] == "boxd-new"
    assert collection.doc["sandboxes"]["boxd"]["sandbox_state"] == "running"


@pytest.mark.asyncio
async def test_boxd_bound_machine_is_reused_by_id_across_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = _MemoryBindingCollection()
    collection.doc = {
        "user_id": "user-1",
        "sandboxes": {"boxd": {"sandbox_id": "boxd-bound", "sandbox_state": "paused"}},
    }
    manager, adapter, _synced = _boxd_manager(monkeypatch, collection)
    adapter.existing.add("boxd-bound")

    first, _ = await manager.get_or_create("session-1", "user-1")
    second, work_dir = await manager.get_or_create("session-2", "user-1")

    assert first.default.id == second.default.id == "boxd-bound"
    assert work_dir == "/home/boxd/sessions/session-2"
    assert "create_sandbox" not in adapter.method_calls
    assert adapter.method_calls == ["get_sandbox:boxd-bound", "sandbox_is_running"]
    assert collection.doc["sandboxes"]["boxd"]["sandbox_state"] == "running"


@pytest.mark.asyncio
async def test_boxd_deleted_bound_machine_keeps_binding_and_is_not_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = _MemoryBindingCollection()
    collection.doc = {
        "user_id": "user-1",
        "sandboxes": {"boxd": {"sandbox_id": "boxd-deleted", "sandbox_state": "paused"}},
    }
    manager, adapter, _synced = _boxd_manager(monkeypatch, collection)

    with pytest.raises(sandbox_module.SandboxPeekError, match="recycled"):
        await manager.get_or_create("session-1", "user-1")

    assert collection.doc["sandboxes"]["boxd"]["sandbox_id"] == "boxd-deleted"
    assert "create_sandbox" not in adapter.method_calls


@pytest.mark.asyncio
async def test_boxd_browse_without_binding_does_not_create_a_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, adapter, _synced = _boxd_manager(monkeypatch, _MemoryBindingCollection())

    with pytest.raises(sandbox_module.SandboxPeekError, match="not_created"):
        await manager.get_or_create("session-1", "user-1", create=False)

    assert adapter.method_calls == []


@pytest.mark.asyncio
async def test_boxd_stop_hibernates_via_binding_when_cache_missed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = _MemoryBindingCollection()
    collection.doc = {
        "user_id": "user-1",
        "sandboxes": {"boxd": {"sandbox_id": "boxd-bound", "sandbox_state": "running"}},
    }
    manager, adapter, _synced = _boxd_manager(monkeypatch, collection)
    adapter.existing.add("boxd-bound")

    assert await manager.stop("user-1") is True
    assert adapter.stopped == ["boxd-bound"]
    assert collection.doc["sandboxes"]["boxd"]["sandbox_state"] == "paused"


@pytest.mark.asyncio
async def test_boxd_bind_failure_deletes_the_unbound_new_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, adapter, _synced = _boxd_manager(monkeypatch, _MemoryBindingCollection())
    monkeypatch.setattr(
        manager, "_save_binding", AsyncMock(side_effect=RuntimeError("binding changed"))
    )

    with pytest.raises(RuntimeError, match="binding changed"):
        await manager.get_or_create("session-1", "user-1")

    assert adapter.deleted == ["boxd-new"]
    assert adapter.stopped == []
    assert "user-1" not in manager._cache


def test_platform_switch_to_boxd_builds_only_the_boxd_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.infra.sandbox._adapters import BoxdSandboxAdapter

    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "daytona")
    manager = sandbox_module.SessionSandboxManager()
    assert manager._boxd_adapter is None

    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "boxd")
    manager._sync_platform_adapters()

    assert isinstance(manager._boxd_adapter, BoxdSandboxAdapter)
    assert manager._e2b_adapter is None
    assert manager._cube_adapter is None

    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "e2b")
    manager._sync_platform_adapters()
    assert manager._boxd_adapter is None


def test_boxd_does_not_provision_persistent_volumes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "boxd")
    manager = sandbox_module.SessionSandboxManager()

    with pytest.raises(RuntimeError, match="persistent volumes are not used"):
        manager._provision_cloud_storage("user-1", None)


@pytest.mark.asyncio
async def test_boxd_idle_stop_does_not_start_an_already_sleeping_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = _MemoryBindingCollection()
    collection.doc = {
        "user_id": "user-1",
        "sandboxes": {"boxd": {"sandbox_id": "boxd-bound", "sandbox_state": "running"}},
    }
    manager, adapter, _synced = _boxd_manager(monkeypatch, collection)
    adapter.existing.add("boxd-bound")
    adapter.statuses["boxd-bound"] = "stopped"

    assert await manager.stop("user-1") is True

    assert adapter.method_calls == ["get_status:boxd-bound"]
    assert collection.doc["sandboxes"]["boxd"]["sandbox_state"] == "paused"


@pytest.mark.asyncio
async def test_boxd_unusable_cached_machine_falls_back_to_the_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = _MemoryBindingCollection()
    collection.doc = {
        "user_id": "user-1",
        "sandboxes": {"boxd": {"sandbox_id": "boxd-bound", "sandbox_state": "running"}},
    }
    manager, adapter, _synced = _boxd_manager(monkeypatch, collection)
    adapter.existing.add("boxd-bound")
    await manager.get_or_create("session-1", "user-1")
    adapter.usable = False
    adapter.method_calls.clear()

    backend, _ = await manager.get_or_create("session-2", "user-1")

    assert backend.default.id == "boxd-bound"
    assert adapter.method_calls == ["sandbox_is_running", "get_sandbox:boxd-bound"]
    assert "create_sandbox" not in adapter.method_calls


def _cube_manager(
    monkeypatch: pytest.MonkeyPatch, collection: _MemoryBindingCollection
) -> tuple[sandbox_module.SessionSandboxManager, _FakeCubeAdapter]:
    adapter = _FakeCubeAdapter()
    manager = sandbox_module.SessionSandboxManager()
    manager._e2b_adapter = None
    manager._boxd_adapter = None
    manager._cube_adapter = adapter

    async def fake_run_blocking_io(func, *args, **kwargs):
        del kwargs
        return func(*args)

    monkeypatch.setattr(
        "src.infra.storage.mongodb.get_mongo_client",
        lambda: _FakeMongoClient(collection),
    )
    monkeypatch.setattr(sandbox_module, "run_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module, "run_long_blocking_io", fake_run_blocking_io)
    monkeypatch.setattr(sandbox_module.settings, "SANDBOX_PLATFORM", "cubesandbox")
    return manager, adapter


def _cube_binding(sandbox_id: str, state: str = "running") -> _MemoryBindingCollection:
    collection = _MemoryBindingCollection()
    collection.doc = {
        "user_id": "user-1",
        "sandbox_id": sandbox_id,
        "sandbox_state": state,
    }
    return collection


@pytest.mark.asyncio
async def test_cubesandbox_idle_stop_does_not_wake_an_already_paused_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # issue #1324: connect() resumes a paused sandbox, so a cross-pod idle stop must
    # read the control-plane state instead of reconnecting just to pause again.
    collection = _cube_binding("cube-bound")
    manager, adapter = _cube_manager(monkeypatch, collection)
    adapter.statuses["cube-bound"] = "paused"

    assert await manager.stop("user-1") is True

    assert adapter.connected == []
    assert adapter.stopped == []
    assert adapter.method_calls == ["get_status:cube-bound"]
    assert collection.doc["sandbox_state"] == "paused"


@pytest.mark.asyncio
async def test_cubesandbox_stop_without_cache_pauses_a_running_sandbox_by_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = _cube_binding("cube-bound")
    manager, adapter = _cube_manager(monkeypatch, collection)
    adapter.statuses["cube-bound"] = "running"

    assert await manager.stop("user-1") is True

    assert adapter.connected == []
    assert adapter.stopped == ["cube-bound"]
    assert collection.doc["sandbox_state"] == "paused"
    assert "user-1" not in manager._cache


@pytest.mark.asyncio
async def test_cubesandbox_stop_without_a_live_sandbox_returns_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, adapter = _cube_manager(monkeypatch, _cube_binding("cube-gone"))
    adapter.statuses["cube-gone"] = None  # type: ignore[assignment]

    assert await manager.stop("user-1") is False

    assert adapter.stopped == []
