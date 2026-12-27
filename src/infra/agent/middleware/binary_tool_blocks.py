"""File types, size estimates and redaction for binary tool results."""

import base64
from typing import Any

from langchain_core.messages import ToolMessage

_BASE64_DECODE_CHUNK_CHARS = 4 * 1024 * 1024

# Binary file extensions — read_file should upload these to S3 instead of returning garbled text
_BINARY_EXTENSIONS = frozenset(
    (
        # Images
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".svg",
        ".avif",
        ".tiff",
        ".tif",
        # Videos
        ".mp4",
        ".webm",
        ".mov",
        ".avi",
        ".wmv",
        ".mkv",
        ".ogv",
        # Audio
        ".mp3",
        ".wav",
        ".ogg",
        ".aac",
        ".flac",
        ".m4a",
        ".opus",
        # Documents
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
    )
)


def binary_text_read_note(message: ToolMessage, block: dict[str, Any]) -> str | None:
    """Guide a binary read of e.g. a non-UTF-8 log back to the original sandbox file."""
    if (
        message.name == "read_file"
        and block.get("type") == "file"
        and block.get("base64")
        and str(block.get("mime_type", "")).startswith("text/")
    ):
        path = message.additional_kwargs.get("read_file_path") or "the original file"
        return f"Binary read of {path} (contents not included). Check the encoding in the sandbox."
    return None


def _legacy_media_reference(message: ToolMessage, block: dict[str, Any]) -> str | None:
    """Handle old tool observations saved before binary results became JSON text."""
    kind = block.get("type")
    if kind not in ("file", "document", "image"):
        return None
    url = block.get("url")
    source = block.get("source")
    if kind == "document" and isinstance(source, dict) and source.get("type") == "url":
        url = source.get("url")
    if isinstance(url, str) and not url.startswith("data:"):
        # A provider cannot follow a private display link. Never replay an old
        # capability, even as text, or mint a new one from untrusted tool output.
        reference = url.split("?", 1)[0].split("#", 1)[0]
        if "/api/upload/file/" in reference:
            return f"Tool file reference (contents not included): {reference}"

    if block.get("upload_error"):
        path = message.additional_kwargs.get("read_file_path") or message.name or "tool"
        return f"Tool attachment unavailable: {path}"
    # Checkpoint writes may precede the display upload.
    return binary_text_read_note(message, block)


def tool_media_references(messages: list[Any]) -> list[Any]:
    """Project legacy file blocks only for the outgoing call, leaving history intact."""
    outgoing = messages
    for index, message in enumerate(messages):
        if not isinstance(message, ToolMessage) or not isinstance(message.content, list):
            continue
        content = message.content
        for position, block in enumerate(message.content):
            if not isinstance(block, dict):
                continue
            text = _legacy_media_reference(message, block)
            if text is None:
                continue
            if content is message.content:
                content = list(content)
            replacement = {"type": "text", "text": text}
            if "cache_control" in block:
                replacement["cache_control"] = block["cache_control"]
            content[position] = replacement
        if content is not message.content:
            if outgoing is messages:
                outgoing = list(messages)
            outgoing[index] = message.model_copy(update={"content": content})
    return outgoing


def _redact_failed_binary_block(block: dict[str, Any]) -> dict[str, Any]:
    redacted = {k: v for k, v in block.items() if k != "base64"}
    redacted["upload_error"] = "binary_upload_failed"
    return redacted


def _redact_oversized_binary_block(block: dict[str, Any]) -> dict[str, Any]:
    redacted = {k: v for k, v in block.items() if k != "base64"}
    redacted["upload_error"] = "binary_upload_too_large"
    return redacted


def _redact_excess_binary_block(block: dict[str, Any]) -> dict[str, Any]:
    redacted = {k: v for k, v in block.items() if k != "base64"}
    redacted["upload_error"] = "binary_upload_too_many_blocks"
    return redacted


def _estimated_base64_decoded_size(b64_data: str) -> int:
    stripped = b64_data.rstrip("=")
    return (len(stripped) * 3) // 4


def _decode_base64_to_file(b64_data: str, file, *, max_bytes: int) -> int:
    total = 0
    carry = ""
    for start in range(0, len(b64_data), _BASE64_DECODE_CHUNK_CHARS):
        chunk = carry + b64_data[start : start + _BASE64_DECODE_CHUNK_CHARS]
        decode_len = (len(chunk) // 4) * 4
        if decode_len == 0:
            carry = chunk
            continue
        decoded = base64.b64decode(chunk[:decode_len])
        file.write(decoded)
        total += len(decoded)
        if total > max_bytes:
            raise ValueError("binary_upload_too_large")
        carry = chunk[decode_len:]
    if carry:
        decoded = base64.b64decode(carry)
        file.write(decoded)
        total += len(decoded)
        if total > max_bytes:
            raise ValueError("binary_upload_too_large")
    file.seek(0)
    return total


def _write_bytes_to_file(data: bytes, file) -> int:
    file.write(data)
    size = len(data)
    file.seek(0)
    return size
