"""boxd 沙箱后端

Runs LambChat's cloud workspace on a boxd machine (https://boxd.sh/?ref=LambChat):
a KVM microVM with a persistent disk that hibernates when idle and wakes on the
next call with its files and processes intact.

- Commands go through ``machines.exec`` under ``bash -c`` in the session work dir,
  with the user's sandbox environment variables sent on every call.
- File transfer uses the native ``machines.fs`` API: byte-exact, parents created,
  no shell round trip and no base64.
- ls / read / glob / edit keep the deepagents ``BaseSandbox`` defaults, which run
  on top of ``execute``.
- All SDK calls are synchronous and run on the long blocking-IO lane.
"""

from __future__ import annotations

import asyncio
import os
import shlex
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, TypeVar, cast

from deepagents.backends.sandbox import BaseSandbox

from src.infra.async_utils import run_long_blocking_io
from src.infra.backend.e2b_async import (
    SANDBOX_BATCH_FILES_LIMIT,
    SANDBOX_DOWNLOAD_MAX_BYTES,
    SANDBOX_UPLOAD_MAX_BYTES,
)
from src.infra.backend.protocol_compat import (
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
    GrepResult,
    classify_download_error,
    classify_upload_error,
    file_download_response,
    file_upload_response,
)
from src.infra.logging import get_logger
from src.infra.sandbox_grep import (
    build_grep_command,
    get_sandbox_grep_timeout,
    parse_grep_response,
)
from src.kernel.config import settings

if TYPE_CHECKING:
    from boxd import AsyncBoxd, Boxd

logger = get_logger(__name__)

_T = TypeVar("_T")

# Default per-command timeout (seconds) when neither the caller nor BOXD_TIMEOUT sets one.
_DEFAULT_TIMEOUT = 30 * 60
# Home of the machine's default user; session work dirs live below it.
BOXD_WORK_DIR = "/home/boxd"
# Extra seconds the async lane waits beyond the command timeout before giving up.
_ASYNC_TIMEOUT_GRACE = 30
# A streamed download fails when no chunk arrives for this long (seconds).
_STREAM_CHUNK_TIMEOUT = 60


@dataclass
class BoxdMachine:
    """A boxd machine addressed by id, with the client that reaches it.

    ``open_async`` builds an async client for streamed downloads; without it,
    downloads are read in one piece.
    """

    client: "Boxd"
    machine_id: str
    open_async: Callable[[], "AsyncBoxd"] | None = field(default=None, repr=False)


def _is_timeout_error(error: Exception) -> bool:
    if isinstance(error, TimeoutError):
        return True
    return "timed out" in str(error).lower()


class BoxdBackend(BaseSandbox):
    """deepagents sandbox backend on one boxd machine."""

    def __init__(
        self,
        machine: BoxdMachine,
        timeout: int | None = None,
        env_vars: dict[str, str] | None = None,
        work_dir: str | None = None,
    ):
        self._machine = machine
        self.env_vars = env_vars or {}
        self._work_dir = work_dir or BOXD_WORK_DIR
        self._timeout = (
            timeout
            or getattr(settings, "BOXD_TIMEOUT", 0)
            or int(os.environ.get("BOXD_TIMEOUT", _DEFAULT_TIMEOUT))
        )

    @property
    def id(self) -> str:
        return self._machine.machine_id

    @property
    def work_dir(self) -> str:
        return self._work_dir

    @property
    def machine(self) -> BoxdMachine:
        return self._machine

    # ── helpers ──────────────────────────────────────────────────────

    def _command_timeout(self, timeout: int | None) -> int:
        if timeout is not None and timeout > 0:
            return timeout
        return self._timeout

    def _resolve_path(self, path: str) -> str:
        if path == "/":
            return self.work_dir
        if path.startswith("/"):
            return path
        return f"{self.work_dir.rstrip('/')}/{path}"

    def _with_work_dir(self, command: str) -> str:
        if command.lstrip().startswith("cd "):
            return command
        quoted_work_dir = shlex.quote(self.work_dir)
        return f"mkdir -p {quoted_work_dir} && cd {quoted_work_dir} && {command}"

    def _start_stopped_machine(self) -> None:
        machines = self._machine.client.machines
        logger.info("[boxd] Starting stopped machine %s", self.id)
        machines.start(self.id)
        machines.wait_until_ready(self.id)

    def _machine_is_stopped(self, error: Exception) -> bool:
        """Whether ``error`` came from calling a stopped machine.

        Only then is it safe to start the machine and run the call again: a
        stopped machine never ran the command. File errors and other conflicts
        are raised as they are.
        """
        from boxd.errors import ConflictError, MachineAgentOutdatedError, MachineFilesystemError

        if not isinstance(error, ConflictError) or isinstance(
            error, (MachineFilesystemError, MachineAgentOutdatedError)
        ):
            return False
        try:
            status = self._machine.client.machines.get(self.id).status
        except Exception:
            return False
        return str(status).lower() == "stopped"

    def _call(self, fn: Callable[[], _T]) -> _T:
        """Run one SDK call. A stopped machine is started once and the call retried.

        A machine in standby or hibernation wakes on the call itself.
        """
        try:
            return fn()
        except Exception as error:
            if not self._machine_is_stopped(error):
                raise
            self._start_stopped_machine()
            return fn()

    # ── commands ─────────────────────────────────────────────────────

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        effective_timeout = self._command_timeout(timeout)
        shell_command = f"bash -c {shlex.quote(self._with_work_dir(command))}"
        env = dict(self.env_vars) if self.env_vars else None
        machines = self._machine.client.machines
        try:
            result = self._call(
                lambda: machines.exec(
                    self.id,
                    shell_command,
                    env=env,
                    timeout=effective_timeout,
                )
            )
        except Exception as e:
            if _is_timeout_error(e):
                logger.warning(
                    "[boxd] Command timed out after %ss: %s", effective_timeout, command[:100]
                )
                return ExecuteResponse(
                    output=f"Command timed out after {effective_timeout} seconds",
                    exit_code=-1,
                    truncated=False,
                )
            logger.error("[boxd] Command failed on %s: %s", self.id, e)
            return ExecuteResponse(output=f"Command failed: {e}", exit_code=-1, truncated=False)

        stdout = str(result.stdout or "")
        stderr = str(result.stderr or "")
        output = stdout
        if stderr:
            output = f"{output}\n{stderr}" if output else stderr
        return ExecuteResponse(output=output, exit_code=result.exit_code, truncated=False)

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        effective_timeout = self._command_timeout(timeout)
        try:
            return await run_long_blocking_io(
                lambda: self.execute(command, timeout=timeout),
                timeout=effective_timeout + _ASYNC_TIMEOUT_GRACE,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "[boxd] Client-side timeout after %ss: %s", effective_timeout, command[:100]
            )
            return ExecuteResponse(
                output=f"Command timed out after {effective_timeout} seconds",
                exit_code=-1,
                truncated=False,
            )

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
    ) -> GrepResult:
        """Search file contents with a shorter default timeout than generic execute()."""
        timeout = get_sandbox_grep_timeout(settings)
        result = self.execute(build_grep_command(pattern, path, glob), timeout=timeout)
        return self._grep_result(parse_grep_response(result, timeout), max_count)

    async def agrep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
    ) -> GrepResult:
        timeout = get_sandbox_grep_timeout(settings)
        result = await self.aexecute(build_grep_command(pattern, path, glob), timeout=timeout)
        return self._grep_result(parse_grep_response(result, timeout), max_count)

    @staticmethod
    def _grep_result(parsed: Any, max_count: int | None) -> GrepResult:
        if isinstance(parsed, str):
            return GrepResult(error=parsed)
        truncated = max_count is not None and len(parsed) > max_count
        matches = parsed[:max_count] if max_count is not None else parsed
        return GrepResult(matches=matches, truncated=truncated)

    # ── files ────────────────────────────────────────────────────────

    def _file_size(self, path: str) -> int | None:
        fs = self._machine.client.machines.fs
        entry = self._call(lambda: fs.stat(self.id, path))
        # target_type follows symlinks: a link to a directory is a directory.
        if (getattr(entry, "target_type", None) or getattr(entry, "type", "file")) == "directory":
            raise IsADirectoryError(path)
        size = getattr(entry, "size", None)
        return int(size) if size is not None else None

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        if len(files) > SANDBOX_BATCH_FILES_LIMIT:
            return [file_upload_response(path=path, error="too_many_files") for path, _ in files]

        fs = self._machine.client.machines.fs
        responses: list[FileUploadResponse] = []
        for path, content in files:
            resolved = self._resolve_path(path)
            if len(content) > SANDBOX_UPLOAD_MAX_BYTES:
                responses.append(file_upload_response(path=resolved, error="file_too_large"))
                continue
            try:
                self._call(partial(fs.write, self.id, resolved, content))
                responses.append(FileUploadResponse(path=resolved, error=None))
            except Exception as e:
                logger.error("[boxd] Upload %s failed: %s", resolved, e)
                responses.append(
                    file_upload_response(path=resolved, error=classify_upload_error(e))
                )
        return responses

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return await run_long_blocking_io(self.upload_files, files)

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        if len(paths) > SANDBOX_BATCH_FILES_LIMIT:
            return [
                file_download_response(path=path, content=None, error="too_many_files")
                for path in paths
            ]

        fs = self._machine.client.machines.fs
        responses: list[FileDownloadResponse] = []
        for path in paths:
            resolved = self._resolve_path(path)
            try:
                size = self._file_size(resolved)
                if size is not None and size > SANDBOX_DOWNLOAD_MAX_BYTES:
                    responses.append(
                        file_download_response(path=resolved, content=None, error="file_too_large")
                    )
                    continue
                content = self._call(partial(fs.read, self.id, resolved))
                responses.append(file_download_response(path=resolved, content=bytes(content)))
            except Exception as e:
                error = classify_download_error(e)
                if error != "file_not_found":
                    logger.error("[boxd] Download %s failed: %s", resolved, e)
                responses.append(file_download_response(path=resolved, content=None, error=error))
        return responses

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return await run_long_blocking_io(self.download_files, paths)

    async def astream_file(self, path: str) -> AsyncGenerator[bytes, None]:
        """Stream a file out of the machine in chunks (workspace preview downloads).

        Uses the async client, so a cancelled download closes its stream at once.
        """
        from src.infra.sandbox.file_stream import bounded_async_chunks

        resolved = self._resolve_path(path)
        size = await run_long_blocking_io(self._file_size, resolved)
        async with aclosing(bounded_async_chunks(self._aiter_file_bytes(resolved), size)) as stream:
            async for chunk in stream:
                yield chunk

    async def _aiter_file_bytes(self, path: str) -> AsyncGenerator[bytes, None]:
        open_async = self._machine.open_async
        if open_async is None:
            fs = self._machine.client.machines.fs
            data = await run_long_blocking_io(self._call, partial(fs.read, self.id, path))
            for start in range(0, len(data), 256 * 1024):
                yield bytes(data[start : start + 256 * 1024])
            return
        client = open_async()
        try:
            # read_stream is an async generator, so it can be closed early.
            chunks = cast(
                AsyncGenerator[bytes, None], client.machines.fs.read_stream(self.id, path)
            )
            async with aclosing(chunks):
                iterator = aiter(chunks)
                while True:
                    try:
                        chunk = await asyncio.wait_for(anext(iterator), _STREAM_CHUNK_TIMEOUT)
                    except StopAsyncIteration:
                        return
                    yield chunk
        finally:
            await client.close()
