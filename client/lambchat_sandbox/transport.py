"""SSE 通道传输：连接 / 帧解析 / 结果回传 / offline / 退避计算。

- 服务端契约（M1 真机实测）：``GET /api/sandbox/channel`` 返回 SSE，
  帧 ``event: hello|tool_call`` + ``data: <单行 JSON>``，注释行 ``: heartbeat`` 作心跳；
  ``POST /api/sandbox/results/{call_id}`` body ``{"stage","status","stdout","stderr","exit_code","error"}``；
  ``POST /api/sandbox/offline`` 优雅下线（服务端 T7 补）。
- 401/403 抛 :class:`TransportAuthError`（不重连，需重新 login）；网络异常原样上抛，
  由调用方（daemon）捕获后按 :func:`backoff_delay` 重连——transport 只保证单连接语义。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from lambchat_sandbox import __version__
from lambchat_sandbox.config import server_origin
from lambchat_sandbox.platform import daemon_platform

BACKOFF_MAX_S = 60.0
BACKOFF_JITTER = 0.2  # ±20%

# 通道 SSE 的读超时（秒）：服务端每 15s 发 `: heartbeat`，45s = 3 次心跳
# 容错。后端重启/中间代理吞掉断开时连接会静默僵死——读超时把它判定为
# TransportError 进入退避重连，而不是永远挂在 read 上。
_CHANNEL_READ_TIMEOUT_S = 45.0
_CHANNEL_CONNECT_TIMEOUT_S = 10.0

# SSE 通道 asyncio 级探活与休眠唤醒检测：
# - 服务端每 15s 推 `: heartbeat`，仅依赖 httpx/httpcore 底层 socket 超时在
#   系统休眠（macOS/Linux monotonic 暂停）或代理持续滴空行时无法及时判定断链；
# - 周期性检查单调时钟空闲时长 + 墙钟前跳，唤醒后立即重建通道，不白等 45s+。
_STREAM_WATCHDOG_POLL_S = 5.0
_SLEEP_JUMP_THRESHOLD_S = 15.0
_SLEEP_WALL_IDLE_THRESHOLD_S = 30.0
_CLOSE_TIMEOUT_S = 5.0


def _wall_time() -> float:
    return time.time()


def _monotonic_time() -> float:
    return time.monotonic()


# hello 阶段独立超时（秒）：健康服务端建连即发 hello（毫秒级），迟迟不到
# 说明帧被断联通道吞掉（滚动发布切换/代理僵死）。不等 45s 读超时，快速
# 失败进退避重连，把 daemon 掉线窗口从分钟级压到秒级（2026-09-09 生产断联
# 实测：hello 丢失的连接挂满 45s 才重连）。
_HELLO_TIMEOUT_S = 12.0

# 结果回传/offline 通知的 per-request 超时（秒）。client 全局 timeout=None 是给
# SSE 长连接用的（心跳流不能被读超时切断），POST 沿用同一默认时服务端半死会让
# 回传永久挂起，拖垮 daemon 主循环。
POST_TIMEOUT_S = 10.0

AUTH_STATUSES = frozenset({401, 403})

_StreamCM = contextlib.AbstractAsyncContextManager[httpx.Response]


class TransportError(Exception):
    """通道传输失败（非认证）。"""


class ResultRejectedError(TransportError):
    """The server rejected this call assignment; keep the channel connected."""


class TransportAuthError(TransportError):
    """PAT 失效或无权限（401/403）；调用方不应重连，应提示重新 login。"""


class UpdateRequiredError(TransportError):
    """服务端 426 版本门拒连（body 错误码 ``daemon_version_unsupported``）。

    daemon 版本低于 ``SANDBOX_MIN_DAEMON_VERSION``：调用方应提示升级
    （``lambchat_sandbox update``）并停机退出——退避重连没有意义，版本
    不会自己变新。异常串携带服务端 message。
    """


@dataclass
class ToolCall:
    """一条 tool_call 帧（data 单行 JSON 的结构化形态）。"""

    call_id: str
    op: str
    payload: dict[str, Any]
    timeout: float


def backoff_delay(attempt: int, *, rand: random.Random | None = None) -> float:
    """第 attempt 次重试（1-based）的退避秒数：基线 1,2,4,... 封顶 60，±20% 抖动。

    rand 供测试注入随机源/seed；默认每次新建系统熵种子。
    """
    exponent = min(max(1, attempt) - 1, 6)  # 2^6=64 已越过 60 封顶，同时避免大指数溢出
    base = min(BACKOFF_MAX_S, 2.0**exponent)
    r = rand if rand is not None else random.Random()
    return base * (1.0 + r.uniform(-BACKOFF_JITTER, BACKOFF_JITTER))


@dataclass
class _Frame:
    event: str
    data: str


class _FrameParser:
    """SSE 行级解析状态机：喂数据一行，帧完成（空行）时产出一帧。

    - 注释行（``: heartbeat``）与未知字段（id:/retry: 等）忽略；
    - ``data:`` 多行按 SSE 规范以 ``\\n`` 拼接（M1 服务端实发单行）；
    - 只有 event 与 data 齐备的帧才会产出，残缺帧在空行处静默丢弃。
    """

    def __init__(self) -> None:
        self._event: str | None = None
        self._data: list[str] = []

    def feed(self, line: str) -> _Frame | None:
        if line == "":
            frame = None
            if self._event is not None and self._data:
                frame = _Frame(event=self._event, data="\n".join(self._data))
            self._event = None
            self._data = []
            return frame
        if line.startswith(":"):
            return None
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "event" and value:
            self._event = value
        elif field == "data":
            self._data.append(value)
        return None


class ChannelClient:
    """单连接 SSE 通道客户端 + 结果回传。

    ``connect()`` 返回 ``(hello_data, async_iterator)``：hello 帧先读到并直接回传，
    之后迭代器只产出 :class:`ToolCall`。连接生命周期绑定在该迭代器上——
    迭代完毕或提前 ``aclose()`` 时关闭底层流。
    """

    def __init__(
        self,
        server_url: str,
        pat: str,
        *,
        confirm_policy: str = "",
        machine_id: str = "",
        machine_name: str = "",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        server_origin(server_url)
        self._base = server_url.rstrip("/")
        self._pat = pat
        self._confirm_policy = confirm_policy
        self._machine_id = machine_id
        self._machine_name = machine_name
        self._client = (
            client
            if client is not None
            else httpx.AsyncClient(
                verify=True,
                follow_redirects=False,
                timeout=httpx.Timeout(
                    connect=_CHANNEL_CONNECT_TIMEOUT_S,
                    read=_CHANNEL_READ_TIMEOUT_S,
                    write=30.0,
                    pool=30.0,
                ),
            )
        )

    async def connect(self) -> tuple[dict[str, Any], AsyncIterator[ToolCall]]:
        """建立 SSE 通道，读到 hello 帧后返回 (hello 数据, tool_call 迭代器)。

        URL 携带 ``?version={__version__}&platform={归一平台}``：客户端版本与
        平台随每次建连上报（服务端访问日志与注册表均可见）——平台是服务端
        文件命令生成分支（M4 T3）的依据，与版本同链路扩展；``confirm_policy``
        （all/commands/none）是服务端统一确认门的策略来源，随连接上报进
        注册表第四段（空值省略参数，服务端按未上报归 all 保守确认）；
        ``machine_id``/``machine_name``（多机 daemon）是注册表按机器分槽的
        主键与展示名，空值省略参数——服务端按 legacy 单机路径兼容。
        """
        policy_param = (
            f"&confirm_policy={quote(self._confirm_policy)}" if self._confirm_policy else ""
        )
        machine_params = (
            f"&machine_id={quote(self._machine_id)}&machine_name={quote(self._machine_name)}"
            if self._machine_id
            else ""
        )
        cm = self._client.stream(
            "GET",
            f"{self._base}/api/sandbox/channel"
            f"?version={quote(__version__)}&platform={quote(daemon_platform())}"
            f"{policy_param}{machine_params}",
            headers={"Authorization": f"Bearer {self._pat}", "Accept": "text/event-stream"},
            follow_redirects=False,
        )
        handshake_timeout = _CHANNEL_CONNECT_TIMEOUT_S + _HELLO_TIMEOUT_S
        try:
            async with asyncio.timeout(handshake_timeout):
                response = await cm.__aenter__()
        except TimeoutError:
            raise TransportError(
                f"channel: {handshake_timeout:.0f}s 内未完成建连握手（连接疑似僵死）"
            ) from None
        parser = _FrameParser()
        # 关键：整个连接生命周期只用这一个行生成器。hello 阶段推进它，
        # 之后把同一生成器交给 _iter_tool_calls 续读——对同一 Response 二次调用
        # aiter_lines() 在真实（不可重放）流上会抛 StreamConsumed。
        lines = response.aiter_lines()
        try:
            await _raise_for_status(response, "channel")
            hello: dict[str, Any] | None = None
            try:
                # hello 独立短超时：僵死连接（建连后首帧永不到达）快速失败
                async with asyncio.timeout(_HELLO_TIMEOUT_S):
                    async for line in lines:
                        frame = parser.feed(line)
                        if frame is None or frame.event != "hello":
                            continue
                        data = _parse_json_object(frame.data)
                        if data is not None:
                            hello = data
                            break
            except TimeoutError:
                raise TransportError(
                    f"channel: {_HELLO_TIMEOUT_S:.0f}s 内未收到 hello 帧（连接疑似僵死）"
                ) from None
            if hello is None:
                raise TransportError("SSE 通道在 hello 帧前关闭")
        except BaseException:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_CLOSE_TIMEOUT_S):
                    await cm.__aexit__(None, None, None)
            raise
        return hello, _LiveCallStream(self._iter_tool_calls(lines, parser), cm)

    async def _iter_tool_calls(
        self,
        lines: AsyncIterator[str],
        parser: _FrameParser,
    ) -> AsyncIterator[ToolCall]:
        async def _next_line() -> str:
            return await anext(lines)

        last_activity_mono = _monotonic_time()
        last_activity_wall = _wall_time()
        last_tick_mono = last_activity_mono
        last_tick_wall = last_activity_wall
        read_task: asyncio.Task[str] | None = None
        try:
            while True:
                if _monotonic_time() - last_activity_mono >= _CHANNEL_READ_TIMEOUT_S:
                    raise TransportError(
                        f"channel: {_CHANNEL_READ_TIMEOUT_S:.0f}s 内未收到心跳或事件（连接疑似僵死）"
                    )
                read_task = asyncio.create_task(_next_line())
                while not read_task.done():
                    remaining = _CHANNEL_READ_TIMEOUT_S - (_monotonic_time() - last_activity_mono)
                    poll = min(_STREAM_WATCHDOG_POLL_S, max(remaining, 0.001))
                    await asyncio.wait({read_task}, timeout=poll)
                    if read_task.done():
                        break
                    mono_now = _monotonic_time()
                    wall_now = _wall_time()
                    mono_idle = mono_now - last_activity_mono
                    wall_jump = (wall_now - last_tick_wall) - (mono_now - last_tick_mono)
                    last_tick_mono = mono_now
                    last_tick_wall = wall_now
                    if mono_idle >= _CHANNEL_READ_TIMEOUT_S:
                        raise TransportError(
                            f"channel: {_CHANNEL_READ_TIMEOUT_S:.0f}s 内未收到心跳或事件（连接疑似僵死）"
                        )
                    if (
                        wall_jump >= _SLEEP_JUMP_THRESHOLD_S
                        and (wall_now - last_activity_wall) >= _SLEEP_WALL_IDLE_THRESHOLD_S
                    ):
                        raise TransportError("channel: 检测到系统休眠唤醒，重建 SSE 通道")
                try:
                    line = read_task.result()
                except StopAsyncIteration:
                    read_task = None
                    break
                read_task = None
                frame = parser.feed(line)
                if line.startswith(":") or frame is not None:
                    last_activity_mono = _monotonic_time()
                    last_activity_wall = _wall_time()
                    last_tick_mono = last_activity_mono
                    last_tick_wall = last_activity_wall
                if frame is None or frame.event != "tool_call":
                    continue
                data = _parse_json_object(frame.data)
                if data is not None:
                    # A registered device must never accept an unscoped legacy command.
                    if self._machine_id and data.get("machine_id") != self._machine_id:
                        continue
                    if not self._machine_id and data.get("machine_id", "legacy") != "legacy":
                        continue
                call = _parse_tool_call(frame.data)
                if call is not None:
                    yield call
        finally:
            if read_task is not None and not read_task.done():
                read_task.cancel()
                with contextlib.suppress(BaseException):
                    async with asyncio.timeout(_CLOSE_TIMEOUT_S):
                        await read_task

    async def control_active(self, session_id: str, run_id: str) -> bool:
        response = await self._client.get(
            f"{self._base}/api/sandbox/control/status",
            params={"session_id": session_id, "run_id": run_id},
            headers=self._auth_headers(),
            follow_redirects=False,
            timeout=3.0,
        )
        if response.is_error:
            logging.getLogger(__name__).warning(
                "Desktop control authority HTTP %s", response.status_code
            )
        await _raise_for_status(response, "control_status")
        result = response.json()
        return isinstance(result, dict) and result.get("active") is True

    async def post_result(self, call_id: str, body: dict[str, Any]) -> None:
        """回传执行结果；body 中值为 None 的字段按契约剔除（exclude_none）。

        有 machine_id 时以 query 参数随行回传——服务端据此校验回传机与下发
        目标机一致（同用户多机防冒答）；不带只允许回传明确下发到 legacy 的调用。
        """
        machine_param = f"?machine_id={quote(self._machine_id)}" if self._machine_id else ""
        # Retry only the receipt, never the desktop operation that produced it.
        for attempt in range(2):
            try:
                response = await self._client.post(
                    f"{self._base}/api/sandbox/results/{quote(call_id, safe='')}{machine_param}",
                    json={k: v for k, v in body.items() if v is not None},
                    headers=self._auth_headers(),
                    follow_redirects=False,
                    timeout=POST_TIMEOUT_S,
                )
                break
            except httpx.RemoteProtocolError:
                if attempt or body.get("stage") not in {"ack", "done"}:
                    raise
                logging.getLogger(__name__).warning(
                    "Result response lost; retrying receipt once (call=%s, stage=%s)",
                    call_id,
                    body.get("stage"),
                )
        if response.status_code == 409 and body.get("stage") == "done":
            # A timed-out call loses its assignment; a late reply must not tear down SSE.
            with contextlib.suppress(ValueError):
                payload = response.json()
                detail = payload.get("detail") if isinstance(payload, dict) else None
                if isinstance(detail, dict) and detail.get("code") == "sandbox_result_mismatch":
                    return
        await _raise_for_status(response, "post_result")

    async def post_stream_result(
        self,
        call_id: str,
        frame_iter: "Iterable[tuple[int, bytes]]",
        *,
        deadline_s: float,
    ) -> None:
        """流式结果回传：整个结果装进一个 chunked POST 的**二进制帧** body。

        帧生成器是同步的（本地磁盘读，毫秒级），在异步生成器里逐帧编码产出
        即可——daemon 事件循环在流期间本来就没别的事做。数据帧是裸字节（无
        base64 膨胀、无逐块 JSON）。超时语义：write 每次 30s；read/pool 放宽
        到流截止（服务端消费完整个 body 才回响应，POST_TIMEOUT_S=10s 的常规
        上限对大文件必炸）。
        """
        from lambchat_sandbox import frames as frame_codec

        async def _frame_stream() -> AsyncIterator[bytes]:
            for ftype, payload in frame_iter:
                yield frame_codec.encode_frame(ftype, payload)

        machine_param = f"?machine_id={quote(self._machine_id)}" if self._machine_id else ""
        response = await self._client.post(
            f"{self._base}/api/sandbox/results/stream/{quote(call_id, safe='')}{machine_param}",
            content=_frame_stream(),
            headers={**self._auth_headers(), "Content-Type": "application/octet-stream"},
            follow_redirects=False,
            timeout=httpx.Timeout(
                connect=_CHANNEL_CONNECT_TIMEOUT_S,
                write=30.0,
                read=max(deadline_s, 30.0),
                pool=max(deadline_s, 30.0),
            ),
        )
        await _raise_for_status(response, "post_stream_result")

    def get_stream(
        self, call_id: str, *, deadline_s: float
    ) -> "contextlib.AbstractAsyncContextManager[AsyncIterator[bytes]]":
        """流式上传拉流：GET 一个 chunked 响应，异步逐块产出帧字节。

        返回异步上下文管理器（yield 字节迭代器）——daemon 在其内解析帧并
        落盘。read/pool 超时放宽到流截止（与 post_stream_result 同则）。
        """
        machine_param = f"?machine_id={quote(self._machine_id)}" if self._machine_id else ""
        cm = self._client.stream(
            "GET",
            f"{self._base}/api/sandbox/upload/{quote(call_id, safe='')}{machine_param}",
            headers=self._auth_headers(),
            follow_redirects=False,
            timeout=httpx.Timeout(
                connect=_CHANNEL_CONNECT_TIMEOUT_S,
                read=max(deadline_s, 30.0),
                write=30.0,
                pool=max(deadline_s, 30.0),
            ),
        )
        return _StreamStatusGuard(cm, "get_stream")

    async def post_offline(self) -> None:
        """优雅退出通知（服务端 offline 端点）。

        多机 daemon 必须带 machine_id——服务端据此定向注销本机；不带则走
        legacy 分支（查 legacy hash），多机注册表无从注销，下线感知退化为
        等 TTL 过期（真机冒烟实测：offline 200 但机器键存活满 35s）。
        """
        machine_param = f"?machine_id={quote(self._machine_id)}" if self._machine_id else ""
        response = await self._client.post(
            f"{self._base}/api/sandbox/offline{machine_param}",
            headers=self._auth_headers(),
            follow_redirects=False,
            timeout=POST_TIMEOUT_S,
        )
        await _raise_for_status(response, "post_offline")

    async def close(self) -> None:
        await self._client.aclose()

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._pat}"}


async def _version_gate_message(response: httpx.Response) -> str | None:
    """426 响应体解析服务端错误码：``daemon_version_unsupported`` 时返回 message。

    非 JSON / code 不匹配 / detail 形态不符 → None（宁缺毋滥：升级停机是重
    决策，只认明确的服务端契约，普通 426 走 TransportError 退避路径）。真实
    流响应先 ``aread()`` 落缓冲再解析；已缓冲响应 ``aread()`` 是 no-op。
    message 缺失/空白时兜底通用文案。
    """
    try:
        await response.aread()
        payload = response.json()
    except Exception:  # noqa: BLE001 - 解析尽力而为，失败按普通 426 处理
        return None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if not isinstance(detail, dict) or detail.get("code") != "daemon_version_unsupported":
        return None
    message = detail.get("message")
    if isinstance(message, str) and message.strip():
        return message
    return "daemon version unsupported"


def _is_proxy_auth_interception(response: httpx.Response) -> bool:
    """识别 WAF/CDN/强制门户返回的 HTML 或质询 401/403，避免误判 PAT 失效而退出 daemon。"""
    if response.headers.get("cf-mitigated"):
        return True
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return content_type == "text/html"


async def _raise_for_status(response: httpx.Response, context: str) -> None:
    if response.is_success:
        return
    if response.status_code == 409 and context in {
        "post_result",
        "post_stream_result",
        "get_stream",
    }:
        with contextlib.suppress(ValueError):
            payload = response.json()
            detail = payload.get("detail") if isinstance(payload, dict) else None
            if isinstance(detail, dict) and detail.get("code") == "sandbox_result_mismatch":
                raise ResultRejectedError(f"{context}: HTTP 409")
    if response.status_code == 426:
        message = await _version_gate_message(response)
        if message is not None:
            raise UpdateRequiredError(f"{context}: {message}")
    if response.status_code in AUTH_STATUSES:
        if _is_proxy_auth_interception(response):
            raise TransportError(
                f"{context}: HTTP {response.status_code}（疑似代理/WAF 拦截，将退避重连）"
            )
        raise TransportAuthError(
            f"{context}: HTTP {response.status_code}（PAT 失效或无权限，请重新 login）"
        )
    raise TransportError(f"{context}: HTTP {response.status_code}")


def _parse_json_object(data: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(data)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _parse_tool_call(data: str) -> ToolCall | None:
    """data JSON 解析失败或缺关键字段时返回 None（调用方跳过该帧，不抛异常）。"""
    obj = _parse_json_object(data)
    if obj is None:
        return None
    call_id = obj.get("call_id")
    op = obj.get("op")
    if not isinstance(call_id, str) or not call_id or not isinstance(op, str) or not op:
        return None
    payload = obj.get("payload", {})
    if not isinstance(payload, dict):
        return None
    try:
        timeout = float(obj.get("timeout", 0.0))
    except (TypeError, ValueError):
        return None
    return ToolCall(call_id=call_id, op=op, payload=payload, timeout=timeout)


class _LiveCallStream:
    """Wraps a live SSE tool_call stream with idempotent close and EOF-cancellation marker."""

    cancel_on_eof = True

    def __init__(self, inner: AsyncIterator[ToolCall], cm: _StreamCM) -> None:
        self._inner = inner
        self._cm = cm
        self._closed = False

    def __aiter__(self) -> AsyncIterator[ToolCall]:
        return self

    async def __anext__(self) -> ToolCall:
        try:
            return await self._inner.__anext__()
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        aclose = getattr(self._inner, "aclose", None)
        try:
            if callable(aclose):
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(_CLOSE_TIMEOUT_S):
                        await aclose()
        finally:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_CLOSE_TIMEOUT_S):
                    await self._cm.__aexit__(None, None, None)


class _StreamStatusGuard:
    """包装 httpx stream CM：进入时校验状态码（4xx 抛 TransportError 语义）。"""

    def __init__(self, cm: "_StreamCM", context: str) -> None:
        self._cm = cm
        self._context = context

    async def __aenter__(self) -> "AsyncIterator[bytes]":
        response = await self._cm.__aenter__()
        try:
            await _raise_for_status(response, self._context)
        except BaseException:
            await self._cm.__aexit__(None, None, None)
            raise
        return response.aiter_bytes()

    async def __aexit__(self, *exc_info: object) -> None:
        await self._cm.__aexit__(*exc_info)  # type: ignore[arg-type]
