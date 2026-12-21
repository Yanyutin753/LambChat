from __future__ import annotations

import base64
import json
import logging
import shlex
from types import SimpleNamespace

import pytest
from deepagents.backends import CompositeBackend
from deepagents.backends.protocol import ExecuteResponse, FileDownloadResponse, FileUploadResponse
from deepagents.backends.sandbox import BaseSandbox

from src.infra.backend.lazy_sandbox import LazySandboxBackend, SandboxInitializationError
from src.infra.tool import upload_url_tool


@pytest.fixture(autouse=True)
def owned_download_files(monkeypatch):
    from unittest.mock import AsyncMock

    from src.kernel.schemas.user import TokenPayload

    reader = TokenPayload(
        sub="user-1",
        username="reader",
        roles=["reader"],
        permissions=["file:read", "sandbox:execute"],
    )
    monkeypatch.setattr(
        "src.infra.auth.tool_authority.resolve_tool_user",
        AsyncMock(
            side_effect=lambda user_id: (
                reader.model_copy(update={"sub": user_id})
                if user_id in {"user-1", "owner"}
                else None
            )
        ),
    )

    async def authorize(url, *args, **kwargs):
        return url

    monkeypatch.setattr(
        "src.infra.upload.file_record.FileRecordStorage.find_by_key",
        AsyncMock(return_value={"uploaded_by": "user-1"}),
    )
    monkeypatch.setattr(upload_url_tool, "authorize_file_url", authorize)


def _download_script(command: str) -> str:
    payload = command.split("b64decode('", 1)[1].split("')", 1)[0]
    return base64.b64decode(payload).decode()


class _Runtime:
    def __init__(self, backend: object, base_url: str = "https://app.example.com") -> None:
        self.config = {
            "configurable": {
                "backend": backend,
                "base_url": base_url,
                "context": SimpleNamespace(user_id="user-1"),
                "session_id": "session",
            }
        }


class _RecordingSandbox(BaseSandbox):
    def __init__(self, *, work_dir: str) -> None:
        self.work_dir = work_dir
        self.commands: list[str] = []

    @property
    def id(self) -> str:
        return "sandbox-1"

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        del timeout
        self.commands.append(_download_script(command))
        return ExecuteResponse(output="LAMBCHAT_DOWNLOAD_OK 1", exit_code=0)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return [FileUploadResponse(path=path) for path, _content in files]

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return [FileDownloadResponse(path=path, content=b"") for path in paths]


class _Presenter:
    async def emit_sandbox_starting(self) -> None:
        return None

    async def emit_sandbox_ready(self, sandbox_id: str, work_dir: str) -> None:
        return None

    async def emit_sandbox_error(self, error: str) -> None:
        return None


class _Manager:
    def __init__(self, provider: BaseSandbox, *, actual_work_dir: str) -> None:
        self.provider = provider
        self.actual_work_dir = actual_work_dir
        self.calls: list[tuple[str, str]] = []

    async def get_or_create(self, *, session_id: str, user_id: str):
        self.calls.append((session_id, user_id))
        return CompositeBackend(default=self.provider, routes={}), self.actual_work_dir


class _BlockingOnlySpooledFile:
    def __init__(self, *args, **kwargs) -> None:
        self.data = bytearray()
        self.position = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return None

    def write(self, chunk: bytes) -> int:
        if not getattr(upload_url_tool, "_inside_fake_blocking_io", False):
            raise AssertionError("fallback spool writes must run in blocking IO executor")
        self.data.extend(chunk)
        self.position += len(chunk)
        return len(chunk)

    def seek(self, position: int) -> int:
        if not getattr(upload_url_tool, "_inside_fake_blocking_io", False):
            raise AssertionError("fallback spool seek must run in blocking IO executor")
        self.position = position
        return position

    def read(self) -> bytes:
        if not getattr(upload_url_tool, "_inside_fake_blocking_io", False):
            raise AssertionError("fallback spool read must run in blocking IO executor")
        return bytes(self.data)


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_offloads_invalid_path_result_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    async def fake_run_long_blocking_io(func, *args, **kwargs):
        calls.append(func)
        return func(*args, **kwargs)

    monkeypatch.setattr(upload_url_tool, "run_long_blocking_io", fake_run_long_blocking_io)

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="https://files.example.com/input.txt",
            file_path="relative/input.txt",
            runtime=_Runtime(object()),
        )
    )

    assert result["success"] is False
    assert "absolute path" in result["error"]
    assert json.dumps in calls


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_resolves_lazy_public_path_before_download() -> None:
    actual_work_dir = "/remote/session-1"
    provider = _RecordingSandbox(work_dir=actual_work_dir)
    manager = _Manager(provider, actual_work_dir=actual_work_dir)
    lazy = LazySandboxBackend(
        session_id="session-1",
        user_id="user-1",
        presenter=_Presenter(),
        manager_factory=lambda: manager,
    )
    runtime_backend = CompositeBackend(default=lazy, routes={})
    public_path = "/workspace/session-1/input.txt"

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="https://files.example.com/input.txt",
            file_path=public_path,
            runtime=_Runtime(runtime_backend),
        )
    )

    assert result == {"success": True, "path": public_path, "source": "sandbox"}
    assert manager.calls == [("session-1", "user-1")]
    assert len(provider.commands) == 1
    assert f"{actual_work_dir}/input.txt" in provider.commands[0]
    assert public_path not in provider.commands[0]


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_uses_direct_backend_async_path_resolver() -> None:
    class _ResolvingBackend(_RecordingSandbox):
        async def aresolve_path(self, path: str) -> str:
            assert path == "/workspace/session-1/input.txt"
            return "/remote/session-1/input.txt"

    backend = _ResolvingBackend(work_dir="/remote/session-1")
    public_path = "/workspace/session-1/input.txt"

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="https://files.example.com/input.txt",
            file_path=public_path,
            runtime=_Runtime(backend),
        )
    )

    assert result == {"success": True, "path": public_path, "source": "sandbox"}
    assert len(backend.commands) == 1
    assert "/remote/session-1/input.txt" in backend.commands[0]
    assert public_path not in backend.commands[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["resolver", "execution"])
async def test_upload_url_to_sandbox_propagates_sandbox_initialization_error(
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    class _InitializationFailingBackend:
        async def aresolve_path(self, path: str) -> str:
            if failure_stage == "resolver":
                raise SandboxInitializationError()
            return path

        async def aexecute(self, command: str) -> ExecuteResponse:
            del command
            raise SandboxInitializationError()

        async def aupload_files(self, files):
            raise AssertionError("initialization failures must not use API-side fallback")

    class _FailHttpClient:
        async def __aenter__(self):
            raise AssertionError("initialization failures must not use HTTP fallback")

        async def __aexit__(self, exc_type, exc, tb):
            return None

    monkeypatch.setattr(
        upload_url_tool.httpx,
        "AsyncClient",
        lambda **_kwargs: _FailHttpClient(),
    )

    with pytest.raises(SandboxInitializationError) as exc_info:
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="https://files.example.com/input.txt",
            file_path="/workspace/input.txt",
            runtime=_Runtime(_InitializationFailingBackend()),
        )

    assert str(exc_info.value) == SandboxInitializationError.PUBLIC_MESSAGE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_kind", "expected_category"),
    [("nonzero_exit", "exit_code=17"), ("exception", "execution_error")],
)
async def test_upload_url_to_sandbox_redacts_provider_path_from_failure_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_kind: str,
    expected_category: str,
) -> None:
    actual_path = "/remote/session-1/input.txt"
    public_path = "/workspace/session-1/input.txt"

    class _FailingSandbox(_RecordingSandbox):
        def __init__(self) -> None:
            super().__init__(work_dir="/remote/session-1")
            self.uploaded: list[tuple[str, bytes]] = []

        async def aresolve_path(self, path: str) -> str:
            return actual_path

        async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
            del command, timeout
            if failure_kind == "exception":
                raise RuntimeError(f"provider failed at {actual_path}")
            return ExecuteResponse(output=f"could not write {actual_path}", exit_code=17)

        async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
            self.uploaded.extend(files)
            return [FileUploadResponse(path=path) for path, _content in files]

    class _FakeResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield b"fallback"

    class _FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def stream(self, method: str, request_url: str):
            return _FakeResponse()

    monkeypatch.setattr(upload_url_tool.httpx, "AsyncClient", lambda **_kwargs: _FakeHttpClient())
    backend = _FailingSandbox()

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="https://files.example.com/input.txt",
            file_path=public_path,
            runtime=_Runtime(backend),
        )
    )

    assert result == {"success": True, "path": public_path, "size": 8}
    assert backend.uploaded == [(public_path, b"fallback")]
    assert expected_category in caplog.text
    assert actual_path not in caplog.text


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_redacts_provider_path_from_success_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    actual_path = "/remote/session-1/input.txt"
    public_path = "/workspace/session-1/input.txt"
    signed_url = "https://files.example.com/input.txt?token=secret-credential"

    class _SuccessfulSandbox(_RecordingSandbox):
        async def aresolve_path(self, path: str) -> str:
            return actual_path

        async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
            del command, timeout
            return ExecuteResponse(
                output=f"downloaded to {actual_path}\nLAMBCHAT_DOWNLOAD_OK 1", exit_code=0
            )

    caplog.set_level(logging.INFO)

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url=signed_url,
            file_path=public_path,
            runtime=_Runtime(_SuccessfulSandbox(work_dir="/remote/session-1")),
        )
    )

    assert result == {"success": True, "path": public_path, "source": "sandbox"}
    assert "sandbox_download_succeeded" in caplog.text
    for private_detail in (signed_url, public_path, actual_path, "secret-credential"):
        assert private_detail not in caplog.text


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_prefers_sandbox_side_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    class _FakeBackend:
        def __init__(self) -> None:
            self.commands: list[str] = []

        async def aexecute(self, command: str):
            self.commands.append(_download_script(command))
            return SimpleNamespace(exit_code=0, output="LAMBCHAT_DOWNLOAD_OK 1")

        async def aupload_files(self, files):
            raise AssertionError("sandbox-capable backends should download inside the sandbox")

    class _FailHttpClient:
        async def __aenter__(self):
            raise AssertionError("API process should not stream when sandbox can fetch URL")

    async def fake_run_long_blocking_io(func, *args, **kwargs):
        calls.append(func)
        return func(*args, **kwargs)

    monkeypatch.setattr(upload_url_tool, "run_long_blocking_io", fake_run_long_blocking_io)
    monkeypatch.setattr(
        upload_url_tool.httpx,
        "AsyncClient",
        lambda **_kwargs: _FailHttpClient(),
    )

    backend = _FakeBackend()
    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="/api/upload/file/input.txt",
            file_path="/workspace/input.txt",
            runtime=_Runtime(backend),
        )
    )

    assert result == {"success": True, "path": "/workspace/input.txt", "source": "sandbox"}
    assert len(backend.commands) == 1
    assert "https://app.example.com/api/upload/file/input.txt" in backend.commands[0]
    assert "/workspace/input.txt" in backend.commands[0]
    assert json.dumps in calls


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_wraps_sync_execute_in_blocking_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    class _FakeBackend:
        def execute(self, command: str):
            calls.append(("execute", command))
            return SimpleNamespace(exit_code=0, output="LAMBCHAT_DOWNLOAD_OK 1")

        async def aupload_files(self, files):
            raise AssertionError("sandbox-capable backends should download inside the sandbox")

    async def fake_run_long_blocking_io(func, *args, **kwargs):
        del kwargs
        calls.append(("run_long_blocking_io", ""))
        return func(*args)

    monkeypatch.setattr(upload_url_tool, "run_long_blocking_io", fake_run_long_blocking_io)

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="https://files.example.com/input.txt",
            file_path="/workspace/input.txt",
            runtime=_Runtime(_FakeBackend()),
        )
    )

    assert result == {"success": True, "path": "/workspace/input.txt", "source": "sandbox"}
    assert calls[0][0] == "run_long_blocking_io"
    assert calls[1][0] == "execute"


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_streams_download(monkeypatch: pytest.MonkeyPatch) -> None:
    uploaded: list[tuple[str, bytes]] = []

    class _FakeBackend:
        async def aupload_files(self, files):
            uploaded.extend(files)
            return [SimpleNamespace(error=None)]

    class _FakeResponse:
        @property
        def content(self):
            raise AssertionError("upload_url_to_sandbox should stream downloads")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield b"hello "
            yield b"world"

    class _FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def stream(self, method: str, request_url: str):
            assert method == "GET"
            assert request_url == "https://app.example.com/api/upload/file/input.txt"
            return _FakeResponse()

    monkeypatch.setattr(
        upload_url_tool.httpx,
        "AsyncClient",
        lambda **_kwargs: _FakeHttpClient(),
    )

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="/api/upload/file/input.txt",
            file_path="/workspace/input.txt",
            runtime=_Runtime(_FakeBackend()),
        )
    )

    assert result == {"success": True, "path": "/workspace/input.txt", "size": 11}
    assert uploaded == [("/workspace/input.txt", b"hello world")]


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_redacts_http_download_failure_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    signed_url = "https://files.example.com/input.txt?token=secret-credential"
    public_path = "/workspace/private/input.txt"

    class _FakeBackend:
        async def aupload_files(self, files):
            raise AssertionError("failed downloads should not upload")

    class _FailingResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            request = upload_url_tool.httpx.Request("GET", signed_url)
            response = upload_url_tool.httpx.Response(403, request=request)
            raise upload_url_tool.httpx.HTTPStatusError(
                f"request for {signed_url} was forbidden",
                request=request,
                response=response,
            )

    class _FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def stream(self, method: str, request_url: str):
            return _FailingResponse()

    monkeypatch.setattr(upload_url_tool.httpx, "AsyncClient", lambda **_kwargs: _FakeHttpClient())

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url=signed_url,
            file_path=public_path,
            runtime=_Runtime(_FakeBackend()),
        )
    )

    assert result == {"success": False, "error": "Download failed: HTTP 403"}
    assert "download_failed category=http_status status_code=403" in caplog.text
    for private_detail in (signed_url, public_path, "secret-credential"):
        assert private_detail not in caplog.text


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_redacts_generic_download_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    signed_url = "https://files.example.com/input.txt?token=secret-credential"
    public_path = "/workspace/private/input.txt"

    class _FakeBackend:
        async def aupload_files(self, files):
            raise AssertionError("failed downloads should not upload")

    class _FailHttpClient:
        async def __aenter__(self):
            raise RuntimeError(f"download failed for {signed_url}")

        async def __aexit__(self, exc_type, exc, tb):
            return None

    monkeypatch.setattr(upload_url_tool.httpx, "AsyncClient", lambda **_kwargs: _FailHttpClient())

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url=signed_url,
            file_path=public_path,
            runtime=_Runtime(_FakeBackend()),
        )
    )

    assert result == {"success": False, "error": "Download failed; please retry later"}
    assert "download_failed category=RuntimeError" in caplog.text
    captured_output = json.dumps(result)
    for private_detail in (signed_url, public_path, "secret-credential"):
        assert private_detail not in caplog.text
        assert private_detail not in captured_output


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_logs_only_size_after_fallback_upload(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    signed_url = "https://files.example.com/input.txt?token=secret-credential"
    public_path = "/workspace/private/input.txt"

    class _FakeBackend:
        async def aupload_files(self, files):
            return [SimpleNamespace(error=None)]

    class _FakeResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield b"content"

    class _FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def stream(self, method: str, request_url: str):
            return _FakeResponse()

    monkeypatch.setattr(upload_url_tool.httpx, "AsyncClient", lambda **_kwargs: _FakeHttpClient())
    caplog.set_level(logging.INFO)

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url=signed_url,
            file_path=public_path,
            runtime=_Runtime(_FakeBackend()),
        )
    )

    assert result == {"success": True, "path": public_path, "size": 7}
    assert "upload_succeeded size_bytes=7" in caplog.text
    for private_detail in (signed_url, public_path, "secret-credential"):
        assert private_detail not in caplog.text


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_redacts_upload_result_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    signed_url = "https://files.example.com/input.txt?token=secret-credential"
    public_path = "/workspace/private/input.txt"
    actual_path = "/remote/private/input.txt"

    class _FakeBackend:
        async def aupload_files(self, files):
            return [SimpleNamespace(error=f"provider rejected {actual_path}")]

    class _FakeResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield b"content"

    class _FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def stream(self, method: str, request_url: str):
            return _FakeResponse()

    monkeypatch.setattr(upload_url_tool.httpx, "AsyncClient", lambda **_kwargs: _FakeHttpClient())

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url=signed_url,
            file_path=public_path,
            runtime=_Runtime(_FakeBackend()),
        )
    )

    assert result == {"success": False, "error": "Upload failed; please retry later"}
    captured_output = json.dumps(result)
    for private_detail in (signed_url, public_path, actual_path, "secret-credential"):
        assert private_detail not in caplog.text
        assert private_detail not in captured_output


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_redacts_fallback_upload_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    signed_url = "https://files.example.com/input.txt?token=secret-credential"
    public_path = "/workspace/private/input.txt"
    actual_path = "/remote/private/input.txt"

    class _FakeBackend:
        async def aupload_files(self, files):
            raise RuntimeError(f"provider rejected {actual_path}")

    class _FakeResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield b"content"

    class _FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def stream(self, method: str, request_url: str):
            return _FakeResponse()

    monkeypatch.setattr(upload_url_tool.httpx, "AsyncClient", lambda **_kwargs: _FakeHttpClient())

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url=signed_url,
            file_path=public_path,
            runtime=_Runtime(_FakeBackend()),
        )
    )

    assert result == {"success": False, "error": "Upload failed; please retry later"}
    assert "upload_failed category=RuntimeError" in caplog.text
    captured_output = json.dumps(result)
    for private_detail in (signed_url, public_path, actual_path, "secret-credential"):
        assert private_detail not in caplog.text
        assert private_detail not in captured_output


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_offloads_api_fallback_spool_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    uploaded: list[tuple[str, bytes]] = []

    class _FakeBackend:
        async def aupload_files(self, files):
            uploaded.extend(files)
            return [SimpleNamespace(error=None)]

    class _FakeResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield b"hello "
            yield b"world"

    class _FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def stream(self, method: str, request_url: str):
            return _FakeResponse()

    async def fake_run_long_blocking_io(func, *args, **kwargs):
        calls.append(func.__name__)
        monkeypatch.setattr(upload_url_tool, "_inside_fake_blocking_io", True, raising=False)
        try:
            return func(*args, **kwargs)
        finally:
            monkeypatch.setattr(upload_url_tool, "_inside_fake_blocking_io", False, raising=False)

    monkeypatch.setattr(upload_url_tool, "SpooledTemporaryFile", _BlockingOnlySpooledFile)
    monkeypatch.setattr(upload_url_tool, "run_long_blocking_io", fake_run_long_blocking_io)
    monkeypatch.setattr(upload_url_tool, "_inside_fake_blocking_io", False, raising=False)
    monkeypatch.setattr(
        upload_url_tool.httpx,
        "AsyncClient",
        lambda **_kwargs: _FakeHttpClient(),
    )

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="https://files.example.com/input.txt",
            file_path="/workspace/input.txt",
            runtime=_Runtime(_FakeBackend()),
        )
    )

    assert result == {"success": True, "path": "/workspace/input.txt", "size": 11}
    assert uploaded == [("/workspace/input.txt", b"hello world")]
    assert calls == ["write", "write", "seek", "read", "dumps"]


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_stops_streaming_when_size_limit_exceeded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeBackend:
        async def aupload_files(self, files):
            raise AssertionError("oversized downloads should not upload")

    class _FakeResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield b"x" * (upload_url_tool._MAX_FILE_SIZE + 1)

    class _FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def stream(self, method: str, request_url: str):
            return _FakeResponse()

    monkeypatch.setattr(
        upload_url_tool.httpx,
        "AsyncClient",
        lambda **_kwargs: _FakeHttpClient(),
    )

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="https://files.example.com/huge.bin",
            file_path="/workspace/huge.bin",
            runtime=_Runtime(_FakeBackend()),
        )
    )

    assert result["success"] is False
    assert "File too large" in result["error"]


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_rejects_large_bytes_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeBackend:
        async def aupload_files(self, files):
            raise AssertionError("large fallback downloads should not be uploaded as bytes")

    class _FakeResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield b"x" * (upload_url_tool._FALLBACK_UPLOAD_MAX_BYTES + 1)

    class _FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def stream(self, method: str, request_url: str):
            return _FakeResponse()

    monkeypatch.setattr(
        upload_url_tool.httpx,
        "AsyncClient",
        lambda **_kwargs: _FakeHttpClient(),
    )

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="https://files.example.com/large.bin",
            file_path="/workspace/large.bin",
            runtime=_Runtime(_FakeBackend()),
        )
    )

    assert result["success"] is False
    assert "sandbox-side download" in result["error"]


# ---------------------------------------------------------------------------
# 存储直链解析：自己的代理 URL → 对象存储预签名直链
# ---------------------------------------------------------------------------


class _FakeStorageService:
    def __init__(
        self,
        *,
        is_local: bool = False,
        presigned_url: str = "https://bucket.storage.example.com/signed?X=1",
        error: Exception | None = None,
    ) -> None:
        self._is_local = is_local
        self.presigned_url = presigned_url
        self.error = error
        self.presign_calls: list[tuple[str, int]] = []

    @property
    def is_local(self) -> bool:
        return self._is_local

    async def get_presigned_url(self, key: str, expires: int) -> str:
        self.presign_calls.append((key, expires))
        if self.error is not None:
            raise self.error
        return self.presigned_url


def _patch_storage(monkeypatch: pytest.MonkeyPatch, storage: _FakeStorageService) -> None:
    async def fake_get_or_init_storage():
        return storage

    monkeypatch.setattr(
        "src.infra.storage.s3.service.get_or_init_storage", fake_get_or_init_storage
    )


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_resolves_own_proxy_url_to_storage_direct_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorageService()
    _patch_storage(monkeypatch, storage)

    class _FakeBackend:
        def __init__(self) -> None:
            self.commands: list[str] = []

        async def aexecute(self, command: str):
            self.commands.append(_download_script(command))
            return SimpleNamespace(exit_code=0, output="LAMBCHAT_DOWNLOAD_OK 1")

        async def aupload_files(self, files):
            raise AssertionError("sandbox-capable backends should download inside the sandbox")

    backend = _FakeBackend()
    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="/api/upload/file/document/user-1/report.docx",
            file_path="/workspace/report.docx",
            runtime=_Runtime(backend),
        )
    )

    assert result == {"success": True, "path": "/workspace/report.docx", "source": "sandbox"}
    # 沙箱命令拿到的是存储直链，不再是绕 API 的代理 URL
    assert storage.presigned_url in backend.commands[0]
    assert "https://app.example.com/api/upload/file/" not in backend.commands[0]
    assert storage.presign_calls == [("document/user-1/report.docx", 3600)]


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_keeps_proxy_url_for_local_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorageService(is_local=True)
    _patch_storage(monkeypatch, storage)

    class _FakeBackend:
        def __init__(self) -> None:
            self.commands: list[str] = []

        async def aexecute(self, command: str):
            self.commands.append(_download_script(command))
            return SimpleNamespace(exit_code=0, output="LAMBCHAT_DOWNLOAD_OK 1")

    backend = _FakeBackend()
    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="/api/upload/file/document/user-1/report.docx",
            file_path="/workspace/report.docx",
            runtime=_Runtime(backend),
        )
    )

    assert result["success"] is True
    assert (
        "https://app.example.com/api/upload/file/document/user-1/report.docx" in backend.commands[0]
    )
    assert storage.presign_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        # 外部域名的同形路径不动（可能是第三方文件）
        "https://evil.example.com/api/upload/file/document/user-1/report.docx",
        # 带查询参数的代理 URL 不动（thumb/cover 等变体语义不同）
        "https://app.example.com/api/upload/file/document/user-1/report.docx?thumb=1",
        # 其他本服务路径不动
        "https://app.example.com/api/upload/signed/document/user-1/report.docx",
    ],
)
async def test_upload_url_to_sandbox_leaves_non_plain_proxy_urls_alone(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    storage = _FakeStorageService()
    _patch_storage(monkeypatch, storage)

    class _FakeBackend:
        def __init__(self) -> None:
            self.commands: list[str] = []

        async def aexecute(self, command: str):
            self.commands.append(_download_script(command))
            return SimpleNamespace(exit_code=0, output="LAMBCHAT_DOWNLOAD_OK 1")

    backend = _FakeBackend()
    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url=url,
            file_path="/workspace/report.docx",
            runtime=_Runtime(backend),
        )
    )

    assert result["success"] is True
    assert url in backend.commands[0]
    assert storage.presigned_url not in backend.commands[0]


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_presign_failure_falls_back_to_proxy_url(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    storage = _FakeStorageService(error=RuntimeError("signing backend unavailable"))
    _patch_storage(monkeypatch, storage)

    class _FakeBackend:
        def __init__(self) -> None:
            self.commands: list[str] = []

        async def aexecute(self, command: str):
            self.commands.append(_download_script(command))
            return SimpleNamespace(exit_code=0, output="LAMBCHAT_DOWNLOAD_OK 1")

    backend = _FakeBackend()
    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="/api/upload/file/document/user-1/report.docx",
            file_path="/workspace/report.docx",
            runtime=_Runtime(backend),
        )
    )

    assert result["success"] is True
    assert (
        "https://app.example.com/api/upload/file/document/user-1/report.docx" in backend.commands[0]
    )


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_api_fallback_uses_resolved_direct_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorageService()
    _patch_storage(monkeypatch, storage)

    class _NoExecBackend:
        async def aupload_files(self, files):
            return [SimpleNamespace(error=None)]

    requested_urls: list[str] = []

    class _FakeResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield b"content"

    class _FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def stream(self, method: str, request_url: str):
            requested_urls.append(request_url)
            return _FakeResponse()

    monkeypatch.setattr(
        upload_url_tool.httpx,
        "AsyncClient",
        lambda **_kwargs: _FakeHttpClient(),
    )

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="/api/upload/file/document/user-1/report.docx",
            file_path="/workspace/report.docx",
            runtime=_Runtime(_NoExecBackend()),
        )
    )

    assert result == {"success": True, "path": "/workspace/report.docx", "size": 7}
    # API 侧回退下载也直连存储，不绕代理重定向
    assert requested_urls == [storage.presigned_url]


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_presigned_403_retries_with_original_url(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """预签名直链 403（过期/签名拒绝）时回落原代理 URL 重试——加速路径永不更差。"""
    storage = _FakeStorageService()
    _patch_storage(monkeypatch, storage)
    original_url = "https://app.example.com/api/upload/file/document/user-1/report.docx"

    class _NoExecBackend:
        async def aupload_files(self, files):
            return [SimpleNamespace(error=None)]

    requested_urls: list[str] = []

    class _ForbiddenResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            request = upload_url_tool.httpx.Request("GET", storage.presigned_url)
            response = upload_url_tool.httpx.Response(403, request=request)
            raise upload_url_tool.httpx.HTTPStatusError(
                "forbidden", request=request, response=response
            )

    class _OkResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield b"content"

    class _FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def stream(self, method: str, request_url: str):
            requested_urls.append(request_url)
            if request_url == storage.presigned_url:
                return _ForbiddenResponse()
            return _OkResponse()

    monkeypatch.setattr(
        upload_url_tool.httpx,
        "AsyncClient",
        lambda **_kwargs: _FakeHttpClient(),
    )
    caplog.set_level(logging.INFO)

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="/api/upload/file/document/user-1/report.docx",
            file_path="/workspace/report.docx",
            runtime=_Runtime(_NoExecBackend()),
        )
    )

    assert result == {"success": True, "path": "/workspace/report.docx", "size": 7}
    assert requested_urls == [storage.presigned_url, original_url]
    assert "presigned_url_403_retry_original=True" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output", "expected_category"),
    [
        (
            "Traceback (most recent call last):\n  urllib.error.HTTPError: "
            "HTTP Error 403: Forbidden\n",
            "http_403",
        ),
        ("urllib.error.URLError: <urlopen error No address associated with hostname>", "dns"),
        ("urllib.error.URLError: <urlopen error timed out>", "timeout"),
        ("Traceback (most recent call last):\n  RuntimeError: boom", "python_exception"),
        ("", "unknown"),
    ],
)
async def test_upload_url_to_sandbox_failure_log_carries_error_category(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    output: str,
    expected_category: str,
) -> None:
    secret_url = "https://app.example.com/api/upload/file/document/user-1/secret.docx"

    class _FailingBackend:
        async def aexecute(self, command: str):
            del command
            return SimpleNamespace(exit_code=1, output=output)

        async def aupload_files(self, files):
            return [SimpleNamespace(error=None)]

    class _FakeResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield b"content"

    class _FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def stream(self, method: str, request_url: str):
            del method, request_url
            return _FakeResponse()

    monkeypatch.setattr(
        upload_url_tool.httpx,
        "AsyncClient",
        lambda **_kwargs: _FakeHttpClient(),
    )

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url=secret_url,
            file_path="/workspace/secret.docx",
            runtime=_Runtime(_FailingBackend()),
        )
    )

    assert result["success"] is True
    assert f"Sandbox download failed (exit_code=1 category={expected_category})" in caplog.text
    # 原始输出（含 URL/路径）不进日志
    assert secret_url not in caplog.text
    assert "secret.docx" not in caplog.text


def test_sandbox_download_command_is_a_single_windows_safe_python_argument() -> None:
    import base64

    command = upload_url_tool._sandbox_download_command(
        'https://example.com/a?token=%25&x="quoted"', "/workspace/中文 image.jpg"
    )
    assert "\n" not in command
    assert "%" not in command
    assert command.startswith('python3 -c "')
    assert command.endswith('"')
    argv = shlex.split(command)
    assert len(argv) == 3
    payload = argv[2].split("b64decode('", 1)[1].split("')", 1)[0]
    script = base64.b64decode(payload).decode()
    compile(script, "download", "exec")
    assert "中文 image.jpg" in script
    assert "token=%25" in script


@pytest.mark.parametrize("authorized", [False, True])
async def test_private_capture_download_uses_owned_bytes_not_bearer_url(monkeypatch, authorized):
    from unittest.mock import AsyncMock

    from src.infra.upload.file_record import FileRecordStorage
    from src.kernel.errors import AppError, ErrorCode

    payload = b"private screenshot"

    class Storage(_FakeStorageService):
        async def download_stream(self, key):
            yield payload

    storage = Storage()
    _patch_storage(monkeypatch, storage)
    access = AsyncMock(return_value={})
    if not authorized:
        access.side_effect = AppError(ErrorCode.FILE_NOT_FOUND)
    monkeypatch.setattr(FileRecordStorage, "require_private_access", access)
    backend = SimpleNamespace(
        aupload_files=AsyncMock(return_value=[FileUploadResponse(path="/workspace/shot.jpg")])
    )
    runtime = _Runtime(backend)
    runtime.config["configurable"]["context"] = SimpleNamespace(user_id="owner")
    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="/api/upload/file/cua_screenshots/owner/session/a.jpg",
            file_path="/workspace/shot.jpg",
            runtime=runtime,
        )
    )
    assert result["success"] is authorized
    assert storage.presign_calls == []
    if authorized:
        backend.aupload_files.assert_awaited_once_with([("/workspace/shot.jpg", payload)])
    else:
        backend.aupload_files.assert_not_awaited()


async def test_zero_exit_without_download_receipt_is_not_success():
    class Backend:
        async def aexecute(self, command):
            return ExecuteResponse(output="", exit_code=0)

    ok, _ = await upload_url_tool._execute_sandbox_download(
        Backend(), "https://example.com/image.jpg", "/workspace/image.jpg"
    )
    assert ok is False


@pytest.mark.parametrize(
    "public_path, native_path",
    [
        ("/workspace/session-1/image.jpg", "image.jpg"),
        ("/workspace/.shared/image.jpg", "../.shared/image.jpg"),
    ],
)
async def test_local_alias_is_resolved_before_encoding_download_script(public_path, native_path):
    from src.infra.backend.local import WorkspaceAliasBackend

    class Local(WorkspaceAliasBackend):
        async def aexecute(self, command, **kwargs):
            self.download_script = _download_script(command)
            return ExecuteResponse(output="LAMBCHAT_DOWNLOAD_OK 1", exit_code=0)

    provider = Local(user_id="u", session_id="session-1", platform_hint="win32")
    local = CompositeBackend(default=provider, routes={})
    ok, _ = await upload_url_tool._execute_sandbox_download(
        local, "https://example.com/image.jpg", public_path
    )
    assert ok
    assert f"file_path = {native_path!r}" in provider.download_script
    assert public_path not in provider.download_script


def test_shared_download_uses_daemon_shared_root_from_selected_directory(tmp_path, monkeypatch):
    import io
    import urllib.request

    selected = tmp_path / "selected" / "project"
    selected.mkdir(parents=True)
    shared = tmp_path / "daemon" / ".shared"
    monkeypatch.chdir(selected)
    monkeypatch.setenv("LAMBCHAT_SHARED", str(shared))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(b"image"))
    script = _download_script(
        upload_url_tool._sandbox_download_command("https://example.com/a", "../.shared/image.jpg")
    )
    exec(compile(script, "download", "exec"), {})
    assert (shared / "image.jpg").read_bytes() == b"image"
    assert not (selected.parent / ".shared").exists()


def test_classify_download_failure_recognizes_sandbox_timeout() -> None:
    assert upload_url_tool._classify_download_failure("timeout: exceeded 120s") == "timeout"
    assert (
        upload_url_tool._classify_download_failure("TimeoutError: Download timed out") == "timeout"
    )


def test_sandbox_download_command_sets_user_agent_and_enforces_timeout(
    tmp_path, monkeypatch
) -> None:
    import io
    import urllib.request

    captured: dict[str, object] = {}

    def fake_urlopen(req, timeout=None):
        captured["req"] = req
        captured["timeout"] = timeout
        return io.BytesIO(b"ok")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    target = tmp_path / "out.bin"
    script = _download_script(
        upload_url_tool._sandbox_download_command(
            "https://example.com/a.bin", str(target), timeout=20
        )
    )
    exec(compile(script, "download", "exec"), {})
    assert target.read_bytes() == b"ok"
    assert isinstance(captured["req"], urllib.request.Request)
    assert captured["req"].get_header("User-agent")
    assert captured["timeout"] == 15


@pytest.mark.asyncio
async def test_upload_url_to_sandbox_passes_bounded_timeout_to_aexecute() -> None:
    timeouts: list[int | None] = []

    class _TimeoutRecordingBackend:
        async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
            timeouts.append(timeout)
            return ExecuteResponse(output="LAMBCHAT_DOWNLOAD_OK 1", exit_code=0)

    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="https://files.example.com/external.png",
            file_path="/workspace/s1/external.png",
            runtime=_Runtime(_TimeoutRecordingBackend()),
        )
    )

    assert result["success"] is True
    assert len(timeouts) == 1
    assert timeouts[0] is not None and timeouts[0] <= 35


@pytest.mark.parametrize("size", [2177437, 2528179])
async def test_local_generated_image_uses_authenticated_daemon_stream(monkeypatch, size):
    from unittest.mock import AsyncMock

    from src.infra.backend import _local_transfer
    from src.infra.backend.local import WorkspaceAliasBackend
    from src.infra.storage.s3 import service

    backend = WorkspaceAliasBackend(user_id="user-1", session_id="session", machine_id="pc")
    stream = AsyncMock()
    monkeypatch.setattr(_local_transfer, "dispatch_local_stream_upload", stream)
    monkeypatch.setattr(backend, "aexecute", AsyncMock(side_effect=AssertionError))
    key = "generated-images/user-1/session/art.png"

    async def download(requested):
        assert requested == key
        yield b"a" * 1048576
        yield b"b" * (size - 1048576)

    storage = SimpleNamespace(download_stream=download)
    monkeypatch.setattr(service, "get_or_init_storage", AsyncMock(return_value=storage))
    authorize = AsyncMock()
    monkeypatch.setattr(upload_url_tool, "require_file_access", authorize)
    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="/api/upload/file/" + key,
            file_path="/workspace/.shared/art.png",
            runtime=_Runtime(CompositeBackend(default=backend, routes={})),
        )
    )
    assert result["success"], result
    authorize.assert_awaited_once_with(key, "user-1", session_id="session")
    backend.aexecute.assert_not_awaited()
    stream.assert_awaited_once()
    user, payload, data = stream.await_args.args
    assert user == "user-1" and stream.await_args.kwargs["machine_id"] == "pc"
    assert payload["cwd"] == "/workspace/.shared" and payload["path"] == "art.png"
    assert data == b"a" * 1048576 + b"b" * (size - 1048576)


async def test_local_unowned_generated_image_never_reaches_storage_or_daemon(monkeypatch):
    from unittest.mock import AsyncMock

    from src.infra.backend.local import WorkspaceAliasBackend
    from src.infra.storage.s3 import service

    backend = WorkspaceAliasBackend(user_id="user-1", session_id="session")
    storage = AsyncMock()
    monkeypatch.setattr(service, "get_or_init_storage", storage)
    monkeypatch.setattr(
        "src.infra.upload.file_record.FileRecordStorage.find_by_key", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "src.infra.upload.access._owns_generated_file", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(backend, "aupload_files", AsyncMock())
    result = json.loads(
        await upload_url_tool.upload_url_to_sandbox.coroutine(
            url="/api/upload/file/generated-images/another-user/session/art.png",
            file_path="/workspace/.shared/art.png",
            runtime=_Runtime(backend),
        )
    )
    assert result == {"success": False, "error": "File unavailable"}
    storage.assert_not_awaited()
    backend.aupload_files.assert_not_awaited()
