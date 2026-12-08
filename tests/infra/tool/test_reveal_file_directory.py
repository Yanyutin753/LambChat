from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from src.infra.tool import reveal_file_tool


class _SandboxBackend:
    pass


@pytest.mark.asyncio
async def test_reveal_file_returns_directory_hint_for_sandbox_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """reveal_file on a sandbox directory returns path_is_directory + a hint
    to use reveal_project, not the generic file_not_found (issue #196)."""

    async def _no_content(backend, file_path):
        return None

    async def _probe_is_directory(backend, file_path):
        return "is_directory"

    async def _no_size(backend, file_path):
        return None

    async def _fake_storage():
        return SimpleNamespace()

    monkeypatch.setattr(reveal_file_tool, "_is_remote_url", lambda _p: False)
    monkeypatch.setattr(reveal_file_tool, "_get_storage", _fake_storage)
    monkeypatch.setattr(
        reveal_file_tool, "get_backend_from_runtime", lambda _runtime: _SandboxBackend()
    )
    monkeypatch.setattr(reveal_file_tool, "_get_backend_file_size", _no_size)
    monkeypatch.setattr(reveal_file_tool, "_get_reveal_file_upload_max_bytes", lambda: 10**9)
    monkeypatch.setattr(reveal_file_tool, "_is_sandbox_backend", lambda _backend: True)
    monkeypatch.setattr(reveal_file_tool, "_download_file_from_backend", _no_content)
    monkeypatch.setattr(reveal_file_tool, "_probe_download_error", _probe_is_directory)

    result = json.loads(
        await reveal_file_tool.reveal_file.coroutine(
            "/home/user/project", description="a dir", runtime=object()
        )
    )

    assert result["file"]["error"] == "path_is_directory"
    assert "reveal_project" in result["file"]["hint"]


@pytest.mark.asyncio
async def test_download_file_from_backend_preserves_empty_bytes_without_sync_fallback() -> None:
    """0-byte files (content=b"", error=None) are valid files, not missing."""
    from src.infra.tool._reveal_file_support import _download_file_from_backend

    calls: list[str] = []

    class _Backend:
        async def adownload_files(self, paths: list[str]):
            calls.append("async")
            return [SimpleNamespace(path=paths[0], content=b"", error=None)]

        def download_files(self, paths: list[str]):
            calls.append("sync")
            raise AssertionError("must not fall back to sync download_files for empty file")

    content = await _download_file_from_backend(_Backend(), "/workspace/s1/empty.txt")
    assert content == b""
    assert calls == ["async"]


@pytest.mark.asyncio
async def test_reveal_file_logs_file_not_found_as_warning_not_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    async def _no_content(backend, file_path):
        return None

    async def _probe_not_found(backend, file_path):
        return "file_not_found"

    async def _no_size(backend, file_path):
        return None

    async def _fake_storage():
        return SimpleNamespace()

    monkeypatch.setattr(reveal_file_tool, "_is_remote_url", lambda _p: False)
    monkeypatch.setattr(reveal_file_tool, "_get_storage", _fake_storage)
    monkeypatch.setattr(
        reveal_file_tool, "get_backend_from_runtime", lambda _runtime: _SandboxBackend()
    )
    monkeypatch.setattr(reveal_file_tool, "_get_backend_file_size", _no_size)
    monkeypatch.setattr(reveal_file_tool, "_get_reveal_file_upload_max_bytes", lambda: 10**9)
    monkeypatch.setattr(reveal_file_tool, "_is_sandbox_backend", lambda _backend: True)
    monkeypatch.setattr(reveal_file_tool, "_download_file_from_backend", _no_content)
    monkeypatch.setattr(reveal_file_tool, "_probe_download_error", _probe_not_found)

    with caplog.at_level(logging.WARNING, logger="src.infra.tool.reveal_file_tool"):
        result = json.loads(
            await reveal_file_tool.reveal_file.coroutine(
                "/workspace/s1/missing.txt", description="missing", runtime=object()
            )
        )

    assert result["file"]["error"] == "file_not_found_or_empty"
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)
    assert any(rec.levelno == logging.WARNING for rec in caplog.records)
