"""Images from tool observations must reach the model without changing stored results."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.infra.agent.middleware.tool_interception import ToolResultBinaryMiddleware


class Request:
    def __init__(self, messages, *, model=None, state=None):
        self.messages = messages
        self.model = model
        self.state = state or {}

    def override(self, **kwargs):
        return Request(
            kwargs.get("messages", self.messages),
            model=kwargs.get("model", self.model),
            state=kwargs.get("state", self.state),
        )


async def capture(request):
    return request


@pytest.mark.parametrize("vision", [True, False])
@pytest.mark.parametrize(
    "block",
    [
        {
            "type": "file",
            "url": "https://app.example/api/upload/file/tool_binaries/session/log.txt?file_token=stale",
        },
        {
            "type": "document",
            "source": {"type": "url", "url": "/api/upload/file/tool_binaries/session/log.txt"},
        },
        {"type": "file", "base64": "cHJpdmF0ZQ==", "mime_type": "text/plain"},
        {"type": "file", "upload_error": "binary_upload_failed", "mime_type": "text/plain"},
        {"type": "image", "url": "/api/upload/file/tool_binaries/session/chart.png"},
    ],
)
async def test_legacy_tool_media_never_triggers_a_provider_download(block, vision):
    from src.infra.llm.anthropic_chat import LambChatAnthropicChatModel
    from src.infra.llm.openai_chat import LambChatOpenAIChatModel

    tool = ToolMessage(
        content=[{"type": "text", "text": "original note"}, block],
        name="read_file",
        tool_call_id="read",
        additional_kwargs={"read_file_path": "/workspace/log.txt"},
    )
    history = [
        AIMessage("", tool_calls=[{"id": "read", "name": "read_file", "args": {}}]),
        tool,
        AIMessage("saved"),
        HumanMessage("continue"),
    ]
    before = deepcopy(history)
    middleware = ToolResultBinaryMiddleware(base_url="https://app.example", supports_vision=vision)
    first = await middleware.awrap_model_call(Request(history), capture)
    second = await middleware.awrap_model_call(first, capture)
    assert second is first
    assert history == before
    assert first.messages[1].tool_call_id == "read"
    assert first.messages[1].content[0] == {"type": "text", "text": "original note"}
    assert first.messages[1].content[1]["type"] == "text"
    assert (
        "log.txt" in first.messages[1].content[1]["text"]
        or "chart.png" in first.messages[1].content[1]["text"]
    )
    for model in [
        LambChatAnthropicChatModel(model="glm-5.4", api_key="test-only"),
        LambChatOpenAIChatModel(model="test", api_key="test-only", use_responses_api=False),
        LambChatOpenAIChatModel(model="test", api_key="test-only", use_responses_api=True),
    ]:
        payload = json.dumps(model._get_request_payload(first.messages))
        assert "original note" in payload
        assert "cHJpdmF0ZQ==" not in payload
        assert "file_token" not in payload
        assert '"type": "document"' not in payload
        assert '"type": "input_file"' not in payload
        assert '"type": "image"' not in payload


async def test_legacy_tool_projection_leaves_user_attachments_and_native_files_alone():
    messages = [
        HumanMessage(
            content=[
                {
                    "type": "file",
                    "url": "https://app.example/api/upload/file/tool_binaries/session/user.txt",
                }
            ]
        ),
        ToolMessage(
            name="read_file",
            tool_call_id="r",
            content=[
                {"type": "file", "file_id": "file-1"},
                {"type": "file", "base64": "YQ==", "mime_type": "application/pdf"},
                {"type": "file", "url": "https://example.org/real.pdf"},
            ],
        ),
    ]
    request = Request(messages)
    assert await ToolResultBinaryMiddleware().awrap_model_call(request, capture) is request


async def test_replacing_a_private_file_keeps_the_explicit_cache_control():
    cache_control = {"type": "ephemeral", "ttl": "1h"}
    tool = ToolMessage(
        tool_call_id="r",
        content=[
            {
                "type": "file",
                "url": "/api/upload/file/tool_binaries/notes.txt",
                "cache_control": cache_control,
            }
        ],
    )
    first = await ToolResultBinaryMiddleware().awrap_model_call(Request([tool]), capture)
    block = first.messages[0].content[0]
    assert block["type"] == "text"
    assert block["cache_control"] == cache_control


@pytest.mark.parametrize("tool_name", ["read_file", "computer_use"])
async def test_tool_image_is_injected_only_into_the_outbound_model_request(tool_name, monkeypatch):
    monkeypatch.setattr(
        "src.infra.upload.file_record.FileRecordStorage.find_by_key", AsyncMock(return_value=None)
    )
    image = {"url": "/api/upload/file/tool_binaries/chart.png", "mime_type": "image/png"}
    payload = image if tool_name == "read_file" else {"screenshot": {**image, "mime": "image/png"}}
    message = ToolMessage(content=json.dumps(payload), name=tool_name, tool_call_id="call-1")
    original = Request([AIMessage(content=""), message])
    result = await ToolResultBinaryMiddleware(
        base_url="https://app.example.com", supports_vision=True
    ).awrap_model_call(original, capture)
    assert original.messages == [AIMessage(content=""), message]
    assert result.messages[:-1] == original.messages
    assert isinstance(result.messages[-1], HumanMessage)
    assert result.messages[-1].content[1] == {
        "type": "image_url",
        "image_url": {"url": "https://app.example.com/api/upload/file/tool_binaries/chart.png"},
    }
    assert isinstance(message.content, str)
    assert "base64" not in message.content


async def test_nonvision_model_does_not_receive_image_blocks():
    request = Request(
        [
            ToolMessage(
                content=json.dumps({"url": "/api/upload/file/a.png", "mime_type": "image/png"}),
                name="read_file",
                tool_call_id="call-1",
            )
        ]
    )
    result = await ToolResultBinaryMiddleware(supports_vision=False).awrap_model_call(
        request, capture
    )
    assert result is request


async def test_old_observations_are_not_reinjected_after_the_model_has_replied():
    request = Request(
        [
            ToolMessage(
                content='{"url":"/api/upload/file/a.png","mime_type":"image/png"}',
                name="read_file",
                tool_call_id="call-1",
            ),
            AIMessage(content="I inspected the image."),
        ]
    )
    result = await ToolResultBinaryMiddleware(supports_vision=True).awrap_model_call(
        request, capture
    )
    assert result is request


async def test_local_tool_image_is_inlined_before_reaching_a_remote_model(monkeypatch):
    async def inline(attachments, **kwargs):
        assert kwargs["force_data_url"] is True
        return [{**attachments[0], "data_url": "data:image/png;base64,YQ=="}]

    monkeypatch.setattr(
        "src.infra.agent.middleware.tool_interception.inline_image_attachments_as_data_urls",
        inline,
        raising=False,
    )
    request = Request(
        [
            ToolMessage(
                content='{"url":"/api/upload/file/a.png","mime_type":"image/png"}',
                name="read_file",
                tool_call_id="call-1",
            )
        ]
    )
    result = await ToolResultBinaryMiddleware(
        base_url="http://127.0.0.1:8000", supports_vision=True
    ).awrap_model_call(request, capture)
    assert result.messages[-1].content[1]["image_url"]["url"].startswith("data:image/png;base64,")


@pytest.mark.parametrize(
    "payload",
    [
        {"url": "/api/upload/file/a.svg", "mime_type": "image/svg+xml"},
        {"url": "http://169.254.169.254/secret", "mime_type": "image/png"},
        {"url": "https://foreign.example/api/upload/file/a.png", "mime_type": "image/png"},
        {"screenshot": {"error": "screen_recording_denied"}},
    ],
)
async def test_unsupported_or_foreign_images_are_not_promoted(payload):
    request = Request(
        [ToolMessage(content=json.dumps(payload), name="computer_use", tool_call_id="call-1")]
    )
    result = await ToolResultBinaryMiddleware(
        base_url="https://app.example.com", supports_vision=True
    ).awrap_model_call(request, capture)
    assert result is request


async def test_public_png_tool_image_keeps_its_mime_in_base64_mode(monkeypatch):
    from src.infra.agent.middleware.image_url import ImageUrlToBase64Middleware

    async def download(url, mime):
        assert mime == "image/png"
        return "data:image/png;base64,YQ=="

    monkeypatch.setattr(
        "src.infra.agent.middleware.image_url._download_image_url_as_data_url", download
    )
    request = Request(
        [
            ToolMessage(
                content='{"url":"/api/upload/file/chart.png","mime_type":"image/png"}',
                name="read_file",
                tool_call_id="call-1",
            )
        ]
    )

    async def convert(request):
        return await ImageUrlToBase64Middleware().awrap_model_call(request, capture)

    result = await ToolResultBinaryMiddleware(
        base_url="https://app.example.com", supports_vision=True
    ).awrap_model_call(request, convert)
    assert result.messages[-1].content[1]["image_url"]["url"] == "data:image/png;base64,YQ=="


async def test_pending_media_batch_deduplicates_and_bounds_image_input():
    messages = [
        ToolMessage(
            content=json.dumps({"url": f"/api/upload/file/{index}.png", "mime_type": "image/png"}),
            name="read_file",
            tool_call_id=str(index),
        )
        for index in [0, 1, 2, 3, 4, 4]
    ]
    result = await ToolResultBinaryMiddleware(
        base_url="https://app.example.com", supports_vision=True
    ).awrap_model_call(Request(messages), capture)
    images = result.messages[-1].content[1:]
    assert len(images) == 4
    assert len({image["image_url"]["url"] for image in images}) == 4


async def test_image_bridge_is_idempotent_when_a_model_request_is_retried():
    middleware = ToolResultBinaryMiddleware(
        base_url="https://app.example.com", supports_vision=True
    )
    request = Request(
        [
            ToolMessage(
                content='{"url":"/api/upload/file/a.png","mime_type":"image/png"}',
                name="read_file",
                tool_call_id="call-1",
            )
        ]
    )
    first = await middleware.awrap_model_call(request, capture)
    second = await middleware.awrap_model_call(first, capture)
    assert second is first


async def test_visual_tool_result_has_valid_openai_and_anthropic_payloads():
    from langchain_anthropic.chat_models import _format_messages
    from langchain_openai.chat_models.base import _convert_message_to_dict

    ai = AIMessage(
        content="",
        tool_calls=[{"name": "computer_use", "args": {}, "id": "call-1", "type": "tool_call"}],
    )
    tool = ToolMessage(
        content='{"screenshot":{"url":"/api/upload/file/screen.jpg","mime":"image/jpeg"}}',
        name="computer_use",
        tool_call_id="call-1",
    )
    result = await ToolResultBinaryMiddleware(
        base_url="https://app.example.com", supports_vision=True
    ).awrap_model_call(Request([ai, tool]), capture)
    openai = _convert_message_to_dict(result.messages[-1])
    assert openai["role"] == "user"
    assert openai["content"][1]["type"] == "image_url"
    _, anthropic = _format_messages(result.messages, model="claude-sonnet-4-5")
    assert anthropic[-1]["content"][-1]["type"] == "image"
    assert anthropic[-1]["content"][-1]["source"]["url"].endswith("/screen.jpg")
    assert tool.content == result.messages[1].content


@pytest.mark.parametrize("fallback_vision", [False, True])
async def test_image_analysis_returns_text_to_primary_and_fallback(fallback_vision, monkeypatch):
    from src.infra.agent.middleware.image_url import ImageUrlAccessMiddleware
    from src.infra.agent.middleware.retry import ModelFallbackMiddleware
    from src.infra.tool.image_analysis_tool import image_analyze

    describe = AsyncMock(return_value='{"analysis":"blue circle"}')
    monkeypatch.setattr("src.infra.tool.image_analysis_tool.analyze_image_message", describe)
    monkeypatch.setattr(
        "src.agents.core.node_utils.resolve_model_image_url_mode",
        AsyncMock(return_value="storage_direct"),
    )
    monkeypatch.setattr(
        "src.agents.core.node_utils.resolve_model_supports_vision",
        AsyncMock(return_value=fallback_vision),
    )
    url = "https://example.org/chart.png"
    call = {"name": "image_analyze", "args": {"image_urls": [url]}, "id": "vision-call"}
    middleware = ToolResultBinaryMiddleware(supports_vision=True)
    primary, backup = object(), object()
    fallback = ModelFallbackMiddleware(fallback_model="backup")
    fallback._fallback_llm = backup

    async def execute(request):
        return await image_analyze.ainvoke({**request.tool_call, "type": "tool_call"})

    tool = await middleware.awrap_tool_call(SimpleNamespace(tool_call=call), execute)
    describe.assert_awaited_once()
    assert describe.await_args.args[0].content[1]["image_url"]["url"] == url
    assert tool.artifact is None

    attempted = []

    async def invoke(request):
        attempted.append(request.model)
        assert request.messages == [tool]
        assert request.messages[0].content == '{"analysis":"blue circle"}'
        if request.model is primary:
            raise ValueError("primary failed")
        return AIMessage(content="fallback answer")

    async def prepare(request):
        return await ImageUrlAccessMiddleware().awrap_model_call(request, invoke)

    async def process(request):
        return await middleware.awrap_model_call(request, prepare)

    result = await fallback.awrap_model_call(Request([tool], model=primary), process)
    assert result.content == "fallback answer"
    assert attempted == [primary, backup]
    describe.assert_awaited_once()


@pytest.mark.parametrize("vision", [False, True])
async def test_pending_legacy_analysis_becomes_text_before_model_call(vision, monkeypatch):
    describe = AsyncMock(return_value='{"analysis":"blue circle"}')
    monkeypatch.setattr("src.infra.tool.image_analysis_tool.analyze_image_message", describe)
    blocks = [{"type": "image_url", "image_url": {"url": "https://example.org/circle.png"}}]
    pending = ToolMessage(
        content="Inspect image",
        name="image_analyze",
        tool_call_id="1",
        artifact={"native_image_input": blocks},
    )
    evidence = HumanMessage(
        content="snapshot",
        name="evidence_context",
        additional_kwargs={"lambchat_evidence_snapshot": True},
    )
    request = Request([pending, evidence], state={"_fallback_supports_vision": vision})
    result = await ToolResultBinaryMiddleware(supports_vision=True).awrap_model_call(
        request, capture
    )

    assert len(result.messages) == 2
    assert result.messages[0].content == '{"analysis":"blue circle"}'
    assert result.messages[0].artifact is None
    assert result.messages[1] is evidence
    assert describe.await_args.args[0].content == blocks
    assert pending.content == "Inspect image"


@pytest.mark.parametrize("vision", [False, True])
async def test_failed_tool_result_never_triggers_image_processing(vision, monkeypatch):
    describe = AsyncMock()
    monkeypatch.setattr("src.infra.tool.image_analysis_tool.analyze_image_message", describe)
    failed = ToolMessage(
        content="Permission denied",
        tool_call_id="denied",
        name="image_analyze",
        status="error",
        artifact={"native_image_input": [{"type": "image_url", "image_url": {"url": "private"}}]},
    )
    request = Request([failed])
    result = await ToolResultBinaryMiddleware(supports_vision=vision).awrap_model_call(
        request, capture
    )
    describe.assert_not_awaited()
    assert result is request


@pytest.mark.parametrize("marker", [None, False, 1, "true"])
async def test_new_user_turn_never_replays_previous_native_image(marker):
    previous = ToolMessage(
        name="image_analyze",
        content="inspect",
        tool_call_id="old",
        artifact={"native_image_input": [{"type": "image_url", "image_url": {"url": "old"}}]},
    )
    user = HumanMessage(
        content="next",
        name="evidence_context",
        additional_kwargs={"lambchat_evidence_snapshot": marker},
    )
    request = Request([previous, user])
    result = await ToolResultBinaryMiddleware(supports_vision=True).awrap_model_call(
        request, capture
    )
    assert result is request
