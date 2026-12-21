"""工具调用下发与结果等待：Redis list 请求 + 结果队列阻塞读（BLPOP，GET 兜底旧格式）。"""

import asyncio
import json
import math
import re
import time
import uuid
from collections.abc import AsyncGenerator

from redis.exceptions import ResponseError

from src.infra.async_utils import run_long_blocking_io
from src.infra.logging import get_logger
from src.infra.sandbox.relay import _frames as _frames_codec
from src.infra.sandbox.relay.registry import (
    SandboxClientRegistry,
    parse_daemon_version,
    version_tuple,
)
from src.infra.storage.redis import get_binary_redis_client, get_redis_client
from src.kernel.config import settings
from src.kernel.errors import AppError, ErrorCode

logger = get_logger(__name__)


def _log_roundtrip(
    op: str,
    call_id: str,
    outcome: str,
    start: float,
    ack_at: float | None,
    repushes: int,
) -> None:
    """dispatch 往返耗时观测（结构化字段，不落命令内容——payload 可能含敏感命令）。"""
    elapsed_ms = (time.monotonic() - start) * 1000
    ack_ms = (ack_at - start) * 1000 if ack_at is not None else None
    logger.info(
        "sandbox_dispatch_roundtrip op=%s call_id=%s outcome=%s elapsed_ms=%.1f ack_ms=%s repushes=%s",
        op,
        call_id[:8],
        outcome,
        elapsed_ms,
        round(ack_ms, 1) if ack_ms is not None else None,
        repushes,
        extra={
            "op": op,
            "call_id": call_id[:8],
            "outcome": outcome,
            "elapsed_ms": round(elapsed_ms, 1),
            "ack_ms": round(ack_ms, 1) if ack_ms is not None else None,
            "repushes": repushes,
        },
    )


# 流式结果逐行消费的轮询：行粒度小、吞吐优先，比控制面轮询更密
_STREAM_POLL_INTERVAL = 0.01
# 文件流必须持续推进；独立于 exec 的总执行时限，不限制长工具。
_STREAM_IDLE_TIMEOUT = 60.0
_DISPATCH_RECONNECT_GRACE = 2.0

#: 结果等待的阻塞读切片（秒）：BLPOP 主通道——滚动发布窗口内旧实例仍以
#: SET（string）写 resp key，此时 BLPOP/LPOP 抛 WRONGTYPE（真 Redis 语义，
#: 并非返回 None），由 :func:`_pop_resp` 捕获后回落 GET 读旧格式。
_BLPOP_TIMEOUT = 1.0

#: 调用-机器绑定键：dispatch 入队前写目标机，results 端点校验回传者。
_ASSIGN_PREFIX = "sandbox:callassign"
_CUA_MIN_DAEMON_VERSION = "2.14.4"


def _assign_key(call_id: str) -> str:
    return f"{_ASSIGN_PREFIX}:{call_id}"


def _owner_key(call_id: str) -> str:
    return f"sandbox:callowner:{call_id}"


async def _bind_call(redis, call_id: str, user_id: str, target: str, timeout: float) -> None:
    # Keep the target string readable by old replicas; unscoped old calls fail closed.
    ttl = max(1, math.ceil(timeout) + 10)
    await redis.set(_assign_key(call_id), target, ex=ttl)
    await redis.set(_owner_key(call_id), user_id, ex=ttl)


async def validate_call_assignment(redis, call_id: str, user_id: str, machine_id: str) -> None:
    assigned = await redis.get(f"sandbox:callassign:{call_id}")
    owner = await redis.get(f"sandbox:callowner:{call_id}")
    if isinstance(assigned, bytes):
        assigned = assigned.decode("utf-8")
    if isinstance(owner, bytes):
        owner = owner.decode("utf-8")
    # Missing identity is permitted only for a call explicitly sent to legacy.
    if owner != user_id or not assigned or assigned != (machine_id or "legacy"):
        logger.info(
            "sandbox_result_mismatch call_id=%s reason=%s",
            call_id[:8],
            "expired"
            if not assigned or not owner
            else "owner"
            if owner != user_id
            else "machine_identity",
        )
        raise AppError(ErrorCode.SANDBOX_RESULT_MISMATCH, args={"machine": machine_id})


async def _require_stream_identity(registry, user_id: str, target: str) -> None:
    if target == "legacy":
        return
    version = parse_daemon_version(await registry.machine_value(user_id, target))
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or version_tuple(version) < (2, 14, 4):
        # 旧流式接口缺机器身份；由 backend 降级分块，不能放宽回传隔离。
        raise AppError(
            ErrorCode.SANDBOX_EXEC_FAILED,
            args={"detail": "unsupported op: stream requires daemon 2.14.4 or newer"},
        )


def _redis():
    return get_redis_client()


def _binary_redis():
    """帧通道专用二进制客户端：stream/upblob list 里是裸二进制帧，共享客户端
    （decode_responses=True）读取即抛 UnicodeDecodeError（2026-09-07 生产事故）。"""
    return get_binary_redis_client()


def _registry() -> SandboxClientRegistry:
    return SandboxClientRegistry()


#: 旧格式（SET string）回传的轮询节拍：WRONGTYPE 兜底分支专用——老格式 key
#: 上 BLPOP 即抛即返，不加节拍会退化成对 Redis 的高频空转（比改造前的
#: 50ms 轮询更糟）；对测试 fake 而言这也是让出事件循环的点。
_LEGACY_POLL_INTERVAL = 0.05

#: ACK 未确认时的幂等重推间隔（秒）。tool_call 帧被 channel 的 BLPOP 消费后
#: 即脱离队列——连接在投递瞬间断掉（滚动发布/代理抖动）帧就丢了，daemon
#: 重连后无人再投递，调用方干等满 ACK 死线（2026-09-09 生产断联窗口内 exec
#: 全灭 SANDBOX_TIMEOUT）。重推同一 call_id（daemon 侧按 call_id 去重），
#: ACK 到达即停。
_ACK_REPUSH_INTERVAL = 5.0


class _AckRepusher:
    """下发帧的幂等重推器：ack 之前周期性重推同一请求，结束时清掉队列残留。

    ts 每次重推刷新——channel 侧按 ts 判龄丢弃陈旧帧，沿用原始时间戳会让
    重推帧在 ACK 死线附近被自己的陈旧门吃掉。cleanup 用 LREM 精确移除本
    调用推过的每一帧：调用失败（或完成）后队列里不留副本，daemon 重连后
    不会执行「已无人等待的幽灵调用」。
    """

    def __init__(self, redis, queue: str, req: dict) -> None:
        self._redis = redis
        self._queue = queue
        self._req = req
        self._pushed: list[str] = []
        self.push_count = 0

    async def push(self) -> None:
        self._req["ts"] = time.time()
        payload = json.dumps(self._req)
        self._pushed.append(payload)
        self.push_count += 1
        await self._redis.rpush(self._queue, payload)

    def next_due(self) -> float:
        return time.monotonic() + _ACK_REPUSH_INTERVAL

    async def cleanup(self) -> None:
        for payload in self._pushed:
            try:
                await self._redis.lrem(self._queue, 0, payload)
            except Exception:  # noqa: BLE001 - 清理尽力而为
                pass


async def _pop_resp(redis, key: str, *, timeout: float | None = None):
    """读一条回传结果：新格式 RPUSH 队列优先（timeout 给出则 BLPOP 阻塞）。

    兼容旧格式：resp key 被滚动窗口内的旧实例 SET 成 string 时，真 Redis 对
    LPOP/BLPOP 抛 WRONGTYPE 而非返回 None——捕获后按旧节拍轮询 GET。GET 只
    在这一分支执行：key 为 list 时 GET 同样抛 WRONGTYPE，不能作常规兜底。
    """
    try:
        if timeout is None:
            return await redis.lpop(key)
        item = await redis.blpop(key, timeout=timeout)
        return item[1] if item is not None else None
    except ResponseError as exc:
        if "WRONGTYPE" not in str(exc):
            raise
        raw = await redis.get(key)
        await asyncio.sleep(_LEGACY_POLL_INTERVAL)
        return raw


async def _resolve_dispatch_target(
    registry: SandboxClientRegistry, user_id: str, machine_id: str | None
) -> str:
    """Absorb brief SSE reconnect gaps before enqueueing; never replay a dispatched call."""
    deadline = time.monotonic() + _DISPATCH_RECONNECT_GRACE
    while True:
        target = await registry.resolve_target(user_id, machine_id)
        if target is not None:
            return target
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if machine_id:
                raise AppError(ErrorCode.SANDBOX_MACHINE_OFFLINE, args={"machine": machine_id})
            raise AppError(ErrorCode.DAEMON_OFFLINE)
        await asyncio.sleep(min(0.1, remaining))


async def dispatch_local_call(
    user_id: str,
    op: str,
    payload: dict,
    *,
    timeout: float | None = None,
    machine_id: str | None = None,
) -> dict:
    """下发工具调用到目标机。

    ``machine_id``：会话级选机（None = 注册表默认解析：默认机 → 唯一在线机
    → legacy）。显式指定且该机离线时报 SANDBOX_MACHINE_OFFLINE（区别于无任何
    机器在线的 DAEMON_OFFLINE，前端据此提示换机）。
    """
    if op.startswith("cua_") and (not machine_id or not machine_id.strip()):
        raise AppError(
            ErrorCode.BAD_REQUEST,
            message="Computer control requires an explicitly selected machine",
        )
    registry = _registry()
    target = await _resolve_dispatch_target(registry, user_id, machine_id)
    if op.startswith("cua_"):
        version = parse_daemon_version(await registry.machine_value(user_id, target))
        # Older daemons lack session-bound observations and password-field protection.
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or version_tuple(
            version
        ) < version_tuple(_CUA_MIN_DAEMON_VERSION):
            raise AppError(
                ErrorCode.DAEMON_VERSION_UNSUPPORTED,
                args={"version": version or "unknown", "min": _CUA_MIN_DAEMON_VERSION},
            )
    exec_timeout = timeout if timeout is not None else float(settings.SANDBOX_LOCAL_EXEC_TIMEOUT)
    call_id = uuid.uuid4().hex
    req = {
        "call_id": call_id,
        "user_id": user_id,
        "machine_id": target,
        "op": op,
        "payload": payload,
        "timeout": exec_timeout,
        "ts": time.time(),  # 入队时间戳：channel_frames 据此丢弃 daemon 重连后的积压陈旧请求
    }
    redis = _redis()
    resp_key = f"sandbox:resp:{call_id}"
    repusher = _AckRepusher(redis, registry.queue_key(user_id, target), req)

    start = time.monotonic()
    acked = False
    ack_at: float | None = None
    outcome = "error"
    ack_deadline = start + settings.SANDBOX_LOCAL_ACK_TIMEOUT
    # Short commands skip ACK. Allow cleanup and the final POST even in that case,
    # without increasing the daemon budget or re-sending after the command deadline.
    command_deadline = start + exec_timeout
    exec_deadline = command_deadline + (2.0 if op == "exec" and exec_timeout > 0 else 0)
    next_repush = repusher.next_due()
    try:
        await _bind_call(redis, call_id, user_id, target, exec_timeout)
        await repusher.push()
        while time.monotonic() < exec_deadline:
            if not acked and next_repush <= time.monotonic() < command_deadline:
                await repusher.push()
                next_repush = repusher.next_due()
            remaining = exec_deadline - time.monotonic()
            raw = await _pop_resp(
                redis, resp_key, timeout=min(_BLPOP_TIMEOUT, max(remaining, 0.01))
            )
            resp = None
            if raw is not None:
                resp = json.loads(raw)
                if resp.get("user_id") != user_id:
                    resp = None  # 他人结果，忽略
            if resp is not None and resp.get("stage") == "ack":
                acked = True
                ack_at = time.monotonic()
                resp = None
            if resp is not None and resp.get("stage") == "done":
                await redis.delete(resp_key)
                if resp.get("status") != "ok":
                    # exec 的非零退出码/命令超时是**命令结局**而非中继故障（daemon
                    # executor 的 status 镜像 exit_code）：带 executor 结果字段的
                    # done 载荷原样回传，由 LocalSandboxBackend.aexecute 构造
                    # ExecuteResponse——模型看得到 stdout/stderr/exit_code 才能自行
                    # 纠错（Windows cmd.exe 上命令失败是常态；劫持成 AppError 会让
                    # 模型只见 "execution failed" 而无从换命令）。其余 op（fs_* 的
                    # 内部异常）与 exec 的 daemon 级错误（expired/unsupported，无
                    # 结果字段）仍按中继失败上抛。无退出码、输出或超时标记的
                    # 错误是执行前失败（如目录绑定无效），不能返回成成功工具消息。
                    if (
                        op == "exec"
                        and ("exit_code" in resp or "stdout" in resp)
                        and (
                            resp.get("exit_code") is not None
                            or resp.get("stdout")
                            or resp.get("stderr")
                            or resp.get("error") == "timeout"
                        )
                    ):
                        outcome = "done"
                        return resp
                    outcome = "failed"
                    raise AppError(
                        ErrorCode.SANDBOX_EXEC_FAILED,
                        args={"detail": str(resp.get("error") or "local execution failed")},
                    )
                outcome = "done"
                return resp
            if not acked and time.monotonic() > ack_deadline:
                outcome = "ack_timeout"
                raise AppError(
                    ErrorCode.SANDBOX_TIMEOUT, args={"seconds": settings.SANDBOX_LOCAL_ACK_TIMEOUT}
                )
        outcome = "timeout"
        raise AppError(ErrorCode.SANDBOX_TIMEOUT, args={"seconds": int(exec_timeout)})
    finally:
        _log_roundtrip(op, call_id, outcome, start, ack_at, max(repusher.push_count - 1, 0))
        for key in (resp_key, _assign_key(call_id), _owner_key(call_id)):
            try:
                await redis.delete(key)
            except Exception:  # noqa: BLE001 - 清理尽力而为
                pass
        await repusher.cleanup()


def _stream_key(user_id: str, call_id: str) -> str:
    return f"sandbox:stream:{user_id}:{call_id}"


async def dispatch_local_stream(
    user_id: str,
    op: str,
    payload: dict,
    *,
    timeout: float | None = None,
    machine_id: str | None = None,
) -> AsyncGenerator[bytes, None]:
    """流式版下发：请求入队同 :func:`dispatch_local_call`，结果按 NDJSON 行逐块产出。

    daemon 把整个文件装进一个 chunked POST（``/api/sandbox/results/stream/…``），
    行由该端点 rpush 进 stream list，这里 lpop 逐行消费并 yield 解码后的字节。
    每块一对 HTTP 往返的分块通道在大文件上是「块数×往返时延」的线性成本，
    流式把往返摊销成每个文件常数次。

    错误语义（对齐 dispatch_local_call 的 fs op 分支）：

    - 行 ``{"error": ...}`` / resp ``done(status=error)``（老 daemon 不认识
      流式 op 回 ``unsupported op``）→ ``AppError(SANDBOX_EXEC_FAILED)``，
      ``detail`` 携带原始错误串——上层按 ``unsupported op`` 子串判别降级；
    - ack 超时/总超时 → ``AppError(SANDBOX_TIMEOUT)``。
    """
    registry = _registry()
    target = await _resolve_dispatch_target(registry, user_id, machine_id)
    await _require_stream_identity(registry, user_id, target)
    exec_timeout = timeout if timeout is not None else float(settings.SANDBOX_LOCAL_STREAM_TIMEOUT)
    call_id = uuid.uuid4().hex
    req = {
        "call_id": call_id,
        "user_id": user_id,
        "machine_id": target,
        "op": op,
        "payload": payload,
        "timeout": exec_timeout,
        "ts": time.time(),
    }
    redis = _binary_redis()  # stream list 是裸二进制帧（req/resp 均为 JSON，bytes 兼容）
    stream_key = _stream_key(user_id, call_id)
    expected_size = None
    received_size = 0
    max_bytes = payload.get("max_bytes")
    resp_key = f"sandbox:resp:{call_id}"
    repusher = _AckRepusher(redis, registry.queue_key(user_id, target), req)

    start = time.monotonic()
    acked = False
    last_progress = start
    ack_at: float | None = None
    outcome = "error"
    ack_deadline = start + settings.SANDBOX_LOCAL_ACK_TIMEOUT
    exec_deadline = start + exec_timeout
    next_repush = repusher.next_due()
    try:
        await _bind_call(redis, call_id, user_id, target, exec_timeout)
        await repusher.push()
        while time.monotonic() < exec_deadline:
            if not acked and time.monotonic() >= next_repush:
                await repusher.push()
                next_repush = repusher.next_due()
            resp = None
            # results 端点为 RPUSH 队列（ack/done 按序）；滚动窗口内旧实例仍
            # SET（string）：_pop_resp 捕获 WRONGTYPE 后回落 GET
            raw = await _pop_resp(redis, resp_key)
            if raw is not None:
                resp = json.loads(raw)
                if resp.get("user_id") != user_id:
                    resp = None
            if resp is not None:
                if resp.get("stage") == "ack":
                    if not acked:
                        last_progress = time.monotonic()
                    acked = True
                    ack_at = time.monotonic()
                    # 不 delete：队列语义下 ack 出队即消费，残留的 delete 会把
                    # 已入队的 done 连带清掉（背靠背回传时错误结局退化为超时）
                    resp = None
                elif resp.get("stage") == "done":
                    await redis.delete(resp_key)
                    error = str(resp.get("error") or "local execution failed")
                    outcome = "failed"
                    raise AppError(ErrorCode.SANDBOX_EXEC_FAILED, args={"detail": error})
            while True:
                raw_item = await redis.lpop(stream_key)
                if raw_item is None:
                    break
                item: bytes
                if isinstance(raw_item, str):
                    item = raw_item.encode("utf-8")
                else:
                    assert isinstance(raw_item, bytes)  # redis list item 契约
                    item = raw_item
                parsed = _frames_codec.try_parse_frame(item)
                if parsed is None:
                    continue  # 残缺 item（不该发生）：跳过不炸消费器
                ftype, frame_body, _rest = parsed
                last_progress = time.monotonic()
                acked = True  # 首帧即存活证明
                if ack_at is None:
                    ack_at = time.monotonic()
                if ftype == _frames_codec.FRAME_ERROR:
                    error = str(json.loads(frame_body).get("error") or "stream failed")
                    outcome = "failed"
                    raise AppError(ErrorCode.SANDBOX_EXEC_FAILED, args={"detail": error})
                if ftype == _frames_codec.FRAME_EOF:
                    if expected_size is not None and received_size != expected_size:
                        raise AppError(
                            ErrorCode.SANDBOX_EXEC_FAILED,
                            args={"detail": "binary stream size mismatch"},
                        )
                    outcome = "done"
                    return
                if ftype == _frames_codec.FRAME_META:
                    expected_size = json.loads(frame_body).get("size")
                    if not isinstance(expected_size, int) or expected_size < 0:
                        raise AppError(
                            ErrorCode.SANDBOX_EXEC_FAILED, args={"detail": "invalid stream size"}
                        )
                    if max_bytes is not None and expected_size > max_bytes:
                        raise AppError(
                            ErrorCode.SANDBOX_EXEC_FAILED, args={"detail": "file_too_large"}
                        )
                if ftype == _frames_codec.FRAME_DATA:
                    received_size += len(frame_body)
                    if max_bytes is not None and received_size > max_bytes:
                        raise AppError(
                            ErrorCode.SANDBOX_EXEC_FAILED, args={"detail": "file_too_large"}
                        )
                    yield frame_body  # 裸字节：无 base64 解码开销
            if not acked and time.monotonic() > ack_deadline:
                outcome = "ack_timeout"
                raise AppError(
                    ErrorCode.SANDBOX_TIMEOUT, args={"seconds": settings.SANDBOX_LOCAL_ACK_TIMEOUT}
                )
            if acked and time.monotonic() - last_progress >= _STREAM_IDLE_TIMEOUT:
                outcome = "stream_idle_timeout"
                raise AppError(
                    ErrorCode.SANDBOX_TIMEOUT, args={"seconds": int(_STREAM_IDLE_TIMEOUT)}
                )
            await asyncio.sleep(_STREAM_POLL_INTERVAL)
        outcome = "timeout"
        raise AppError(ErrorCode.SANDBOX_TIMEOUT, args={"seconds": int(exec_timeout)})
    finally:
        _log_roundtrip(op, call_id, outcome, start, ack_at, max(repusher.push_count - 1, 0))
        for key in (resp_key, stream_key, _assign_key(call_id), _owner_key(call_id)):
            try:
                await redis.delete(key)
            except Exception:  # noqa: BLE001 - 清理尽力而为
                pass
        await repusher.cleanup()


_UPBLOB_WINDOW = 8  # 生产者在途帧数上限：×4MiB 帧 = Redis 峰值 ~32MiB
_UPBLOB_CHUNK_BYTES = 4 * 1024 * 1024  # 与 daemon 侧 FS_STREAM_FRAME_BYTES 同则
_UPBLOB_POLL_INTERVAL = 0.005


def _upblob_key(user_id: str, call_id: str) -> str:
    return f"sandbox:upblob:{user_id}:{call_id}"


async def dispatch_local_stream_upload(
    user_id: str,
    payload: dict,
    content: bytes,
    *,
    machine_id: str | None = None,
) -> None:
    """流式上传（服务端 → daemon）：请求入队后生产者把整文件按帧写入 Redis
    list（有界窗口），daemon 单个 GET 拉流落盘，done 回普通 results 端点。

    与下载方向的 dispatch_local_stream 对称：每文件常数次 HTTP 往返。窗口
    上限把 Redis 峰值内存钉在 ~32MiB，与文件大小无关。错误语义同分块通道：
    ``unsupported op``（老 daemon）与文件级错误都在 ``detail`` 里，上层据此
    降级/透出。
    """
    registry = _registry()
    target = await _resolve_dispatch_target(registry, user_id, machine_id)
    await _require_stream_identity(registry, user_id, target)
    exec_timeout = float(settings.SANDBOX_LOCAL_STREAM_TIMEOUT)
    call_id = uuid.uuid4().hex
    req = {
        "call_id": call_id,
        "user_id": user_id,
        "machine_id": target,
        "op": "fs_upload_stream",
        "payload": payload,
        "timeout": exec_timeout,
        "ts": time.time(),
    }
    redis = _binary_redis()  # upblob list 是裸二进制帧（req/resp 均为 JSON，bytes 兼容）
    blob_key = _upblob_key(user_id, call_id)
    resp_key = f"sandbox:resp:{call_id}"
    start = time.monotonic()
    last_progress = start
    acked = False
    ack_at: float | None = None
    outcome = "error"
    done: dict | None = None
    request_queue = registry.queue_key(user_id, target)
    request_body = json.dumps(req)
    ack_timeout = settings.SANDBOX_LOCAL_ACK_TIMEOUT
    ack_deadline = start + ack_timeout

    async def _push_frame(frame: bytes) -> None:
        """窗口控制下发一帧。帧必须逐帧惰性编码卸载——一次性内联构建整文件
        帧列表（≈2× 文件体积 memcpy）曾把 1GB 上限的传输数秒级冻结在事件循环上。"""
        nonlocal outcome, last_progress, acked, ack_at
        while time.monotonic() < deadline:
            if await redis.llen(blob_key) < _UPBLOB_WINDOW:
                break
            # 窗口等待期也要消费中断哨兵：daemon 拉流中断开时 /upload 端点
            # 会向 resp 队列推 error done——不检查就会干等满 exec_timeout
            # （窗口永不腾空，2026-09-08 E2E 上传中断档实测 600s）
            raw = await _pop_resp(redis, resp_key)
            if raw is not None:
                resp = json.loads(raw)
                if resp.get("user_id") == user_id and resp.get("stage") == "ack":
                    acked = True
                    ack_at = time.monotonic()
                elif resp.get("user_id") == user_id and resp.get("stage") == "done":
                    outcome = "failed"
                    raise AppError(
                        ErrorCode.SANDBOX_EXEC_FAILED,
                        args={"detail": str(resp.get("error") or "upload stream failed")},
                    )
            if not acked and time.monotonic() >= ack_deadline:
                outcome = "ack_timeout"
                raise AppError(ErrorCode.SANDBOX_TIMEOUT, args={"seconds": ack_timeout})
            if time.monotonic() - last_progress >= _STREAM_IDLE_TIMEOUT:
                outcome = "stream_idle_timeout"
                raise AppError(
                    ErrorCode.SANDBOX_TIMEOUT, args={"seconds": int(_STREAM_IDLE_TIMEOUT)}
                )
            await asyncio.sleep(_UPBLOB_POLL_INTERVAL)
        else:
            outcome = "timeout"
            raise AppError(ErrorCode.SANDBOX_TIMEOUT, args={"seconds": int(exec_timeout)})
        await redis.rpush(blob_key, frame)
        last_progress = time.monotonic()
        await redis.expire(blob_key, 120)

    try:
        await _bind_call(redis, call_id, user_id, target, exec_timeout)
        await redis.rpush(request_queue, request_body)
        deadline = start + exec_timeout
        await _push_frame(
            await run_long_blocking_io(
                _frames_codec.encode_frame,
                _frames_codec.FRAME_META,
                json.dumps({"size": len(content)}).encode(),
            )
        )
        for offset in range(0, len(content), _UPBLOB_CHUNK_BYTES):
            await _push_frame(
                await run_long_blocking_io(
                    _frames_codec.encode_frame,
                    _frames_codec.FRAME_DATA,
                    content[offset : offset + _UPBLOB_CHUNK_BYTES],
                )
            )
        await _push_frame(
            await run_long_blocking_io(_frames_codec.encode_frame, _frames_codec.FRAME_EOF)
        )
        pending_frames = await redis.llen(blob_key)
        while time.monotonic() < deadline and done is None:
            remaining_frames = await redis.llen(blob_key)
            if remaining_frames < pending_frames:
                last_progress = time.monotonic()
            pending_frames = remaining_frames
            # results 端点为 RPUSH 队列（ack/done 按序）；旧实例 SET（string）
            # 由 _pop_resp 捕获 WRONGTYPE 后回落 GET
            raw = await _pop_resp(redis, resp_key)
            resp = json.loads(raw) if raw is not None else None
            if resp is not None and resp.get("user_id") == user_id:
                if resp.get("stage") == "ack":
                    acked = True
                    ack_at = time.monotonic()
                    # 同 stream 路径：不 delete，防背靠背 done 被连带清掉
                elif resp.get("stage") == "done":
                    done = resp
                    await redis.delete(resp_key)
            if done is None and not acked and time.monotonic() >= ack_deadline:
                outcome = "ack_timeout"
                raise AppError(ErrorCode.SANDBOX_TIMEOUT, args={"seconds": ack_timeout})
            if done is None:
                if time.monotonic() - last_progress >= _STREAM_IDLE_TIMEOUT:
                    outcome = "stream_idle_timeout"
                    raise AppError(
                        ErrorCode.SANDBOX_TIMEOUT, args={"seconds": int(_STREAM_IDLE_TIMEOUT)}
                    )
                await asyncio.sleep(_STREAM_POLL_INTERVAL)
        if done is None:
            outcome = "timeout"
            raise AppError(ErrorCode.SANDBOX_TIMEOUT, args={"seconds": int(exec_timeout)})
        if done.get("status") != "ok":
            outcome = "failed"
            raise AppError(
                ErrorCode.SANDBOX_EXEC_FAILED,
                args={"detail": str(done.get("error") or "local execution failed")},
            )
        outcome = "done"
    finally:
        _log_roundtrip("fs_upload_stream", call_id, outcome, start, ack_at, 0)
        try:
            await redis.lrem(request_queue, 0, request_body)
        except Exception:  # noqa: BLE001
            pass
        for key in (resp_key, blob_key, _assign_key(call_id), _owner_key(call_id)):
            try:
                await redis.delete(key)
            except Exception:  # noqa: BLE001 - 清理尽力而为
                pass
