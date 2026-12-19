"""Authorized capture responses and text previews with owned resource links."""

import re
from typing import Any
from urllib.parse import quote

from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from src.api.routes.upload_cover import _path_exists
from src.api.routes.upload_thumb import get_private_file_thumb_response
from src.infra.async_utils import run_long_blocking_io
from src.kernel.errors import AppError, ErrorCode

_OPAQUE_GENERATED_NAME_RE = re.compile(r"^[0-9a-f]{64}-[0-9a-f]{12}(?:\.[^./\\]+)?$", re.IGNORECASE)
_OPAQUE_SHORT_ID_RE = re.compile(
    r"^(?:[0-9a-f]{16}|[0-9a-f]{32}|"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:\.[^./\\]+)?$",
    re.IGNORECASE,
)
_UPLOADED_PREFIX_RE = re.compile(r"^\d{8}_\d{6}_[0-9a-f]{8}_")


def strip_uploaded_filename_prefix(filename: str) -> str:
    """Strip legacy '{YYYYMMDD_HHMMSS}_{hex8}_' prefix when a real filename remains."""
    cleaned = filename.strip().replace("\\", "/").rsplit("/", 1)[-1].strip()
    stripped = _UPLOADED_PREFIX_RE.sub("", cleaned, count=1)
    return stripped or cleaned


def is_opaque_storage_filename(filename: str, key: str | None = None) -> bool:
    """Return True when filename looks like an internal storage hash/UUID key."""
    base = filename.strip().replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not base:
        return True
    if _OPAQUE_GENERATED_NAME_RE.fullmatch(base) or _OPAQUE_SHORT_ID_RE.fullmatch(base):
        return True
    if key and base == key.rsplit("/", 1)[-1] and "-" in base and len(base) >= 48:
        stem = base.rsplit(".", 1)[0]
        if re.fullmatch(r"[0-9a-f-]+", stem, re.IGNORECASE):
            return True
    return False


def encode_filename_header(filename: str) -> str:
    """Encode display filename as pure-ASCII percent-encoded UTF-8 for X-Lambchat-Filename."""
    return quote(filename, safe="")


async def resolve_file_display_name(
    key: str,
    records: Any,
    *,
    user_id: str | None = None,
    record: dict[str, Any] | None = None,
) -> str | None:
    """Resolve the best human-readable filename for a storage key."""
    if record is None and records is not None and hasattr(records, "find_by_key"):
        try:
            record = await records.find_by_key(key)
        except Exception:
            record = None

    raw_name = record.get("name") if isinstance(record, dict) else None
    if isinstance(raw_name, str) and raw_name.strip():
        candidate = strip_uploaded_filename_prefix(raw_name)
        if candidate and not is_opaque_storage_filename(candidate, key):
            return candidate

    # Legacy generated records stored the hashed key basename in file_records;
    # fall back to revealed_files where the original file_name was indexed.
    owner_id = user_id or (record.get("uploaded_by") if isinstance(record, dict) else None)
    try:
        from src.infra.revealed_file.storage import get_revealed_file_storage

        revealed_storage = get_revealed_file_storage()
        query: dict[str, Any] = {"file_key": key}
        if isinstance(owner_id, str) and owner_id:
            query["user_id"] = owner_id
        revealed = await revealed_storage.collection.find_one(query, sort=[("created_at", -1)])
        if isinstance(revealed, dict):
            revealed_name = revealed.get("file_name")
            if isinstance(revealed_name, str) and revealed_name.strip():
                candidate = strip_uploaded_filename_prefix(revealed_name)
                if candidate and not is_opaque_storage_filename(candidate, key):
                    return candidate
    except Exception:
        pass

    return None


async def get_file_response_metadata(key: str, records: Any) -> tuple[str | None, str]:
    record = await records.find_by_key(key)
    filename_for_disposition = record["name"] if record else None
    # Generated records may be content-deduped across renames, so keep Content-Disposition
    # free of filename to avoid overriding the preview/card download name.
    if record and record.get("hash") == "generated:" + key:
        filename_for_disposition = None
    content_type = record["mime_type"] if record and record.get("mime_type") else None

    if not content_type:
        import mimetypes

        content_type, _ = mimetypes.guess_type(key)
        if not content_type:
            content_type = "application/octet-stream"

    return filename_for_disposition, content_type


async def build_file_download_headers(
    key: str,
    records: Any,
    *,
    user_id: str | None = None,
    include_content_disposition: bool = True,
) -> tuple[str | None, str, dict[str, str]]:
    """Resolve disposition filename, content type, and safe response headers."""
    filename_for_disposition, content_type = await get_file_response_metadata(key, records)
    display_name = filename_for_disposition or await resolve_file_display_name(
        key, records, user_id=user_id
    )
    headers = {"Cache-Control": "private, no-store"}
    if include_content_disposition and filename_for_disposition:
        headers["Content-Disposition"] = inline_content_disposition(filename_for_disposition)
    if display_name:
        headers["X-Lambchat-Filename"] = encode_filename_header(display_name)
    return filename_for_disposition, content_type, headers


def inline_content_disposition(filename: str) -> str:
    """Encode non-ASCII filenames using RFC 5987 instead of invalid latin-1 headers."""
    quoted = quote(filename)
    if quoted != filename:
        return f"inline; filename*=utf-8''{quoted}"
    return f'inline; filename="{filename.replace(chr(34), "")}"'


def get_local_file_url_response(url: str, key: str, file_token: str | None) -> Response:
    """Preserve the already-authorized capability when resolving a local file URL."""
    from urllib.parse import urlencode

    from src.infra.upload.access import file_access_url

    target = (
        url + "?" + urlencode({"file_token": file_token})
        if file_token
        else file_access_url(url, key)
    )
    return JSONResponse({"url": target}, headers={"Cache-Control": "private, no-store"})


async def get_private_capture_response(
    storage: Any, key: str, record: dict, *, thumb: bool = False
) -> Response:
    """The caller must have authorized this capture's owner and session first."""
    headers = {"Cache-Control": "private, no-store", "Vary": "Authorization"}
    if not storage.is_local and storage._config.public_bucket:
        raise AppError(ErrorCode.FILE_NOT_FOUND)
    if thumb:
        return await get_private_file_thumb_response(storage, key)
    if storage.is_local:
        path = storage.get_file_path(key)
        if not await run_long_blocking_io(_path_exists, path):
            raise AppError(ErrorCode.FILE_NOT_FOUND)
        return FileResponse(path=str(path), media_type=record["mime_type"], headers=headers)
    return StreamingResponse(
        storage.download_stream(key), media_type=record["mime_type"], headers=headers
    )


async def get_text_preview_response(
    storage: Any, key: str, records: Any, *, share=None
) -> Response | None:
    """The caller must authorize the primary file before resolving its resources."""
    _, content_type = await get_file_response_metadata(key, records)
    base_type = content_type.split(";", 1)[0]
    xml_urls = base_type in {"image/svg+xml", "application/xhtml+xml"}
    if not xml_urls and base_type not in {
        "text/html",
        "text/markdown",
        "text/css",
        "text/javascript",
        "application/javascript",
    }:
        return None
    record = await records.find_by_key(key)
    owner_id = record.get("uploaded_by") if record else None
    if not owner_id:
        from src.infra.revealed_file.storage import get_revealed_file_storage

        revealed_storage = get_revealed_file_storage()
        revealed = await revealed_storage.collection.find_one({"file_key": key})
        if not revealed and key.startswith("revealed_projects/") and key.count("/") >= 2:
            root = "/".join(key.split("/", 2)[:2])
            revealed = await revealed_storage.collection.find_one(
                {"file_key": root, "source": "reveal_project"}
            )
        owner_id = revealed.get("user_id") if revealed else None
    if not owner_id:
        return None
    from src.infra.upload.shared_files import read_authorized_file_text

    content = await read_authorized_file_text(
        storage, key, owner_id, share=share, xml_urls=xml_urls
    )
    headers = {"Cache-Control": "private, no-store", "Vary": "Authorization"}
    display_name = await resolve_file_display_name(
        key, records, user_id=owner_id, record=record if isinstance(record, dict) else None
    )
    if display_name:
        headers["X-Lambchat-Filename"] = encode_filename_header(display_name)
    return Response(
        content=content,
        media_type=content_type,
        headers=headers,
    )
