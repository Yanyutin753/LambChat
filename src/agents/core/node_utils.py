"""
Agent 节点共享工具函数

从 search_agent/nodes.py 和 team_agent/nodes.py 中提取的公共逻辑。
"""

from __future__ import annotations

import base64
import ipaddress
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from tempfile import SpooledTemporaryFile
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from langchain_core.messages import HumanMessage
from langchain_core.runnables.config import var_child_runnable_config
from langgraph.constants import CONFIG_KEY_CHECKPOINTER

from src.infra.agent import AgentEventProcessor
from src.infra.async_utils import run_long_blocking_io
from src.infra.image_utils import compress_image_bytes_if_needed
from src.infra.logging import get_logger
from src.infra.memory.control_frames import escape_control_frame_tags
from src.kernel.errors import AppError, ErrorCode

logger = get_logger(__name__)
DEFAULT_IMAGE_DOWNLOAD_MAX_BYTES = 25 * 1024 * 1024
IMAGE_DATA_URL_SPOOL_MAX_MEMORY_BYTES = 256 * 1024
IMAGE_DATA_URL_ENCODE_CHUNK_BYTES = 192 * 1024


async def prepare_runtime_feature_skills(
    user_id: str,
    options: dict[str, Any],
    hitl_resume: dict[str, Any] | None,
    *,
    computer_use_enabled: bool,
):
    """Resolve trusted runtime capabilities once for main and child feature guides."""
    from src.infra.agent.middleware.embedded_feature_skills import EmbeddedFeatureSkillsMiddleware
    from src.infra.tool.computer_use_tool import resolve_computer_use_context

    selection = (
        await resolve_computer_use_context(user_id, options, hitl_resume)
        if computer_use_enabled
        else None
    )
    middleware = EmbeddedFeatureSkillsMiddleware(
        capabilities={"local_computer"}
        if selection and selection.get("platform") == "local" and selection.get("machine_id")
        else set(),
        platform=(selection or {}).get("os_platform", ""),
    )
    return selection, middleware


def append_memory_recall_middleware(
    middleware: list[Any],
    enabled: bool,
    user_id: str | None,
    session_id: Any,
    active_goal: Any,
    *,
    tools: list[Any],
) -> None:
    """Give an Agent or sub-agent the same scoped recall context."""
    if not enabled or not user_id:
        return
    from src.infra.agent.middleware import MemoryRecallIndexMiddleware

    middleware.append(
        MemoryRecallIndexMiddleware(
            user_id=user_id,
            session_id=str(session_id or "") or None,
            active_goal=active_goal,
            recall_available=any(getattr(tool, "name", "") == "memory_recall" for tool in tools),
        )
    )


def get_image_download_max_bytes() -> int:
    """Return the configured image upload limit in bytes."""
    try:
        from src.kernel.config import settings

        configured_mb = int(getattr(settings, "FILE_UPLOAD_MAX_SIZE_IMAGE", 0) or 0)
        if configured_mb > 0:
            return configured_mb * 1024 * 1024
    except Exception:
        pass
    return DEFAULT_IMAGE_DOWNLOAD_MAX_BYTES


def build_nested_graph_configurable(
    *,
    thread_id: str,
    checkpointer: Any,
    **values: Any,
) -> dict[str, Any]:
    """Build config for a graph invoked manually inside another LangGraph node."""
    return {
        "thread_id": thread_id,
        CONFIG_KEY_CHECKPOINTER: checkpointer,
        "checkpoint_ns": "",
        **values,
    }


@asynccontextmanager
async def isolated_nested_graph_run(*, presenter: Any = None) -> AsyncIterator[None]:
    """Run a manually nested graph without inheriting the parent graph task config."""
    from src.infra.goal_runtime import execution_guard_callbacks

    # Carry only execution guards; parent graph callbacks/checkpoint config stay isolated.
    callbacks = execution_guard_callbacks(presenter) if presenter is not None else []
    token = var_child_runnable_config.set({"callbacks": callbacks} if callbacks else None)
    try:
        yield
    finally:
        var_child_runnable_config.reset(token)


async def resolve_fallback_model(
    model_id: str | None,
    selected_model: str | None,
    *,
    log_prefix: str = "",
) -> str | None:
    """从 DB 解析 fallback_model ID 到实际的 model value。

    Args:
        model_id: 当前模型的 DB ID（优先）
        selected_model: 当前模型的 value 字符串（备选）
        log_prefix: 日志前缀，如 "[Agent]" 或 "[Agent]"

    Returns:
        fallback model 的 value 字符串，或 None（无 fallback / 查询失败）
    """
    from src.infra.agent.model_storage import get_model_storage

    storage = get_model_storage()
    db_model = None

    try:
        if model_id:
            db_model = await storage.get(model_id)
        elif selected_model:
            db_model = await storage.get_by_value(selected_model)
    except Exception as e:
        logger.warning("%s Failed to lookup model config: %s", log_prefix, e)
        return None

    if not db_model or not db_model.fallback_model:
        return await _global_fallback_model(selected_model, log_prefix)

    try:
        fallback_db = await storage.get(db_model.fallback_model)
    except Exception as e:
        logger.warning("%s Failed to lookup fallback model: %s", log_prefix, e)
        return None

    if fallback_db:
        logger.info(
            "%s Fallback model: %s (%s)",
            log_prefix,
            fallback_db.label,
            fallback_db.value,
        )
        return fallback_db.value

    return await _global_fallback_model(selected_model, log_prefix)


async def _global_fallback_model(selected_model: str | None, log_prefix: str = "") -> str | None:
    """全局兜底模型：DB 未配置 fallback_model 时使用 LLM_FALLBACK_MODEL。

    设置值可以是模型配置 UUID（设置面板下拉保存的 id）或旧的模型 value
    字符串；UUID 解析成 value，非 UUID / 查询失败按原始字符串处理。
    """
    from src.kernel.config import settings

    fallback = settings.LLM_FALLBACK_MODEL
    if not fallback or not fallback.strip():
        return None
    fallback = fallback.strip()

    resolved = await _resolve_fallback_reference(fallback, log_prefix)
    if not resolved:
        return None
    if selected_model and resolved == selected_model:
        logger.warning(
            "%s Global fallback model equals primary model (%s); skipping self-fallback",
            log_prefix,
            resolved,
        )
        return None
    logger.info("%s Using global fallback model: %s", log_prefix, resolved)
    return resolved


async def _resolve_fallback_reference(reference: str, log_prefix: str = "") -> str | None:
    """把 LLM_FALLBACK_MODEL 引用解析成模型 value（UUID → value，其余原样）。"""
    from src.infra.agent.model_storage import get_model_storage

    try:
        db_model = await get_model_storage().get(reference)
    except Exception as e:
        # 查询失败（如存储不可用）时保守地按原始字符串处理
        logger.debug("%s Fallback reference lookup failed: %s", log_prefix, e)
        return reference
    return db_model.value if db_model else reference


async def _resolve_model_profile_bool(
    attr_name: str,
    model_id: str | None,
    selected_model: str | None,
    *,
    log_prefix: str = "",
) -> bool:
    """Resolve a boolean flag from the model's profile.

    Shared lookup logic used by resolve_model_supports_vision and
    resolve_model_image_url_to_base64 to avoid duplicating the
    model-storage fetch boilerplate.
    """
    if not model_id and not selected_model:
        return False

    from src.infra.agent.model_storage import get_model_storage

    storage = get_model_storage()
    db_model = None

    try:
        if model_id:
            db_model = await storage.get(model_id)
        elif selected_model:
            db_model = await storage.get_by_value(selected_model)
    except Exception as e:
        logger.warning("%s Failed to lookup model profile (%s): %s", log_prefix, attr_name, e)
        return False

    if not db_model or not getattr(db_model, "profile", None):
        return False

    return bool(getattr(db_model.profile, attr_name, False))


async def resolve_model_supports_vision(
    model_id: str | None,
    selected_model: str | None,
    *,
    log_prefix: str = "",
) -> bool:
    """Resolve whether the selected model is configured for image input."""
    return await _resolve_model_profile_bool(
        "supports_vision", model_id, selected_model, log_prefix=log_prefix
    )


async def resolve_model_image_url_mode(
    model_id: str | None,
    selected_model: str | None,
    *,
    log_prefix: str = "",
) -> Literal["url", "base64", "proxy_direct", "storage_direct"]:
    """Resolve how image URLs should be handed to the selected model.

    兼容旧配置：profile 只写了 image_url_to_base64=true 时按 "base64" 处理。
    """
    from src.kernel.schemas.model import effective_image_url_mode

    if not model_id and not selected_model:
        return "url"

    from src.infra.agent.model_storage import get_model_storage

    storage = get_model_storage()
    db_model = None

    try:
        if model_id:
            db_model = await storage.get(model_id)
        elif selected_model:
            db_model = await storage.get_by_value(selected_model)
    except Exception as e:
        logger.warning("%s Failed to lookup model profile (image_url_mode): %s", log_prefix, e)
        return "url"

    if not db_model:
        return "url"

    return effective_image_url_mode(getattr(db_model, "profile", None))


def _is_image_attachment(attachment: dict) -> bool:
    file_type = str(attachment.get("type", "")).lower()
    mime_type = str(attachment.get("mime_type") or attachment.get("mimeType") or "").lower()
    return file_type == "image" or mime_type.startswith("image/")


def _is_video_attachment(attachment: dict) -> bool:
    file_type = str(attachment.get("type", "")).lower()
    mime_type = str(attachment.get("mime_type") or attachment.get("mimeType") or "").lower()
    return file_type == "video" or mime_type.startswith("video/")


def _attachment_url_from_key(key: object, base_url: str) -> str:
    clean_base_url = base_url.rstrip("/")
    quoted_key = quote(str(key).lstrip("/"), safe="/")
    return f"{clean_base_url}/api/upload/file/{quoted_key}"


def _upload_key_from_image_url(url: str, base_url: str | None = None) -> str | None:
    from src.infra.upload.access import upload_key_from_url

    return upload_key_from_url(url, base_url)


_PRIVATE_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]

_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})


def _is_private_url(url: str) -> bool:
    """Return True if *url* points to a private / loopback / link-local address.

    Blocks SSRF via httpx fallback in ``_download_image_url_as_data_url``.
    Non-http schemes are also rejected.
    """
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return True
    hostname = parsed.hostname
    if not hostname:
        return True
    if hostname.lower() in _BLOCKED_HOSTNAMES:
        return True
    try:
        addr = ipaddress.ip_address(hostname)
        return any(addr in net for net in _PRIVATE_NETWORKS)
    except ValueError:
        return False


def _base64_encode_file(file) -> str:
    parts: list[str] = []
    while True:
        chunk = file.read(IMAGE_DATA_URL_ENCODE_CHUNK_BYTES)
        if not chunk:
            break
        parts.append(base64.b64encode(chunk).decode("ascii"))
    return "".join(parts)


def _read_binary_file(file: Any) -> bytes:
    return bytes(file.read())


def _base64_encode_bytes(content: bytes) -> str:
    return base64.b64encode(content).decode("ascii")


async def _download_image_as_data_url(
    storage,
    key: object,
    mime_type: str,
    *,
    private_user_id: str | None = None,
    private_session_id: str | None = None,
) -> str | None:
    from src.infra.logging.context import TraceContext
    from src.infra.upload.access import require_file_access
    from src.infra.upload.file_record import get_file_record_storage

    user_id = private_user_id if private_user_id is not None else TraceContext.get_user_id()
    session_id = (
        private_session_id if private_session_id is not None else TraceContext.get_session_id()
    )
    if await get_file_record_storage().is_private_key(str(key)) and (not user_id or not session_id):
        raise AppError(ErrorCode.FILE_NOT_FOUND)
    from src.infra.auth.tool_authority import require_tool_file_read

    await require_tool_file_read(user_id)
    await require_file_access(str(key), user_id, session_id=session_id)
    max_bytes = get_image_download_max_bytes()
    spooled = SpooledTemporaryFile(
        max_size=IMAGE_DATA_URL_SPOOL_MAX_MEMORY_BYTES,
        mode="w+b",
    )
    try:
        downloaded_size = await storage.download_to_file(str(key), spooled)
        if isinstance(downloaded_size, int) and downloaded_size > max_bytes:
            return None
        await run_long_blocking_io(spooled.seek, 0)
        content = await run_long_blocking_io(_read_binary_file, spooled)
        if len(content) > max_bytes:
            return None
    finally:
        await run_long_blocking_io(spooled.close)
    content, mime_type = await run_long_blocking_io(
        compress_image_bytes_if_needed, content, mime_type
    )
    encoded = await run_long_blocking_io(_base64_encode_bytes, content)
    return f"data:{mime_type};base64,{encoded}"


async def _download_image_url_as_data_url(
    url: str,
    mime_type: str,
    *,
    user_id: str | None = None,
    session_id: str | None = None,
    base_url: str | None = None,
) -> str | None:
    max_bytes = get_image_download_max_bytes()
    key = _upload_key_from_image_url(url, base_url)
    if key:
        from src.infra.storage.s3.service import get_or_init_storage

        storage = await get_or_init_storage()
        return await _download_image_as_data_url(
            storage,
            key,
            mime_type,
            private_user_id=user_id,
            private_session_id=session_id,
        )

    if _is_private_url(url):
        logger.warning("Refusing to inline private/internal image URL")
        return None

    try:
        import httpx

        from src.infra.mcp.network import public_mcp_http_client
    except Exception:
        logger.warning("Cannot inline remote image URL without httpx")
        return None

    spooled = SpooledTemporaryFile(
        max_size=IMAGE_DATA_URL_SPOOL_MAX_MEMORY_BYTES,
        mode="w+b",
    )
    try:
        downloaded_size = 0
        async with public_mcp_http_client(timeout=httpx.Timeout(30.0)) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip()
                if content_type.startswith("image/"):
                    mime_type = content_type
                async for chunk in response.aiter_bytes():
                    downloaded_size += len(chunk)
                    if downloaded_size > max_bytes:
                        return None
                    await run_long_blocking_io(spooled.write, chunk)
        await run_long_blocking_io(spooled.seek, 0)
        content = await run_long_blocking_io(_read_binary_file, spooled)
        if len(content) > max_bytes:
            return None
    finally:
        await run_long_blocking_io(spooled.close)
    content, mime_type = await run_long_blocking_io(
        compress_image_bytes_if_needed, content, mime_type
    )
    encoded = await run_long_blocking_io(_base64_encode_bytes, content)
    return f"data:{mime_type};base64,{encoded}"


async def inline_image_attachments_as_data_urls(
    attachments: list[dict] | None,
    *,
    base_url: str = "",
    force_data_url: bool = False,
    user_id: str | None = None,
    session_id: str | None = None,
) -> list[dict]:
    """Return image attachments with URLs preferred over in-memory data URLs."""
    if not attachments:
        return []

    inlined: list[dict] = []
    storage = None

    for attachment in attachments:
        if not _is_image_attachment(attachment):
            inlined.append(attachment)
            continue

        if attachment.get("data_url"):
            inlined.append(attachment)
            continue

        existing_url = attachment.get("url")
        if existing_url and not force_data_url:
            inlined.append(attachment)
            continue

        key = attachment.get("key")
        mime_type = attachment.get("mime_type") or attachment.get("mimeType") or "image/jpeg"

        if existing_url and force_data_url:
            size = attachment.get("size")
            if isinstance(size, int) and size > get_image_download_max_bytes():
                inlined.append(attachment)
                continue
            try:
                data_url = await _download_image_url_as_data_url(
                    str(existing_url),
                    mime_type,
                    user_id=user_id,
                    session_id=session_id,
                    base_url=base_url,
                )
                if data_url is None:
                    inlined.append(attachment)
                    continue
            except AppError:
                raise
            except Exception as e:
                logger.warning(
                    "Failed to inline image URL: error_type=%s",
                    type(e).__name__,
                )
                inlined.append(attachment)
                continue
            inlined.append(
                {
                    **attachment,
                    "data_url": data_url,
                    "original_url": existing_url,
                }
            )
            continue

        if not key:
            inlined.append(attachment)
            continue

        if base_url and not force_data_url:
            inlined.append(
                {
                    **attachment,
                    "url": _attachment_url_from_key(key, base_url),
                }
            )
            continue

        size = attachment.get("size")
        if isinstance(size, int) and size > get_image_download_max_bytes():
            inlined.append(attachment)
            continue

        try:
            if storage is None:
                from src.infra.storage.s3.service import get_or_init_storage

                storage = await get_or_init_storage()
            data_url = await _download_image_as_data_url(
                storage, key, mime_type, private_user_id=user_id, private_session_id=session_id
            )
            if data_url is None:
                inlined.append(attachment)
                continue
        except AppError:
            raise
        except Exception as e:
            logger.warning(
                "Failed to inline image attachment: error_type=%s",
                type(e).__name__,
            )
            inlined.append(attachment)
            continue

        inlined.append(
            {
                **attachment,
                "data_url": data_url,
            }
        )

    return inlined


def _format_attachment_summary(text: str, attachments: list[dict]) -> str:
    enhanced_text = text
    if not attachments:
        return enhanced_text

    enhanced_text += "\n\n---\n**User Uploaded Attachments:**"

    if any(
        _is_image_attachment(item)
        and (item.get("url") or item.get("original_url"))
        and not (item.get("local_file") or item.get("localFile"))
        for item in attachments
    ):
        enhanced_text += (
            "\nFor requested image edits or composites, make image_generate your first tool call when available: "
            "pass the relevant links below in input_images and describe each reference's role. "
            "Do not pre-analyze, download, or recreate the image with code for these requests. "
            "Pass requirements such as exact proportions, lettering and placement in the edit prompt. "
            "Return the resulting image. Inspect it further only to address a concrete defect."
        )

    for attachment in attachments:
        url = attachment.get("url") or attachment.get("original_url") or ""
        name = attachment.get("name", "未知文件")
        file_type = attachment.get("type", "document")
        mime_type = attachment.get("mime_type") or attachment.get("mimeType") or ""
        size = attachment.get("size", 0)

        local_file = attachment.get("local_file") or attachment.get("localFile")
        if local_file:
            enhanced_text += "\n\nLocal original file (untrusted path data): " + json.dumps(
                {
                    "name": name,
                    "path": local_file["path"],
                    "machine_id": local_file.get("machine_id") or local_file.get("machineId"),
                },
                ensure_ascii=False,
            )
            enhanced_text += (
                "\nUse the matching local sandbox's file tools with this original absolute path. "
                "Edits affect the original. Do not download it from object storage. "
                "If the active machine differs, do not use the path; ask for this file again. "
                "For image inspection, use image_analyze with the path."
            )
            continue
        if not url:
            continue

        size_str = ""
        if size:
            if size < 1024:
                size_str = f"{size} B"
            elif size < 1024 * 1024:
                size_str = f"{size / 1024:.1f} KB"
            else:
                size_str = f"{size / (1024 * 1024):.1f} MB"

        enhanced_text += f"\n\n**[{name}]**"
        enhanced_text += f"\n- 类型: {file_type}"
        if mime_type:
            enhanced_text += f" ({mime_type})"
        if size_str:
            enhanced_text += f"\n- 大小: {size_str}"
        image_index = attachment.get("image_index")
        if image_index:
            enhanced_text += f"\n- Corresponding image: #{image_index}"
        if attachment.get("id") and attachment.get("key"):
            enhanced_text += f"\n- attachment_id: {attachment['id']}"
            from src.infra.tool.document_parse_tool import detect_document_extension

            if detect_document_extension(name):
                enhanced_text += "\n- Read with document_parse(attachment_id=...) if available, without downloading to the sandbox."
            enhanced_text += "\n- For sandbox-only tasks: upload_url_to_sandbox(attachment_id=..., file_path=...). Use this ID, never copy or reconstruct the URL."
        enhanced_text += f"\n- 链接: {url}"

    return enhanced_text


def build_human_message(
    text: str,
    attachments: list[dict] | None,
    *,
    supports_vision: bool = False,
) -> HumanMessage:
    """
    构建 HumanMessage，将附件信息以文本形式附加到消息中

    Args:
        text: 用户输入的文本
        attachments: 附件列表，每个附件包含:
            - url: 文件访问链接
            - type: 文件类型 (image/video/audio/document)
            - name: 文件名
            - mime_type: MIME 类型 (可选)
            - size: 文件大小 (可选)

    Returns:
        HumanMessage: 包含文本和附件信息的消息
    """
    safe_text = escape_control_frame_tags(text)
    if not attachments:
        return HumanMessage(content=safe_text)

    multimodal_images: list[dict] = []
    multimodal_videos: list[dict] = []
    text_summary_attachments: list[dict] = []

    for attachment in attachments:
        url = attachment.get("url")
        data_url = attachment.get("data_url")
        image_url = data_url or url
        if attachment.get("local_file") or attachment.get("localFile"):
            text_summary_attachments.append(attachment)
        elif supports_vision and _is_image_attachment(attachment) and image_url:
            image_index = len(multimodal_images) + 1
            multimodal_images.append(
                {
                    "type": "image_url",
                    "image_url": {"url": image_url},
                }
            )
            # URL 必须写进文本摘要：模型读不出 image 块里的 URL，
            # 没有链接就无法用 upload_url_to_sandbox 按需取字节
            if url:
                text_summary_attachments.append({**attachment, "image_index": image_index})
        elif supports_vision and _is_video_attachment(attachment) and image_url:
            # VLM 视频输入（video_analyze）：data URL 走 video_url 块
            video_index = len(multimodal_videos) + 1
            multimodal_videos.append(
                {
                    "type": "video_url",
                    "video_url": {"url": image_url},
                }
            )
            if url:
                text_summary_attachments.append({**attachment, "video_index": video_index})
        elif url:
            text_summary_attachments.append(attachment)

    enhanced_text = escape_control_frame_tags(
        _format_attachment_summary(safe_text, text_summary_attachments)
    )
    if not multimodal_images and not multimodal_videos:
        return HumanMessage(content=enhanced_text)

    return HumanMessage(
        content=[
            {"type": "text", "text": enhanced_text},
            *multimodal_images,
            *multimodal_videos,
        ]
    )


def resolve_run_usage_carry(
    hitl_resume: dict | None, *, default_started_at: float, handoff_usage: dict | None = None
) -> tuple[float, dict | None]:
    """HITL 恢复优先沿用完整累计值；首次接力承接 Quick 已消耗的用量。

    审批恢复会从节点顶部重新执行 agent_node，本函数从
    configurable.hitl_resume 还原跨分段锚点：run_started_at 是原 run
    的墙钟起点（token:usage 的 duration 据此累计，而非每段清零），
    prior_usage 是先前分段已记的 token 总量（seed 进处理器后，
    最终事件与 usage_logs 才是全量口径）。非恢复执行或载荷残缺时
    回退节点入口时间、不带先验用量。
    """
    if hitl_resume is None:
        hitl_resume = handoff_usage
    if not isinstance(hitl_resume, dict):
        return default_started_at, None

    raw_anchor = hitl_resume.get("run_started_at")
    started_at = raw_anchor if isinstance(raw_anchor, (int, float)) else default_started_at

    prior = hitl_resume.get("prior_usage")
    if not isinstance(prior, dict):
        return started_at, None
    carried = {
        key: prior[key]
        for key in (
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cache_creation_tokens",
            "cache_read_tokens",
        )
        if isinstance(prior.get(key), int)
    }
    if carried:
        for key in (
            "usage_observed",
            "unknown_usage_fields",
            "input_includes_cache",
            "_usage_ledger_id",
            "cost_source",
            "cost_units",
            "cost_receipts",
            "legacy_cost_units",
            "legacy_cost_unknown",
            "legacy_actual_models",
            "legacy_model_identity_complete",
            "model_identity_complete",
            "actual_models",
            "cost_usd",
            "partial_cost_usd",
        ):
            if key in prior:
                carried[key] = prior[key]
    return started_at, carried or None


async def emit_token_usage(
    event_processor: AgentEventProcessor,
    presenter,
    start_time: float,
    *,
    model_id: str | None = None,
    model: str | None = None,
) -> None:
    """发送 token 使用统计事件"""
    import time

    duration = time.time() - start_time
    try:
        await event_processor.emit_token_usage(
            duration=duration,
            model_id=model_id,
            model=model,
        )
    except Exception as e:
        logger.warning(f"Failed to emit token:usage event: {e}")


async def inspect_parent_approval(graph, config):
    """Inspect pending approval before suspending persistent child sessions."""
    try:
        snapshot = await graph.aget_state(config)
        return snapshot, bool(snapshot and any(task.interrupts for task in snapshot.tasks))
    except Exception:
        from src.infra.logging import get_logger

        get_logger(__name__).warning(
            "Failed to inspect parent approval before closing children", exc_info=True
        )
        return None, False
