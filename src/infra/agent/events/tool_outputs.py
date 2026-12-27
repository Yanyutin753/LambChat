"""Normalize LangGraph and MCP tool outputs for presenter events."""

import json
from itertools import islice
from typing import Any

from src.infra.agent.events.types import TOOL_ERROR_INDICATORS

MCP_MEDIA_TYPES = frozenset(("image", "file"))
MCP_SKIP_KEYS = frozenset(("id",))
TOOL_ERROR_PREFIXES = tuple(TOOL_ERROR_INDICATORS)
TOOL_OUTPUT_SERIALIZE_MAX_STRING_CHARS = 100_000
TOOL_OUTPUT_SERIALIZE_MAX_LIST_ITEMS = 100
TOOL_OUTPUT_SERIALIZE_MAX_DICT_ITEMS = 100
TOOL_OUTPUT_SERIALIZE_MAX_DEPTH = 8


def _compact_serializable_value(value: Any, *, depth: int = 0) -> Any:
    if depth >= TOOL_OUTPUT_SERIALIZE_MAX_DEPTH:
        return "[truncated: max depth exceeded]"

    if isinstance(value, str):
        if len(value) <= TOOL_OUTPUT_SERIALIZE_MAX_STRING_CHARS:
            return value
        return (
            value[:TOOL_OUTPUT_SERIALIZE_MAX_STRING_CHARS].rstrip()
            + f"\n[truncated from {len(value)} chars]"
        )

    if isinstance(value, list):
        items = [
            _compact_serializable_value(item, depth=depth + 1)
            for item in value[:TOOL_OUTPUT_SERIALIZE_MAX_LIST_ITEMS]
        ]
        omitted = len(value) - TOOL_OUTPUT_SERIALIZE_MAX_LIST_ITEMS
        if omitted > 0:
            items.append({"_truncated_items": omitted})
        return items

    if isinstance(value, dict):
        compacted: dict[Any, Any] = {}
        key_limit = TOOL_OUTPUT_SERIALIZE_MAX_DICT_ITEMS
        for key in islice(value, key_limit):
            compacted[key] = _compact_serializable_value(value[key], depth=depth + 1)
        omitted = len(value) - key_limit
        if omitted > 0:
            compacted["_truncated_keys"] = omitted
        return compacted

    return value


def _json_dumps_compacted(value: Any) -> str:
    return json.dumps(
        _compact_serializable_value(value),
        ensure_ascii=False,
        default=str,
    )


def _compact_text(value: str) -> str:
    return _compact_serializable_value(value)


def _message_display_content(message: Any) -> Any:
    if isinstance(message, dict):
        content = message.get("content", "")
        metadata = message.get("additional_kwargs", {})
    else:
        content = getattr(message, "content", None)
        metadata = getattr(message, "additional_kwargs", {})
    name = message.get("name") if isinstance(message, dict) else getattr(message, "name", None)
    artifact = (
        message.get("artifact") if isinstance(message, dict) else getattr(message, "artifact", None)
    )
    # Goal metadata is for the UI; its ToolMessage content stays concise for the model.
    if name == "get_goal" and isinstance(artifact, dict):
        return artifact
    # Model handoff references must not replace the user's original reply.
    if isinstance(metadata, dict) and metadata.get("lambchat_original_content") is not None:
        return metadata["lambchat_original_content"]
    return content


def extract_tool_output(out: Any) -> Any:
    """Give the presenter its own mutable blocks, including preformatted results."""
    result = _extract_tool_output(out)
    if isinstance(result, dict) and isinstance(result.get("blocks"), list):
        # Uploads and redactions replace top-level fields in place. The graph may
        # still be using the original blocks for evidence, checkpoints and the LLM.
        return {
            **result,
            "blocks": [
                block.copy() if isinstance(block, dict) else block for block in result["blocks"]
            ],
        }
    return result


def _extract_tool_output(out: Any) -> Any:
    if out is None:
        return ""
    if isinstance(out, str):
        return out

    if not isinstance(out, (dict, list, str)):
        if isinstance(out, tuple) and len(out) >= 1:
            return _extract_tool_output(out[0])
        update = getattr(out, "update", None)
        if isinstance(update, dict):
            messages = update.get("messages")
            if messages:
                return process_messages(messages)
            return update
        content = _message_display_content(out)
        if content is not None:
            return normalize_content(content)
        artifact = getattr(out, "artifact", None)
        if artifact is not None:
            return artifact
        return ""

    if isinstance(out, list):
        if out and not isinstance(out[0], (dict, str)):
            return process_messages(out)
        return normalize_content(out)

    if not isinstance(out, dict):
        return out

    update = out.get("update")
    if isinstance(update, dict):
        messages = update.get("messages")
        if messages:
            return process_messages(messages)
        return update

    if "content" in out:
        return normalize_content(_message_display_content(out))

    nested = out.get("output")
    if nested is not None:
        if isinstance(nested, dict):
            return normalize_content(
                _message_display_content(nested) if "content" in nested else nested
            )
        return nested

    return out


def detect_tool_error(out: Any, raw: Any) -> tuple[bool, str | None]:
    """Detect tool errors from status fields first, then conservative content markers."""
    tool_status = get_tool_status(out)
    if tool_status == "error":
        return True, str(raw) if raw else "Tool execution failed"

    if isinstance(raw, dict) and (
        raw.get("error") or raw.get("status") == "error" or raw.get("success") is False
    ):
        return True, raw.get("error") or raw.get("message") or str(raw)

    if isinstance(raw, str) and raw:
        first_line = raw.lstrip()[:200].lower()
        if first_line.startswith(TOOL_ERROR_PREFIXES):
            return True, raw

    return False, None


def _get_status_attr(obj: Any) -> str | None:
    status = getattr(obj, "status", None)
    if status and isinstance(status, str):
        return status
    return None


def get_tool_status(out: Any) -> str | None:
    """Find ToolMessage.status through common LangGraph wrappers."""
    if out is None:
        return None

    if not isinstance(out, (dict, list, str)):
        status = _get_status_attr(out)
        if status:
            return status
        update = getattr(out, "update", None)
        if isinstance(update, dict):
            return get_tool_status(update.get("messages"))
        return None

    if isinstance(out, list):
        for item in out:
            if isinstance(item, (dict, str)):
                continue
            status = _get_status_attr(item)
            if status:
                return status
        return None

    if isinstance(out, dict):
        update = out.get("update")
        if isinstance(update, dict):
            return get_tool_status(update.get("messages"))

    return None


def collect_blocks(content: list, text_parts: list[str], media_blocks: list[dict]) -> bool:
    """Collect text and media blocks from MCP-style content lists."""
    has_media = False

    for block in content:
        if isinstance(block, list):
            nested = normalize_content(block)
            if isinstance(nested, str):
                text_parts.append(nested)
            elif isinstance(nested, dict):
                if "text" in nested:
                    text_parts.append(nested["text"])
                if "blocks" in nested:
                    media_blocks.extend(nested["blocks"])
                    has_media = True
            continue

        if not isinstance(block, dict):
            text_parts.append(str(block) if block is not None else "")
            continue

        block_type = block.get("type", "")
        if block_type == "text":
            text = block.get("text")
            text_parts.append(_compact_text(str(text)) if text is not None else "")
        elif block_type in MCP_MEDIA_TYPES:
            media_blocks.append(
                {key: value for key, value in block.items() if key not in MCP_SKIP_KEYS}
                if "id" in block
                else block
            )
            has_media = True
        elif "text" in block:
            text_parts.append(_compact_text(str(block["text"])))
        else:
            media_blocks.append(
                {key: value for key, value in block.items() if key not in MCP_SKIP_KEYS}
                if "id" in block
                else block
            )
            has_media = True

    return has_media


def normalize_content(content: Any) -> Any:
    """Normalize MCP content blocks into text or structured media payloads."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return content
    if not isinstance(content, list):
        return str(content)

    text_parts: list[str] = []
    media_blocks: list[dict] = []
    collect_blocks(content, text_parts, media_blocks)

    if media_blocks:
        return {"text": "".join(text_parts), "blocks": media_blocks}

    text_result = "".join(text_parts)
    return text_result if text_result else content


def process_messages(messages: list) -> Any:
    """Extract and merge message content while preserving MCP media blocks."""
    text_parts: list[str] = []
    media_blocks: list[dict] = []
    has_media = False

    for message in messages:
        content = _message_display_content(message)
        if isinstance(message, dict):
            artifact = message.get("artifact")
        else:
            artifact = getattr(message, "artifact", None)

        # Prefer content (human-readable) over artifact (structured metadata)
        if isinstance(content, str) and content:
            text_parts.append(_compact_text(content))
            continue
        if isinstance(content, list):
            if collect_blocks(content, text_parts, media_blocks):
                has_media = True
            continue
        if artifact is not None:
            text_parts.append(_json_dumps_compacted(artifact))
            continue

        # Fallback: stringify whatever content is
        if isinstance(content, dict):
            text_parts.append(_json_dumps_compacted(content))
        elif content is not None:
            text_parts.append(_compact_text(str(content)))

    text_result = "\n".join(text_parts)
    if has_media:
        return {"text": text_result, "blocks": media_blocks}
    return text_result
