"""
WebSocket 路由

提供 WebSocket 连接用于实时任务通知。
"""

import asyncio
import json
from time import monotonic

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from src.api.deps import get_current_user_from_websocket
from src.infra.async_utils import run_blocking_io
from src.infra.logging import get_logger
from src.infra.websocket import get_connection_manager
from src.infra.websocket_rate_limiter import get_ws_rate_limiter
from src.kernel.errors import AppError

router = APIRouter()
logger = get_logger(__name__)


@router.websocket("/ws")
async def websocket_endpoint(
    websocket: WebSocket,
    token: str | None = Query(
        None, description="JWT token for authentication (optional if using Sec-WebSocket-Protocol)"
    ),
):
    """
    WebSocket 连接端点

    用于接收任务完成等实时通知。
    连接成功后需要保持，服务器会主动推送通知消息。

    认证方式（优先级）:
    1. Sec-WebSocket-Protocol: 推荐，格式 "bearer <token>"
    2. URL query参数: token=<token>

    消息格式:
    - task:complete: 任务完成通知
        {
            "type": "task:complete",
            "data": {
                "session_id": "xxx",
                "run_id": "xxx",
                "status": "completed" | "failed",
                "message": "可选的完成消息"
            }
        }
    """
    # 获取客户端 IP
    client_ip = websocket.client.host if websocket.client else "unknown"
    logger.info(f"[WebSocket] Connection from {client_ip}")

    # 检查速率限制
    rate_limiter = get_ws_rate_limiter()
    allowed, ttl = await rate_limiter.check(client_ip)
    if not allowed:
        logger.warning(f"[WebSocket] IP {client_ip} blocked, TTL={ttl}s")
        try:
            await websocket.close(code=4003, reason="rate_limited")
        except Exception as e:
            logger.debug("[WebSocket] 关闭连接失败 (rate limit): %s", e)
        return

    # 认证方式（按优先级）:
    # 1. URL query参数: /ws?token=xxx
    # 2. 连接后首条消息: {"type": "auth", "token": "xxx"}
    auth_token = token
    needs_accept = False

    # 验证 token 并获取用户
    try:
        if not auth_token:
            # 先接受WebSocket连接
            await websocket.accept()
            needs_accept = True
            # 等待客户端发送首条认证消息
            logger.info("[WebSocket] Waiting for auth message from client")
            try:
                auth_message = await asyncio.wait_for(websocket.receive_text(), timeout=15)
                auth_data = await run_blocking_io(json.loads, auth_message)
                if auth_data.get("type") == "auth":
                    auth_token = auth_data.get("token")
                    logger.debug("[WebSocket] Received auth from message")
            except Exception as e:
                logger.warning(f"[WebSocket] Failed to receive auth: {e}")
                raise ValueError("Authentication required")

        if not auth_token:
            raise ValueError("No token provided")

        user = await get_current_user_from_websocket(auth_token)
        logger.info(f"[WebSocket] Auth successful: user_id={user.sub}")

        # 认证成功，重置限速
        await rate_limiter.reset(client_ip)

        # 如果还没有accept（URL有token的情况），现在accept
        if not needs_accept:
            await websocket.accept()

        # Send auth confirmation to client
        auth_ok = await run_blocking_io(json.dumps, {"type": "auth:ok"})
        await websocket.send_text(auth_ok)
    except WebSocketDisconnect:
        logger.info("[WebSocket] Client disconnected during auth")
        return
    except Exception as e:
        if isinstance(e, AppError) and e.http_status >= 500:
            await websocket.close(code=1013, reason="service_unavailable")
            return
        logger.warning("[WebSocket] Auth failed from %s: %s", client_ip, type(e).__name__)
        should_block, _ = await rate_limiter.record_failure(client_ip)
        # close reason 用稳定错误码（前端按码翻译）
        reason = "rate_limited" if should_block else "unauthorized"
        try:
            await websocket.close(code=4001, reason=reason)
        except Exception as e:
            logger.debug("[WebSocket] 关闭连接失败 (auth failed): %s", e)
        return

    manager = get_connection_manager()
    user_id = user.sub

    await manager.connect(websocket, user_id, accept=False)
    logger.info(f"[WebSocket] Connected: user_id={user_id}")

    try:
        next_auth_check = monotonic() + 15
        while True:
            try:
                raw_message = await asyncio.wait_for(
                    websocket.receive_text(), timeout=max(0, next_auth_check - monotonic())
                )
            except TimeoutError:
                raw_message = None
            if raw_message is not None:
                try:
                    parsed = json.loads(raw_message)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict) and parsed.get("type") == "ping":
                    await websocket.send_text('{"type":"pong"}')
            if monotonic() < next_auth_check:
                continue
            try:
                refreshed = await get_current_user_from_websocket(auth_token)
                if refreshed.sub != user_id:
                    raise ValueError("Socket identity changed")
            except Exception as error:
                if isinstance(error, AppError) and error.http_status >= 500:
                    await websocket.close(code=1013, reason="service_unavailable")
                else:
                    await websocket.close(code=4001, reason="unauthorized")
                break
            next_auth_check = monotonic() + 15

    except WebSocketDisconnect:
        logger.info(f"[WebSocket] Disconnected: user_id={user_id}")
    except Exception as e:
        logger.error(f"[WebSocket] Error: {e}")
    finally:
        await manager.disconnect(websocket, user_id)
        logger.info(f"[WebSocket] Cleaned up: user_id={user_id}")
