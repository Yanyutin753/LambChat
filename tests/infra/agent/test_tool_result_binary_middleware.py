import base64
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.types import Command

from src.infra.agent.evidence import content_sha256
from src.infra.agent.middleware.evidence import EvidenceMiddleware
from src.infra.agent.middleware.tool_interception import ToolResultBinaryMiddleware
from src.infra.storage.s3.types import UploadResult


class FakeStorage:
    async def upload_file(
        self,
        file,
        folder: str,
        filename: str,
        content_type: str,
        skip_size_limit: bool = False,
    ):
        assert file.read() == b"fake-image"
        assert folder == "tool_binaries"
        assert content_type == "image/png"
        assert skip_size_limit is True
        return UploadResult(
            key=f"{folder}/{filename}",
            url=f"/api/upload/file/{folder}/{filename}",
            size=len(b"fake-image"),
            content_type=content_type,
        )


async def test_read_file_wrapped_by_evidence_leaves_binary_text_upload_to_display(monkeypatch):
    payload = [{"type": "file", "mime_type": "text/plain", "base64": "YWJj"}]
    message = ToolMessage(
        content=payload,
        tool_call_id="read",
        name="read_file",
        id="original-id",
        additional_kwargs={"read_file_path": "/workspace/notes.txt"},
    )
    original = deepcopy(message)
    storage = AsyncMock()
    monkeypatch.setattr("src.infra.storage.s3.service.get_or_init_storage", storage)
    evidence = EvidenceMiddleware(
        session_id="session", run_id="run", scope_version="v1", writer=AsyncMock(return_value="ref")
    )
    request = SimpleNamespace(
        state={},
        tool_call={
            "name": "read_file",
            "id": "read",
            "args": {"file_path": "/workspace/notes.txt"},
        },
    )

    async def observe(request):
        return await evidence.awrap_tool_call(request, AsyncMock(return_value=message))

    result = await ToolResultBinaryMiddleware(base_url="https://app.example").awrap_tool_call(
        request, observe
    )
    assert isinstance(result, Command)
    assert result.update["evidence"][0]["content_sha256"] == content_sha256(original.content)
    assert message == original
    tool = result.update["messages"][0]
    assert tool.id == "original-id"
    assert tool.additional_kwargs == original.additional_kwargs
    assert tool.tool_call_id == "read"
    assert isinstance(tool.content, str)
    assert "YWJj" not in tool.content
    observation = json.loads(tool.content)
    assert "/workspace/notes.txt" in observation["text"]
    assert "encoding" in observation["text"]
    storage.assert_not_awaited()
    assert "blocks" not in observation


@pytest.mark.parametrize("upload_ok", [True, False])
async def test_binary_command_preserves_routing_and_unrelated_observations(monkeypatch, upload_ok):
    storage = AsyncMock(return_value=FakeStorage())
    if not upload_ok:
        storage.side_effect = RuntimeError("storage unavailable")
    monkeypatch.setattr("src.infra.storage.s3.service.get_or_init_storage", storage)
    image = {"type": "image", "mime_type": "image/png", "base64": "ZmFrZS1pbWFnZQ=="}
    earlier = ToolMessage(content=[image], name="chart", tool_call_id="earlier")
    current = ToolMessage(
        content=[image], name="chart", tool_call_id="new", artifact={"source": "chart"}
    )
    note = HumanMessage(content="keep me")
    command = Command(
        update={"messages": [earlier, current, note], "custom": "data"},
        goto="next",
        resume={"key": "value"},
        graph=Command.PARENT,
    )
    request = SimpleNamespace(tool_call={"name": "chart", "id": "new", "args": {}})
    result = await ToolResultBinaryMiddleware().awrap_tool_call(
        request, AsyncMock(return_value=command)
    )
    assert (result.graph, result.goto, result.resume) == (Command.PARENT, "next", {"key": "value"})
    assert result.update["custom"] == "data"
    old, rewritten, last = result.update["messages"]
    assert old is earlier and last is note
    assert rewritten.artifact == {"source": "chart"}
    assert isinstance(rewritten.content, str)
    block = json.loads(rewritten.content)["blocks"][0]
    assert "base64" not in block
    if upload_ok:
        assert "tool_binaries/" in block["url"]
    else:
        assert block["upload_error"] == "binary_upload_failed"
    assert command.update["messages"][1].content == [image]


@pytest.mark.asyncio
async def test_binary_middleware_rewrites_mcp_image_blocks_to_llm_safe_json(monkeypatch):
    async def fake_get_or_init_storage():
        return FakeStorage()

    monkeypatch.setattr(
        "src.infra.storage.s3.service.get_or_init_storage",
        fake_get_or_init_storage,
    )

    middleware = ToolResultBinaryMiddleware(base_url="https://app.example.com")
    b64_image = base64.b64encode(b"fake-image").decode("ascii")
    request = SimpleNamespace(tool_call={"name": "chart", "id": "call-1", "args": {}})

    async def handler(_request):
        return ToolMessage(
            content=[
                {"type": "text", "text": "generated chart"},
                {"type": "image", "mime_type": "image/png", "base64": b64_image},
            ],
            tool_call_id="call-1",
            name="chart",
        )

    result = await middleware.awrap_tool_call(request, handler)

    assert isinstance(result.content, str)
    assert "generated chart" in result.content
    assert "https://app.example.com/api/upload/file/tool_binaries/" in result.content
    assert '"type": "image"' in result.content
    assert "base64" not in result.content


@pytest.mark.asyncio
async def test_binary_middleware_redacts_inline_base64_when_upload_fails(monkeypatch):
    async def fake_get_or_init_storage():
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(
        "src.infra.storage.s3.service.get_or_init_storage",
        fake_get_or_init_storage,
    )

    middleware = ToolResultBinaryMiddleware(base_url="https://app.example.com")
    b64_image = base64.b64encode(b"fake-image").decode("ascii")
    request = SimpleNamespace(tool_call={"name": "chart", "id": "call-1", "args": {}})

    async def handler(_request):
        return ToolMessage(
            content=[
                {"type": "text", "text": "generated chart"},
                {"type": "image", "mime_type": "image/png", "base64": b64_image},
            ],
            tool_call_id="call-1",
            name="chart",
        )

    result = await middleware.awrap_tool_call(request, handler)

    payload = json.loads(result.content)
    assert payload["text"] == "generated chart"
    assert payload["blocks"] == [
        {
            "type": "image",
            "mime_type": "image/png",
            "upload_error": "binary_upload_failed",
        }
    ]
    assert "base64" not in result.content
    assert b64_image not in result.content


@pytest.mark.asyncio
async def test_binary_middleware_redacts_blocks_over_batch_count_limit(monkeypatch):
    upload_calls = 0

    class CountingStorage:
        async def upload_file(
            self,
            file,
            folder: str,
            filename: str,
            content_type: str,
            skip_size_limit: bool = False,
        ):
            nonlocal upload_calls
            upload_calls += 1
            assert file.read() in (b"first-image", b"second-image")
            return UploadResult(
                key=f"{folder}/{filename}",
                url=f"/api/upload/file/{folder}/{filename}",
                size=1,
                content_type=content_type,
            )

    async def fake_get_or_init_storage():
        return CountingStorage()

    monkeypatch.setattr(
        "src.infra.storage.s3.service.get_or_init_storage",
        fake_get_or_init_storage,
    )
    monkeypatch.setattr(
        "src.infra.agent.middleware.tool_interception._BINARY_BLOCK_UPLOAD_MAX_BLOCKS",
        1,
        raising=False,
    )

    middleware = ToolResultBinaryMiddleware(base_url="https://app.example.com")
    request = SimpleNamespace(tool_call={"name": "chart", "id": "call-1", "args": {}})
    first_b64 = base64.b64encode(b"first-image").decode("ascii")
    second_b64 = base64.b64encode(b"second-image").decode("ascii")

    async def handler(_request):
        return ToolMessage(
            content=[
                {"type": "image", "mime_type": "image/png", "base64": first_b64},
                {"type": "image", "mime_type": "image/jpeg", "base64": second_b64},
            ],
            tool_call_id="call-1",
            name="chart",
        )

    result = await middleware.awrap_tool_call(request, handler)
    payload = json.loads(result.content)

    assert upload_calls == 1
    assert "base64" not in result.content
    assert payload["blocks"][0]["url"].startswith(
        "https://app.example.com/api/upload/file/tool_binaries/"
    )
    assert payload["blocks"][1] == {
        "type": "image",
        "mime_type": "image/jpeg",
        "upload_error": "binary_upload_too_many_blocks",
    }


@pytest.mark.asyncio
async def test_binary_middleware_redacts_blocks_over_batch_byte_limit(monkeypatch):
    upload_calls = 0

    class CountingStorage:
        async def upload_file(
            self,
            file,
            folder: str,
            filename: str,
            content_type: str,
            skip_size_limit: bool = False,
        ):
            nonlocal upload_calls
            upload_calls += 1
            assert file.read() == b"first"
            return UploadResult(
                key=f"{folder}/{filename}",
                url=f"/api/upload/file/{folder}/{filename}",
                size=1,
                content_type=content_type,
            )

    async def fake_get_or_init_storage():
        return CountingStorage()

    monkeypatch.setattr(
        "src.infra.storage.s3.service.get_or_init_storage",
        fake_get_or_init_storage,
    )
    monkeypatch.setattr(
        "src.infra.agent.middleware.tool_interception._BINARY_BLOCK_UPLOAD_TOTAL_MAX_BYTES",
        8,
        raising=False,
    )

    middleware = ToolResultBinaryMiddleware(base_url="https://app.example.com")
    request = SimpleNamespace(tool_call={"name": "chart", "id": "call-1", "args": {}})

    async def handler(_request):
        return ToolMessage(
            content=[
                {
                    "type": "image",
                    "mime_type": "image/png",
                    "base64": base64.b64encode(b"first").decode("ascii"),
                },
                {
                    "type": "image",
                    "mime_type": "image/jpeg",
                    "base64": base64.b64encode(b"second").decode("ascii"),
                },
            ],
            tool_call_id="call-1",
            name="chart",
        )

    result = await middleware.awrap_tool_call(request, handler)
    payload = json.loads(result.content)

    assert upload_calls == 1
    assert "base64" not in result.content
    assert payload["blocks"][1] == {
        "type": "image",
        "mime_type": "image/jpeg",
        "upload_error": "binary_upload_too_large",
    }
