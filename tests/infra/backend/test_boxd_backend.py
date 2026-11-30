"""boxd 后端与生命周期适配器：基于假客户端验证命令、文件与机器生命周期。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from boxd.errors import (
    AuthenticationError,
    ConflictError,
    MachineFileNotFoundError,
    MachinePermissionError,
    NotFoundError,
)

from src.infra.backend import boxd as boxd_backend_module
from src.infra.backend.boxd import BOXD_WORK_DIR, BoxdBackend, BoxdMachine
from src.infra.sandbox._adapters import BoxdSandboxAdapter


class _FakeFs:
    def __init__(self) -> None:
        self.contents: dict[str, bytes] = {}
        self.dirs: set[str] = set()
        self.writes: list[str] = []
        self.reads: list[str] = []
        self.denied: set[str] = set()

    def write(self, machine_id: str, path: str, data: bytes | str):
        if path in self.denied:
            raise MachinePermissionError(f"{path}: Permission denied")
        self.writes.append(path)
        self.contents[path] = data.encode() if isinstance(data, str) else bytes(data)
        return SimpleNamespace(path=path, size=len(self.contents[path]), type="file")

    def stat(self, machine_id: str, path: str):
        if path in self.dirs:
            return SimpleNamespace(path=path, size=4096, type="directory")
        if path not in self.contents:
            raise MachineFileNotFoundError(f"{path}: No such file or directory")
        return SimpleNamespace(path=path, size=len(self.contents[path]), type="file")

    def read(self, machine_id: str, path: str) -> bytes:
        self.reads.append(path)
        if path not in self.contents:
            raise MachineFileNotFoundError(f"{path}: No such file or directory")
        return self.contents[path]

    def read_stream(self, machine_id: str, path: str):
        data = self.read(machine_id, path)
        for start in range(0, len(data), 4):
            yield data[start : start + 4]


class _FakeMachines:
    def __init__(self) -> None:
        self.fs = _FakeFs()
        self.exec_calls: list[dict] = []
        self.exec_results: list[object] = []
        self.status: dict[str, str] = {}
        self.created: list[dict] = []
        self.calls: list[tuple[str, str]] = []

    # commands
    def exec(self, machine_id: str, command: str, **kwargs):
        self.exec_calls.append({"machine_id": machine_id, "command": command, **kwargs})
        if self.exec_results:
            result = self.exec_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return SimpleNamespace(stdout="ok\n", stderr="", exit_code=0)

    # lifecycle
    def create(self, name: str, **kwargs):
        self.created.append({"name": name, **kwargs})
        machine_id = f"machine-{len(self.created)}"
        self.status[machine_id] = "starting"
        return SimpleNamespace(id=machine_id, name=name, status="starting")

    def wait_until_ready(self, machine_id: str):
        self.calls.append(("wait_until_ready", machine_id))
        self.status[machine_id] = "running"
        return SimpleNamespace(id=machine_id, status="running")

    def get(self, machine_id: str):
        if machine_id not in self.status:
            raise NotFoundError("VM not found")
        return SimpleNamespace(id=machine_id, status=self.status[machine_id])

    def start(self, machine_id: str) -> None:
        self.calls.append(("start", machine_id))
        self.status[machine_id] = "starting"

    def hibernate(self, machine_id: str) -> None:
        self.calls.append(("hibernate", machine_id))
        self.status[machine_id] = "hibernated"

    def delete(self, machine_id: str) -> None:
        self.calls.append(("delete", machine_id))
        self.status.pop(machine_id, None)


def _backend(machines: _FakeMachines | None = None, **kwargs) -> tuple[BoxdBackend, _FakeMachines]:
    machines = machines or _FakeMachines()
    machines.status.setdefault("machine-1", "running")
    client = SimpleNamespace(machines=machines)
    return BoxdBackend(BoxdMachine(client=client, machine_id="machine-1"), **kwargs), machines


def _adapter(machines: _FakeMachines, **kwargs) -> BoxdSandboxAdapter:
    adapter = BoxdSandboxAdapter(api_key="bxd_test", **kwargs)
    adapter._client = SimpleNamespace(machines=machines)
    adapter._client_key = ("bxd_test", kwargs.get("region", ""))
    # Keep the constructor values instead of reloading global settings.
    adapter._sync_from_settings = lambda: None  # type: ignore[method-assign]
    return adapter


# ── backend: commands ────────────────────────────────────────────────


def test_execute_runs_bash_in_work_dir_by_machine_id() -> None:
    backend, machines = _backend(work_dir="/home/boxd/sessions/s1")

    result = backend.execute("echo hi && [[ 1 == 1 ]]")

    assert result.exit_code == 0
    call = machines.exec_calls[0]
    assert call["machine_id"] == "machine-1"
    assert call["command"].startswith("bash -c ")
    assert "cd /home/boxd/sessions/s1 && echo hi" in call["command"]


def test_execute_sends_user_env_with_every_call() -> None:
    backend, machines = _backend(env_vars={"API_TOKEN": "secret"})

    backend.execute("env")
    backend.env_vars = {"API_TOKEN": "rotated"}
    backend.execute("env")

    assert [call["env"] for call in machines.exec_calls] == [
        {"API_TOKEN": "secret"},
        {"API_TOKEN": "rotated"},
    ]


def test_execute_combines_stdout_stderr_and_keeps_exit_code() -> None:
    backend, machines = _backend()
    machines.exec_results.append(SimpleNamespace(stdout="out\n", stderr="err\n", exit_code=3))

    result = backend.execute("false")

    assert result.exit_code == 3
    assert result.output == "out\n\nerr\n"


def test_execute_timeout_defaults_to_setting_and_explicit_value_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(boxd_backend_module.settings, "BOXD_TIMEOUT", 900, raising=False)
    backend, machines = _backend()

    backend.execute("true")
    backend.execute("sleep 1", timeout=5)

    assert [call["timeout"] for call in machines.exec_calls] == [900, 5]


def test_execute_reports_timeout_as_failed_command() -> None:
    from boxd.errors import BoxdError

    backend, machines = _backend()
    machines.exec_results.append(BoxdError("exec timed out after 5s"))

    result = backend.execute("sleep 60", timeout=5)

    assert result.exit_code == -1
    assert result.output == "Command timed out after 5 seconds"


def test_execute_starts_a_stopped_machine_and_retries_once() -> None:
    backend, machines = _backend()
    machines.status["machine-1"] = "stopped"
    machines.exec_results.append(ConflictError("machine is stopped"))

    result = backend.execute("echo after-start")

    assert result.exit_code == 0
    assert ("start", "machine-1") in machines.calls
    assert ("wait_until_ready", "machine-1") in machines.calls
    assert len(machines.exec_calls) == 2


def test_execute_reports_other_errors_without_raising() -> None:
    backend, machines = _backend()
    machines.exec_results.append(AuthenticationError("API key not recognized"))

    result = backend.execute("echo hi")

    assert result.exit_code == -1
    assert "API key not recognized" in result.output


async def test_aexecute_uses_the_long_blocking_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes: list[float | None] = []

    async def fake_long_io(func, *args, timeout=None, **kwargs):
        lanes.append(timeout)
        return func(*args)

    monkeypatch.setattr(boxd_backend_module, "run_long_blocking_io", fake_long_io)
    backend, _machines = _backend(timeout=60)

    result = await backend.aexecute("echo hi")

    assert result.exit_code == 0
    assert lanes == [60 + boxd_backend_module._ASYNC_TIMEOUT_GRACE]


async def test_aexecute_client_side_timeout_returns_timeout_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow_long_io(func, *args, timeout=None, **kwargs):
        raise asyncio.TimeoutError

    monkeypatch.setattr(boxd_backend_module, "run_long_blocking_io", slow_long_io)
    backend, _machines = _backend()

    result = await backend.aexecute("sleep 999", timeout=7)

    assert result.exit_code == -1
    assert result.output == "Command timed out after 7 seconds"


def test_grep_uses_the_grep_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(boxd_backend_module.settings, "SANDBOX_GREP_TIMEOUT", 12, raising=False)
    backend, machines = _backend()
    machines.exec_results.append(SimpleNamespace(stdout="", stderr="", exit_code=1))

    result = backend.grep("needle", "/home/boxd")

    assert result.error is None
    assert machines.exec_calls[0]["timeout"] == 12


# ── backend: files ───────────────────────────────────────────────────


def test_upload_files_writes_exact_bytes_and_resolves_relative_paths() -> None:
    backend, machines = _backend(work_dir="/home/boxd/sessions/s1")
    payload = b"\x00\xff binary \xe4\xbd\xa0"

    responses = backend.upload_files([("out/a.bin", payload), ("/tmp/b.txt", b"b")])

    assert [r.error for r in responses] == [None, None]
    assert machines.fs.contents["/home/boxd/sessions/s1/out/a.bin"] == payload
    assert machines.fs.contents["/tmp/b.txt"] == b"b"


def test_upload_files_maps_errors_and_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(boxd_backend_module, "SANDBOX_UPLOAD_MAX_BYTES", 4)
    backend, machines = _backend()
    machines.fs.denied.add("/etc/x")

    responses = backend.upload_files([("/etc/x", b"x"), ("/tmp/big", b"12345")])

    assert [r.error for r in responses] == ["permission_denied", "file_too_large"]
    assert "/tmp/big" not in machines.fs.writes


def test_upload_files_rejects_oversized_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(boxd_backend_module, "SANDBOX_BATCH_FILES_LIMIT", 1)
    backend, machines = _backend()

    responses = backend.upload_files([("/tmp/a", b"a"), ("/tmp/b", b"b")])

    assert {r.error for r in responses} == {"too_many_files"}
    assert machines.fs.writes == []


def test_download_files_returns_exact_bytes_and_maps_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(boxd_backend_module, "SANDBOX_DOWNLOAD_MAX_BYTES", 8)
    backend, machines = _backend()
    machines.fs.contents["/home/boxd/a.bin"] = b"\x00\x01\xff"
    machines.fs.contents["/home/boxd/big"] = b"0123456789"
    machines.fs.dirs.add("/home/boxd/dir")

    responses = backend.download_files(["a.bin", "/home/boxd/missing", "big", "dir"])

    assert responses[0].content == b"\x00\x01\xff"
    assert responses[0].error is None
    assert [r.error for r in responses[1:]] == [
        "file_not_found",
        "file_too_large",
        "is_directory",
    ]
    assert "/home/boxd/big" not in machines.fs.reads


async def test_astream_file_yields_all_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    async def inline_io(func, *args, **kwargs):
        return func(*args)

    monkeypatch.setattr(boxd_backend_module, "run_long_blocking_io", inline_io)
    backend, machines = _backend()
    machines.fs.contents["/home/boxd/report.pdf"] = b"%PDF-1.7 binary"

    chunks = [chunk async for chunk in backend.astream_file("report.pdf")]

    assert b"".join(chunks) == b"%PDF-1.7 binary"
    assert len(chunks) > 1


# ── adapter: lifecycle ───────────────────────────────────────────────


def test_create_sandbox_is_always_isolated_and_waits_until_ready() -> None:
    machines = _FakeMachines()
    adapter = _adapter(machines, org="acme", region="fra", name_prefix="team-a")

    machine, work_dir = adapter.create_sandbox(user_id="user-1", envs={"SECRET": "x"})

    created = machines.created[0]
    assert created["isolated"] is True
    assert created["org"] == "acme"
    assert created["region"] == "fra"
    assert created["name"].startswith("team-a-")
    assert created["labels"]["app"] == "lambchat"
    assert created["labels"]["lambchat-user"] != "user-1"
    assert "env" not in created
    assert ("wait_until_ready", "machine-1") in machines.calls
    assert machine.machine_id == "machine-1"
    assert work_dir == BOXD_WORK_DIR


def test_create_sandbox_from_snapshot() -> None:
    machines = _FakeMachines()
    adapter = _adapter(machines, snapshot="lambchat-tools")

    adapter.create_sandbox(user_id="user-1")

    assert machines.created[0]["from_snapshot"] == "lambchat-tools"
    assert "org" not in machines.created[0]
    assert "region" not in machines.created[0]


def test_create_sandbox_refuses_persistent_volumes() -> None:
    adapter = _adapter(_FakeMachines())

    with pytest.raises(RuntimeError, match="persistent volumes"):
        adapter.create_sandbox(user_id="user-1", storage={"mount_path": "/workspace"})


def test_missing_api_key_is_a_clear_error() -> None:
    adapter = BoxdSandboxAdapter(api_key="")
    adapter._sync_from_settings = lambda: None  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="BOXD_API_KEY is required"):
        adapter.create_sandbox(user_id="user-1")


def test_get_sandbox_by_id_returns_none_when_gone() -> None:
    machines = _FakeMachines()
    adapter = _adapter(machines)

    assert adapter.get_sandbox("deleted-machine") is None


def test_get_sandbox_starts_a_stopped_machine() -> None:
    machines = _FakeMachines()
    machines.status["machine-9"] = "stopped"
    adapter = _adapter(machines)

    machine = adapter.get_sandbox("machine-9")

    assert machine is not None
    assert machine.machine_id == "machine-9"
    assert machines.calls == [("start", "machine-9"), ("wait_until_ready", "machine-9")]


@pytest.mark.parametrize("status", ["running", "suspended", "hibernated"])
def test_sleeping_machines_count_as_usable(status: str) -> None:
    machines = _FakeMachines()
    machines.status["machine-9"] = status
    adapter = _adapter(machines)

    machine = adapter.get_sandbox("machine-9")

    assert machine is not None
    assert adapter.sandbox_is_running(machine) is True
    assert machines.calls == []


def test_failed_machine_is_not_usable() -> None:
    machines = _FakeMachines()
    machines.status["machine-9"] = "failed"
    adapter = _adapter(machines)

    assert adapter.get_sandbox("machine-9") is None


def test_stop_hibernates_and_kill_deletes_by_id() -> None:
    machines = _FakeMachines()
    adapter = _adapter(machines)
    machine, _ = adapter.create_sandbox(user_id="user-1")

    adapter.stop_sandbox(machine)
    assert adapter.get_sandbox_info(machine) == {"sandbox_id": "machine-1", "state": "hibernated"}
    adapter.kill_sandbox(machine)

    assert ("hibernate", "machine-1") in machines.calls
    assert ("delete", "machine-1") in machines.calls
    assert adapter.sandbox_is_running(machine) is False
