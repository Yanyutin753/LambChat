"""daemon 主循环：把配对、通道、确认、执行、审计、重连组装成常驻进程。

生命周期（:func:`run_daemon`）：

- **外层重连循环**：``ChannelClient.connect`` 成功（收到 hello）即清零退避计数；
  连接失败或流中断按 :func:`backoff_delay` 指数退避重试；
- **单连接处理**（:func:`_handle_channel`）：逐条 ToolCall → 审计 ``received`` →
  ``ack``（**先于确认门**：收到即确认接收，用户盯着确认提示发呆不再吃 dispatch
  的 30s ack 死线，确认等待改计入执行超时窗口）→ 确认门控（拒绝 →
  ``done(status=error, error=declined_by_user)`` + 审计 ``declined``；放行 →
  审计 ``allowed``）→ 迟到检查（确认返回时 ``elapsed >= timeout`` →
  ``done(status=error, error=expired)`` + 审计 ``expired``，不执行）→
  ``executor.execute`` → ``done`` → 审计 ``executed``。执行器超时结果
  （``error="timeout"``）与其他异常都原样透传成 ``done``，绝不拖断通道；
- **退出**（SIGTERM/SIGINT/任务取消）→ :func:`_graceful_shutdown`：尽力
  ``post_offline`` → ``close`` → 审计 ``shutdown``；
- :class:`TransportAuthError`（401/403）直接上抛不重连、不 offline——
  PAT 已失效，offline 也只会再吃一次 401；CLI 捕获后提示重新 login；
- :class:`UpdateRequiredError`（426 版本门）同样上抛不重连、不 offline——
  版本过低时重连毫无意义，CLI 捕获后以退出码 1 停机（daemon 侧已打印
  ``lambchat_sandbox update`` 升级指引）。

信号取舍：SIGTERM 经 ``add_signal_handler`` 取消当前任务（Unix；Windows/
非主线程无此实现则静默跳过）；SIGINT 保持解释器默认——asyncio.Runner 会把
KeyboardInterrupt 转成任务取消走同一条优雅下线路径。

注入点：``client_factory`` / ``executor`` / ``auditor`` / ``sleep_fn`` 全部
可替换，测试不碰网络、不真睡。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from pathlib import Path

import httpx

from lambchat_sandbox import paths, pbs
from lambchat_sandbox.audit import Auditor
from lambchat_sandbox.config import SandboxConfig
from lambchat_sandbox.cua_ops import CUA_OPS, handle_cua_op
from lambchat_sandbox.cua_worker import CuaWorker
from lambchat_sandbox.executor import Executor, ExecutorError, map_workspace
from lambchat_sandbox.fsops import (
    FS_OPS,
    STREAM_OPS,
    FsOpError,
    _resolve,
    handle_fs_op,
    handle_fs_stream,
    make_stream_upload_writer,
)
from lambchat_sandbox.transport import (
    ChannelClient,
    ResultRejectedError,
    ToolCall,
    TransportAuthError,
    TransportError,
    UpdateRequiredError,
    backoff_delay,
)

DEFAULT_EXEC_TIMEOUT_S = 60.0  # 帧缺失/非正 timeout 的兜底，避免 communicate(timeout=0) 立即超时
DAEMON_AUDIT_SESSION = "daemon"  # shutdown 等进程级事件的审计会话（过 Auditor 白名单）

# exec 的 watchdog ack 延时（秒）：短于此的命令不发 ack、done 直接到达——
# 省一次 HTTP 往返；长命令到点补 ack，服务端 30s ACK 死线（远大于本值）无虞
_EXEC_ACK_DELAY_S = 8.0

# call_id 去重环容量：服务端 dispatch 断联重推是 at-least-once 投递，重复帧
# 幂等跳过（重复执行用户机器上的命令是不可接受的副作用）。重复帧总在几秒
# 内到达，容量只需覆盖一个重推窗口内的调用数。
_RECENT_CALL_IDS_MAX = 512
_TRANSFER_CONCURRENCY = 8
_MAX_PENDING_CALLS = 64
_CLOSE_TIMEOUT_S = 5.0
_CLEANUP_TIMEOUT_S = 10.0
_WAKE_POLL_S = 2.0
_SLEEP_JUMP_THRESHOLD_S = 15.0
_CUA_WORKER = CuaWorker()
_TRANSFER_OPS = STREAM_OPS | {"fs_upload", "fs_download"}


def _wall_time() -> float:
    return time.time()


async def _sleep_with_wake_detection(delay: float) -> None:
    """可感知系统休眠唤醒的退避等待：休眠唤醒造成墙钟前跳时提前结束等待并重连。"""
    if delay <= 0:
        return
    deadline = time.monotonic() + delay
    last_mono = time.monotonic()
    last_wall = _wall_time()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(min(_WAKE_POLL_S, remaining))
        mono_now = time.monotonic()
        wall_now = _wall_time()
        wall_jump = (wall_now - last_wall) - (mono_now - last_mono)
        last_mono = mono_now
        last_wall = wall_now
        if wall_jump >= _SLEEP_JUMP_THRESHOLD_S:
            return


class _CallDedupe:
    """跨连接的 call_id 去重：断联重连后收到的重复帧跳过执行。

    FIFO 环形淘汰：容量之外的旧 id 被遗忘——数小时前的迟到重复帧理论上会
    重执行，但重推窗口只有 ACK 死线（30s），现实中不存在这种迟到。
    """

    def __init__(self, capacity: int = _RECENT_CALL_IDS_MAX) -> None:
        self._seen: set[str] = set()
        self._terminal: set[str] = set()
        self._active: set[str] = set()
        self._order: deque[str] = deque()
        self._capacity = capacity

    def remember(self, call_id: str) -> bool:
        """首次见到返回 True 并登记；重复返回 False。"""
        if call_id in self._seen:
            return False
        self._seen.add(call_id)
        self._order.append(call_id)
        while len(self._order) > max(self._capacity, len(self._active)):
            expired = self._order.popleft()
            if expired in self._active:
                self._order.append(expired)
                continue
            self._seen.discard(expired)
            self._terminal.discard(expired)
        return True

    def mark_terminal(self, call_id: str) -> None:
        """The reply was accepted, or the server rejected its expired assignment."""
        if call_id in self._seen:
            self._terminal.add(call_id)

    def is_terminal(self, call_id: str) -> bool:
        return call_id in self._terminal

    async def report_interrupted(self, client: ChannelClient) -> None:
        # A disconnected handler has stopped; ACK alone would leave its caller waiting.
        for call_id in tuple(self._order):
            if call_id in self._terminal or call_id in self._active:
                continue
            try:
                await client.post_result(
                    call_id,
                    {
                        "stage": "done",
                        "status": "error",
                        "error": "connection_interrupted: outcome unknown; inspect current state before retrying",
                    },
                )
            except ResultRejectedError:
                pass  # An expired assignment no longer has a waiting caller.
            self.mark_terminal(call_id)


def _default_machine_name() -> str:
    """machine_name 未配置时的展示名退回 hostname（截断防超长 URL）。"""
    import socket

    return socket.gethostname()[:64]


_DONE_KEYS = ("status", "stdout", "stderr", "exit_code", "error")


async def run_daemon(
    cfg: SandboxConfig,
    *,
    pat: str,
    client_factory: Callable[[], ChannelClient] | None = None,
    executor: Executor | None = None,
    auditor: Auditor | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """常驻主循环。正常退出只有一条路：任务被取消（SIGTERM/SIGINT）后优雅下线
    并重新抛出 CancelledError；:class:`TransportAuthError` 原样上抛交 CLI 提示。
    """
    factory = (
        client_factory
        if client_factory is not None
        else lambda: ChannelClient(
            cfg.server_url,
            pat,
            confirm_policy=cfg.confirm_policy,
            machine_id=cfg.machine_id,
            machine_name=cfg.machine_name or _default_machine_name(),
        )
    )
    # 启动即装配内嵌 Python 运行时（embedded_python=true 且归档在位时）：
    # shim bin 目录前置进 executor 子进程 PATH，python3 命中内嵌解释器。
    # 注入 executor（测试替身）不经此路径——PATH 注入在 Executor 构造期完成。
    executor_ = (
        executor
        if executor is not None
        else Executor(cfg.data_root, extra_path=_ensure_runtime_bin(cfg))
    )
    auditor_ = auditor if auditor is not None else Auditor(paths.audit_root())
    installed = _install_sigterm_cancel()

    client: ChannelClient | None = None
    attempt = 0
    dedupe = _CallDedupe()
    try:
        while True:
            if client is not None:
                await _silently_close(client)
                client = None
            client = factory()
            calls: AsyncIterator[ToolCall] | None = None
            try:
                hello, calls = await client.connect()
                await dedupe.report_interrupted(client)
                attempt = 0  # 连接建立且中断调用上报完成后清零退避
                print(f"[sandbox] 已连接 {cfg.server_url}（hello={hello}），等待任务…", flush=True)
                await _handle_channel(
                    client,
                    calls,
                    cfg=cfg,
                    executor=executor_,
                    auditor=auditor_,
                    dedupe=dedupe,
                )
            except TransportAuthError:
                await _silently_close(client)
                client = None
                raise  # PAT 失效：不重连、不 offline，交给 CLI 提示重新 login
            except UpdateRequiredError as exc:
                # 版本门拒连（426）：打印升级指引后停机退出——退避重连没有
                # 意义（版本不会自己变新）；本 daemon 从未 register，不
                # post_offline（offline 会误踢同账号在线的新版本 daemon）。
                await _silently_close(client)
                client = None
                print(
                    f"[sandbox] 客户端版本过低，服务端拒绝连接（{exc}）；"
                    "请运行 lambchat_sandbox update 升级后重启",
                    file=sys.stderr,
                    flush=True,
                )
                raise
            except Exception as exc:  # noqa: BLE001 - 任何单连接失败都退避重连
                # httpx 超时族的 str() 为空串（ReadTimeout/ConnectTimeout），
                # 只打消息会得到『通道断开: 』的盲日志——必须带类型名。
                print(
                    f"[sandbox] 通道断开: {type(exc).__name__}: {exc}；退避后重连…",
                    file=sys.stderr,
                    flush=True,
                )
            finally:
                if calls is not None:
                    await _silently_aclose(calls)
            attempt += 1
            # 保留当前 client（流已关但 httpx 连接池可用）跨退避窗口：取消时仍能 post_offline
            delay = backoff_delay(attempt)
            if sleep_fn is asyncio.sleep:
                await _sleep_with_wake_detection(delay)
            else:
                await sleep_fn(delay)
    finally:
        _remove_signal_handlers(installed)
        if client is not None:
            await _graceful_shutdown(client, auditor_)


async def _handle_channel(
    client: ChannelClient,
    calls: AsyncIterator[ToolCall],
    *,
    cfg: SandboxConfig,
    executor: Executor,
    auditor: Auditor,
    dedupe: _CallDedupe | None = None,
    cancel_on_eof: bool = False,
) -> None:
    """Keep receiving while commands run; serialize dependent file and desktop operations."""
    pending: dict[asyncio.Task[None], tuple[ToolCall, Path | None]] = {}
    slots = asyncio.Semaphore(_TRANSFER_CONCURRENCY)

    async def process(call: ToolCall, dependencies: list[asyncio.Task[None]]) -> None:
        pinned = dedupe is not None and call.call_id not in dedupe._active
        if pinned and dedupe is not None:
            dedupe._active.add(call.call_id)
        acquired = False
        try:
            budget = call.timeout if call.timeout > 0 else DEFAULT_EXEC_TIMEOUT_S
            queued = bool(dependencies) or slots.locked()
            started = time.monotonic() if queued else 0.0
            try:
                async with asyncio.timeout(budget):
                    if queued:
                        await client.post_result(call.call_id, {"stage": "ack"})
                    for dependency in dependencies:
                        await asyncio.shield(dependency)
                    await slots.acquire()
                    acquired = True
            except TimeoutError:
                await client.post_result(
                    call.call_id, {"stage": "done", "status": "error", "error": "expired"}
                )
                if dedupe is not None:
                    dedupe.remember(call.call_id)
                    dedupe.mark_terminal(call.call_id)
                return
            if queued:
                remaining = budget - (time.monotonic() - started)
                if remaining <= 0:
                    await client.post_result(
                        call.call_id, {"stage": "done", "status": "error", "error": "expired"}
                    )
                    if dedupe is not None:
                        dedupe.remember(call.call_id)
                        dedupe.mark_terminal(call.call_id)
                    return
                call = replace(call, timeout=remaining)
            completed = await _process_call(
                client, call, cfg=cfg, executor=executor, auditor=auditor, dedupe=dedupe
            )
            if dedupe is not None and completed:
                dedupe.mark_terminal(call.call_id)
        except ResultRejectedError:
            if dedupe is not None:
                dedupe.remember(call.call_id)
                dedupe.mark_terminal(call.call_id)
            auditor.log(
                _session_id_from_cwd(str(call.payload.get("cwd", ""))),
                {"event": "result_rejected", "call_id": call.call_id, "op": call.op},
            )
        except BaseException:
            # Queued calls can be ACKed before the operation handler records them.
            if dedupe is not None:
                dedupe.remember(call.call_id)
            raise
        finally:
            if acquired:
                slots.release()
            if pinned and dedupe is not None:
                dedupe._active.discard(call.call_id)

    try:
        async with asyncio.TaskGroup() as group:
            async for call in calls:
                for task in list(pending):
                    if task.done():
                        await task
                        del pending[task]
                terminal = dedupe is not None and dedupe.is_terminal(call.call_id)
                if terminal or any(
                    previous.call_id == call.call_id for previous, _ in pending.values()
                ):
                    if not terminal:
                        try:
                            await client.post_result(call.call_id, {"stage": "ack"})
                        except ResultRejectedError:
                            if dedupe is not None:
                                dedupe.remember(call.call_id)
                                dedupe.mark_terminal(call.call_id)
                    auditor.log(
                        _session_id_from_cwd(str(call.payload.get("cwd", ""))),
                        {"event": "duplicate_skipped", "call_id": call.call_id, "op": call.op},
                    )
                    continue
                if len(pending) >= _MAX_PENDING_CALLS:
                    with contextlib.suppress(ResultRejectedError):
                        await client.post_result(
                            call.call_id,
                            {"stage": "done", "status": "error", "error": "sandbox_busy"},
                        )
                    if dedupe is not None:
                        dedupe.remember(call.call_id)
                        dedupe.mark_terminal(call.call_id)
                    continue
                key = _transfer_path(call, cfg)
                dependencies = []
                for task, (previous, path) in pending.items():
                    if call.op == "exec" or previous.op == "exec":
                        continue  # Explicitly parallel commands own their filesystem dependencies.
                    if call.op in CUA_OPS or previous.op in CUA_OPS:
                        if call.op in CUA_OPS and previous.op in CUA_OPS:
                            dependencies.append(task)
                    elif key is None or path is None or key == path:
                        dependencies.append(task)
                pending[group.create_task(process(call, dependencies))] = (call, key)
                # Let scheduled calls pin dedupe IDs and start before consuming another buffered frame.
                await asyncio.sleep(0)
            if (cancel_on_eof or getattr(calls, "cancel_on_eof", False)) and any(
                not task.done() for task in pending
            ):
                # Clean SSE EOF means the server/proxy closed the channel and marked the machine
                # offline; cancel in-flight tasks immediately instead of staying offline until
                # long-running commands/transfers drain.
                raise TransportError("SSE 通道已关闭")
    except ExceptionGroup as exc:
        # Preserve the reconnect loop's fatal auth/version handling.
        errors = exc.exceptions
        raise next(
            (
                error
                for error in errors
                if isinstance(error, (TransportAuthError, UpdateRequiredError))
            ),
            errors[0],
        ) from None
    finally:
        from lambchat_sandbox.desktop_control import local_control

        control = local_control(cleanup=_CUA_WORKER.close)
        if control and control.owner:
            control.paused = True
            with contextlib.suppress(Exception):
                async with asyncio.timeout(_CLEANUP_TIMEOUT_S):
                    await control.finish("disconnected")
        else:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(_CLEANUP_TIMEOUT_S):
                    await _CUA_WORKER.close()


def _transfer_path(call: ToolCall, cfg: SandboxConfig) -> Path | None:
    if call.op not in _TRANSFER_OPS:
        return None
    try:
        workspace = map_workspace(str(call.payload.get("cwd", "")), cfg.data_root)
        target = _resolve(call.payload.get("path"), workspace)
        # Hard links share writes despite differing paths; keep those serialized.
        if target.exists() and target.stat().st_nlink > 1:
            return None
        return target
    except (ExecutorError, FsOpError, OSError, ValueError):
        return None  # The operation handler returns the original validation error.


async def _process_call(
    client: ChannelClient,
    call: ToolCall,
    *,
    cfg: SandboxConfig,
    executor: Executor,
    auditor: Auditor,
    dedupe: _CallDedupe | None = None,
) -> bool:
    """单条 ToolCall 的完整决策链：审计 received → ack → op 分发 → 迟到检查 → 执行 → done。

    call_id 去重（dedupe 非 None 时）：服务端 dispatch 在 ACK 死线内对未确认
    调用幂等重推（断联窗口丢帧的自愈），重复帧记 audit 后直接跳过——同一
    调用绝不执行两次。

    确认门控不在本层（spec §3.5 服务端实现）：服务端统一确认门在 dispatch
    前以 ask_human interrupt 完成，daemon 只收到已确认的执行请求，到达即执行。
    ``confirm_policy`` 仍随连接上报（connect URL 第四段）供服务端门读取。

    op 分发（M4 T3.5）：``exec`` 走 executor（shell 命令，**watchdog 延迟
    ack**——短命令免一次 HTTP 往返）；``fs_*`` 走
    :func:`lambchat_sandbox.fsops.handle_fs_op`（win32 结构化文件操作）与流式
    op（长传输，立即 ack）；其余 op 回 ``unsupported`` 错误。

    正常首次调用返回 True 表示结果回传已受理；重复帧返回 False，补发 ACK
    不会把尚未确认结果的调用变为终态。网络异常继续上抛，保留未确认状态。
    """
    command = str(call.payload.get("command", ""))
    virtual_cwd = str(call.payload.get("cwd", ""))
    path = str(call.payload.get("path", ""))
    session_id = _session_id_from_cwd(virtual_cwd)
    started = time.monotonic()
    if dedupe is not None and not dedupe.remember(call.call_id):
        # The first ACK may have been lost with the previous SSE connection.
        # Re-ack only an unresolved duplicate. Confirmed terminal replies need
        # no HTTP round trip and must not block later calls.
        if not dedupe.is_terminal(call.call_id):
            await client.post_result(call.call_id, {"stage": "ack"})
        auditor.log(
            session_id,
            {
                "event": "duplicate_skipped",
                "call_id": call.call_id,
                "op": call.op,
            },
        )
        return False
    auditor.log(
        session_id,
        {
            "event": "received",
            "call_id": call.call_id,
            "op": call.op,
        },
    )

    if call.op == "exec":
        await _process_exec_call(
            client,
            call,
            session_id=session_id,
            command=command,
            virtual_cwd=virtual_cwd,
            started=started,
            cfg=cfg,
            executor=executor,
            auditor=auditor,
        )
        return True
    # fs op / 流式 op：立即 ack——结构化 op 快（无 watchdog 必要），流式传输
    # 可达数分钟（必须先 ack 才不会撞服务端 ACK 死线）
    if call.op in STREAM_OPS or call.op in FS_OPS:
        await client.post_result(call.call_id, {"stage": "ack"})
    if call.op in STREAM_OPS:
        handler = (
            _process_upload_stream_call if call.op == "fs_upload_stream" else _process_stream_call
        )
        await handler(
            client,
            call,
            session_id=session_id,
            path=path,
            started=started,
            cfg=cfg,
            auditor=auditor,
        )
        return True
    if call.op in FS_OPS:
        await _process_fs_call(
            client,
            call,
            session_id=session_id,
            path=path,
            started=started,
            cfg=cfg,
            auditor=auditor,
        )
        return True
    if call.op in CUA_OPS:
        # computer-use：观察带时间预算、动作毫秒级，无 watchdog 必要，先 ack
        await client.post_result(call.call_id, {"stage": "ack"})
        await _process_cua_call(
            client,
            call,
            session_id=session_id,
            path=path,
            started=started,
            auditor=auditor,
        )
        return True

    await client.post_result(
        call.call_id,
        {"stage": "done", "status": "error", "error": f"unsupported op: {call.op}"},
    )
    return True


async def _process_exec_call(
    client: ChannelClient,
    call: ToolCall,
    *,
    session_id: str,
    command: str,
    virtual_cwd: str,
    started: float,
    cfg: SandboxConfig,
    executor: Executor,
    auditor: Auditor,
) -> None:
    """op=exec 的执行链：迟到检查 → executor（线程）→ done → 审计。

    **watchdog 延迟 ack**：短命令（< ``_EXEC_ACK_DELAY_S``）done 直接先到，
    省掉一次 HTTP 往返——agent 循环里 exec 是最高频 op，每条省一次往返对
    命令结果传递速度是净赚；长命令由 watchdog 在延时到点补 ack，服务端 30s
    ACK 死线不受影响。executor 是阻塞 subprocess，丢线程跑释放事件循环，
    watchdog 才有机会触发。

    ``payload["env"]``（服务端用户 env 变量，对齐云端 envs= 语义）净化后
    透传 executor 合并进子进程环境——非 dict 载荷或非 str 条目静默丢弃，
    坏 env 不让命令失败。
    """
    auditor.log(
        session_id,
        {"event": "allowed", "call_id": call.call_id, "op": "exec"},
    )
    effective = call.timeout if call.timeout > 0 else DEFAULT_EXEC_TIMEOUT_S
    if time.monotonic() - started >= effective:
        await client.post_result(
            call.call_id, {"stage": "done", "status": "error", "error": "expired"}
        )
        auditor.log(
            session_id,
            {"event": "expired", "call_id": call.call_id, "op": "exec"},
        )
        return

    finished = asyncio.Event()
    cancel_event = threading.Event()
    watchdog = asyncio.create_task(_exec_ack_watchdog(client, call.call_id, finished))
    completed = False
    try:
        result = await asyncio.to_thread(
            _execute,
            executor,
            command,
            virtual_cwd,
            effective,
            _sanitize_env(call.payload),
            detach=bool(call.payload.get("detach")),
            cancel_event=cancel_event,
        )
        completed = True
    finally:
        if not completed:
            cancel_event.set()
        finished.set()
        watchdog.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog
    await client.post_result(
        call.call_id, {"stage": "done", **{k: result.get(k) for k in _DONE_KEYS}}
    )
    auditor.log(
        session_id,
        {
            "event": "executed",
            "call_id": call.call_id,
            "op": "exec",
            "status": result.get("status"),
            "exit_code": result.get("exit_code"),
        },
    )


async def _exec_ack_watchdog(client: ChannelClient, call_id: str, finished: asyncio.Event) -> None:
    """长命令的迟到 ack：到点命令仍在执行才补发一次（之后等 done 即可）。"""
    try:
        await asyncio.wait_for(finished.wait(), timeout=_EXEC_ACK_DELAY_S)
    except asyncio.TimeoutError:
        with contextlib.suppress(Exception):  # noqa: BLE001 - ack 尽力而为，失败不拖垮执行
            await client.post_result(call_id, {"stage": "ack"})


async def _process_fs_call(
    client: ChannelClient,
    call: ToolCall,
    *,
    session_id: str,
    path: str,
    started: float,
    cfg: SandboxConfig,
    auditor: Auditor,
) -> None:
    """op=fs_* 的执行链：结果走同一 ack/done 协议，结果体放 ``result`` 字段。

    - **确认在服务端**：到达即已确认（写类同样——服务端在 override 入口过
      统一确认门后才发 fs op），daemon 不再做本地门控；
    - **错误两级**：文件级错误（不存在/逃逸/坏载荷）在 ``result`` 里（done
      的 status 仍是 ok——模型可改路径重试）；fsops 内部异常（含非法 cwd 的
      ExecutorError）收敛为 ``status=error``，与 exec 的对应路径对齐。
    """
    auditor.log(
        session_id,
        {"event": "allowed", "call_id": call.call_id, "op": call.op},
    )
    effective = call.timeout if call.timeout > 0 else DEFAULT_EXEC_TIMEOUT_S
    if time.monotonic() - started >= effective:
        await client.post_result(
            call.call_id, {"stage": "done", "status": "error", "error": "expired"}
        )
        auditor.log(
            session_id,
            {"event": "expired", "call_id": call.call_id, "op": call.op},
        )
        return

    try:
        # 同 exec：同步磁盘 IO（grep 无时间预算可达分钟级）必须离开事件循环，
        # 否则 fs op 执行期间 SSE 读循环与 watchdog ack 全部停摆
        result = await asyncio.to_thread(handle_fs_op, call.op, call.payload, cfg.data_root)
    except Exception as exc:  # noqa: BLE001 - 单条 fs op 崩溃不拖垮通道
        await client.post_result(
            call.call_id, {"stage": "done", "status": "error", "error": str(exc)}
        )
        auditor.log(
            session_id,
            {
                "event": "executed",
                "call_id": call.call_id,
                "op": call.op,
                "status": "error",
            },
        )
        return

    await client.post_result(call.call_id, {"stage": "done", "status": "ok", "result": result})
    auditor.log(
        session_id,
        {"event": "executed", "call_id": call.call_id, "op": call.op, "status": "ok"},
    )


async def _process_cua_call(
    client: ChannelClient,
    call: ToolCall,
    *,
    session_id: str,
    path: str,
    started: float,
    auditor: Auditor,
) -> None:
    """op=cua_*（computer-use）的执行链：与 fs op 同语义的两级错误协议。

    AX 树走查/截屏与输入在可回收工作进程内执行，超时终止而非遗留后台线程；
    op 级错误（未授权/元素失效/平台不支持）收敛进 ``result.error``——模型
    可读指引后引导用户授权或改路径重试。
    """
    auditor.log(
        session_id,
        {"event": "allowed", "call_id": call.call_id, "op": call.op},
    )
    effective = call.timeout if call.timeout > 0 else DEFAULT_EXEC_TIMEOUT_S
    if time.monotonic() - started >= effective:
        await client.post_result(
            call.call_id, {"stage": "done", "status": "error", "error": "expired"}
        )
        auditor.log(
            session_id,
            {"event": "expired", "call_id": call.call_id, "op": call.op},
        )
        return

    from lambchat_sandbox.desktop_control import local_control

    async def execute() -> dict:
        if control and control.needs_observation:
            await _CUA_WORKER.close()
        if time.monotonic() - started >= effective:
            return {"error": "expired"}
        if call.op == "cua_launch":
            # Launch is detached: takeover cannot undo an application already launched.
            return await asyncio.to_thread(handle_cua_op, call.op, call.payload)
        return await _CUA_WORKER.call(
            call.op, call.payload, timeout=effective - (time.monotonic() - started)
        )

    try:
        control = local_control(cleanup=_CUA_WORKER.close)
        if control and (call.payload.get("run_id") or control.owner):
            if not call.payload.get("run_id") or not await control.bind(
                call.payload.get("session_id", ""), call.payload["run_id"], client
            ):
                await client.post_result(
                    call.call_id,
                    {
                        "stage": "done",
                        "status": "ok",
                        "result": {
                            "error": "desktop_control_busy",
                            "detail": "Control belongs to another or inactive execution",
                        },
                    },
                )
                return
        result = await control.execute(call.op, execute) if control else await execute()
    except Exception as exc:  # noqa: BLE001 - 单条 cua op 崩溃不拖垮通道
        await client.post_result(
            call.call_id, {"stage": "done", "status": "error", "error": str(exc)}
        )
        auditor.log(
            session_id,
            {
                "event": "executed",
                "call_id": call.call_id,
                "op": call.op,
                "status": "error",
            },
        )
        return

    await client.post_result(call.call_id, {"stage": "done", "status": "ok", "result": result})
    auditor.log(
        session_id,
        {"event": "executed", "call_id": call.call_id, "op": call.op, "status": "ok"},
    )


async def _process_stream_call(
    client: ChannelClient,
    call: ToolCall,
    *,
    session_id: str,
    path: str,
    started: float,
    cfg: SandboxConfig,
    auditor: Auditor,
) -> None:
    """op=fs_download_stream：ack 由 _process_call 顶层统一发出，结果走**单个**
    流式 POST（NDJSON 行）。

    分块通道每块一对 HTTP 往返，大文件块数×往返时延线性放大；流式 op 把
    整个文件装进一个 chunked POST——行协议见 fsops（错误也是行）。行生成
    迭代中的 ``ExecutorError``（非法 cwd）收敛为 error done 不炸通道（与
    fs op 同语义）；网络级 POST 失败照常上抛交外层重连。
    """
    auditor.log(
        session_id,
        {"event": "allowed", "call_id": call.call_id, "op": call.op},
    )
    effective = call.timeout if call.timeout > 0 else DEFAULT_EXEC_TIMEOUT_S
    if time.monotonic() - started >= effective:
        await client.post_result(
            call.call_id, {"stage": "done", "status": "error", "error": "expired"}
        )
        auditor.log(
            session_id,
            {"event": "expired", "call_id": call.call_id, "op": call.op},
        )
        return

    try:
        lines = handle_fs_stream(call.op, call.payload, cfg.data_root)
        await client.post_stream_result(call.call_id, lines, deadline_s=effective)
    except (TransportError, httpx.TransportError):
        # 回传失败也必须结束服务端等待；不重放已经执行的调用。
        with contextlib.suppress(TransportError, httpx.TransportError):
            await client.post_result(
                call.call_id,
                {"stage": "done", "status": "error", "error": "stream_transport_failed"},
            )
        raise
    except ExecutorError as exc:
        await client.post_result(
            call.call_id, {"stage": "done", "status": "error", "error": str(exc)}
        )
        auditor.log(
            session_id,
            {
                "event": "executed",
                "call_id": call.call_id,
                "op": call.op,
                "status": "error",
            },
        )
        return
    auditor.log(
        session_id,
        {"event": "executed", "call_id": call.call_id, "op": call.op, "status": "ok"},
    )


async def _process_upload_stream_call(
    client: ChannelClient,
    call: ToolCall,
    *,
    session_id: str,
    path: str,
    started: float,
    cfg: SandboxConfig,
    auditor: Auditor,
) -> None:
    """op=fs_upload_stream：服务端 → daemon 方向的流式上传。

    ack 由 _process_call 发出后，daemon **单个 GET** 拉取整个文件（服务端
    生产者把帧写入 Redis list，GET 端点边拉边吐），逐帧解析落盘。分块
    fs_upload 每块一对 HTTP 往返的成本在这里摊销成每文件常数次。
    ``ExecutorError``（非法 cwd）/``FsOpError``（逃逸/超限）收敛为 error
    done 不炸通道；网络级失败上抛交外层重连。
    """
    auditor.log(
        session_id,
        {"event": "allowed", "call_id": call.call_id, "op": call.op},
    )
    effective = call.timeout if call.timeout > 0 else DEFAULT_EXEC_TIMEOUT_S
    if time.monotonic() - started >= effective:
        await client.post_result(
            call.call_id, {"stage": "done", "status": "error", "error": "expired"}
        )
        auditor.log(
            session_id,
            {"event": "expired", "call_id": call.call_id, "op": call.op},
        )
        return

    from lambchat_sandbox import frames as frame_codec
    from lambchat_sandbox.fsops import FsOpError

    try:
        writer = make_stream_upload_writer(call.payload, cfg.data_root)
    except (ExecutorError, FsOpError, OSError) as exc:
        await client.post_result(
            call.call_id, {"stage": "done", "status": "error", "error": str(exc)}
        )
        auditor.log(
            session_id,
            {
                "event": "executed",
                "call_id": call.call_id,
                "op": call.op,
                "status": "error",
            },
        )
        return

    error: str | None = None
    buffer = b""
    expected_size: int | None = None
    ended = False
    try:
        async with client.get_stream(call.call_id, deadline_s=effective) as chunks:
            async for chunk in chunks:
                buffer += chunk
                while True:
                    if ended and buffer:
                        raise FsOpError("invalid_upload_stream: data after EOF")
                    parsed = frame_codec.try_parse_frame(buffer)
                    if parsed is None:
                        break
                    ftype, payload, buffer = parsed
                    if ftype == frame_codec.FRAME_ERROR:
                        details = json.loads(payload)
                        raise FsOpError(
                            str(details.get("error") or "upload stream failed")
                            if isinstance(details, dict)
                            else "invalid_upload_stream"
                        )
                    if ftype == frame_codec.FRAME_META:
                        metadata = json.loads(payload)
                        size = metadata.get("size") if isinstance(metadata, dict) else None
                        if expected_size is not None or type(size) is not int or size < 0:
                            raise FsOpError("invalid_upload_stream: invalid metadata")
                        expected_size = size
                    elif ftype == frame_codec.FRAME_DATA:
                        if expected_size is None or writer.written + len(payload) > expected_size:
                            raise FsOpError("invalid_upload_stream: unexpected data size")
                        writer.write(payload)
                    elif ftype == frame_codec.FRAME_EOF:
                        if payload or expected_size is None or writer.written != expected_size:
                            raise FsOpError("invalid_upload_stream: incomplete content")
                        ended = True
                    else:
                        raise FsOpError("invalid_upload_stream: unknown frame")
        if not ended or buffer:
            raise FsOpError("invalid_upload_stream: missing EOF or truncated frame")
        writer.commit()
    except (ExecutorError, FsOpError, OSError, ValueError) as exc:
        error = str(exc)
    except (TransportError, httpx.TransportError):
        # A failed GET must release the caller before the channel reconnects.
        with contextlib.suppress(TransportError, httpx.TransportError):
            await client.post_result(
                call.call_id,
                {"stage": "done", "status": "error", "error": "stream_transport_failed"},
            )
        raise
    finally:
        writer.close()

    if error is not None:
        await client.post_result(call.call_id, {"stage": "done", "status": "error", "error": error})
        auditor.log(
            session_id,
            {
                "event": "executed",
                "call_id": call.call_id,
                "op": call.op,
                "status": "error",
            },
        )
        return
    await client.post_result(
        call.call_id,
        {"stage": "done", "status": "ok", "result": {"written": writer.written}},
    )
    auditor.log(
        session_id,
        {"event": "executed", "call_id": call.call_id, "op": call.op, "status": "ok"},
    )


def _ensure_runtime_bin(cfg: SandboxConfig) -> Path | None:
    """daemon 启动时装配内嵌 PBS 运行时，返回 shim bin 目录（None = 系统 PATH）。

    任何装配失败（归档损坏/磁盘异常）都只告警回退，绝不阻断启动——沙箱的
    存在价值首先是不掉线。回退语义详见 :mod:`lambchat_sandbox.pbs`。
    """
    if not cfg.embedded_python:
        return None
    try:
        return pbs.ensure_runtime(None, None)
    except Exception as exc:  # noqa: BLE001 - 装配异常回退系统 PATH，不阻断启动
        print(f"[sandbox] 内嵌 Python 装配异常，回退系统 PATH: {exc}", file=sys.stderr, flush=True)
        return None


def _session_id_from_cwd(virtual_cwd: str) -> str:
    """``/workspace/{sid}`` → sid；不合法（含 ``..``、缺前缀等）回落 ``unknown``。"""
    prefix = "/workspace/"
    sid = virtual_cwd[len(prefix) :] if virtual_cwd.startswith(prefix) else ""
    if sid and "/" not in sid and sid not in (".", ".."):
        return sid
    return "unknown"


def _sanitize_env(payload: dict) -> dict[str, str] | None:
    """载荷 env 净化：仅保留 str→str 条目；空/非法返回 None（继承语义）。"""
    raw = payload.get("env")
    if not isinstance(raw, dict) or not raw:
        return None
    return {str(k): v for k, v in raw.items() if isinstance(v, str)}


def _supports_cancel_event(executor: Executor) -> bool:
    try:
        sig = inspect.signature(executor.execute)
    except (TypeError, ValueError):
        return False
    return "cancel_event" in sig.parameters or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
    )


def _execute(
    executor: Executor,
    command: str,
    virtual_cwd: str,
    timeout: float,
    env_extra: dict[str, str] | None = None,
    *,
    detach: bool = False,
    cancel_event: threading.Event | None = None,
) -> dict:
    """执行并保证返回 done 契约 dict：executor 异常（如非法 cwd 的 ExecutorError）
    收敛为 ``status=error`` 的结果而非断连。"""
    effective = timeout if timeout > 0 else DEFAULT_EXEC_TIMEOUT_S
    try:
        if cancel_event is not None and _supports_cancel_event(executor):
            return executor.execute(
                command,
                virtual_cwd,
                effective,
                env_extra,
                detach=detach,
                cancel_event=cancel_event,
            )
        return executor.execute(command, virtual_cwd, effective, env_extra, detach=detach)
    except Exception as exc:  # noqa: BLE001 - 单条命令失败不拖垮通道
        return {"status": "error", "stdout": "", "stderr": "", "exit_code": None, "error": str(exc)}


async def _graceful_shutdown(client: ChannelClient, auditor: Auditor) -> None:
    """优雅下线语义：post_offline（尽力而为）→ close → 审计 shutdown。"""
    with contextlib.suppress(Exception):
        await client.post_offline()
    with contextlib.suppress(Exception):
        await client.close()
    auditor.log(DAEMON_AUDIT_SESSION, {"event": "shutdown"})


async def _silently_close(client: ChannelClient) -> None:
    with contextlib.suppress(Exception):
        async with asyncio.timeout(_CLOSE_TIMEOUT_S):
            await client.close()


async def _silently_aclose(calls: AsyncIterator[ToolCall]) -> None:
    aclose = getattr(calls, "aclose", None)
    if callable(aclose):
        with contextlib.suppress(Exception):
            async with asyncio.timeout(_CLOSE_TIMEOUT_S):
                await aclose()


def _install_sigterm_cancel() -> list:
    """注册优雅取消信号，返回已安装项（供退出时移除）。

    - Unix：``loop.add_signal_handler``（SIGTERM；SIGINT 走解释器默认的
      KeyboardInterrupt → 任务取消，同一优雅下线路径）；
    - Windows：ProactorEventLoop 不实现 ``add_signal_handler``——回退
      ``signal.signal(SIGBREAK, ...)`` 同步处理器，经
      ``loop.call_soon_threadsafe`` 线程安全地取消任务（Ctrl+Break /
      ``taskkill`` 控制台事件触发；SIGBREAK 仅存在于 Windows，其余平台跳过）。
    """
    task = asyncio.current_task()
    if task is None:  # 协程内必有任务；防御性兜底
        return []
    loop = asyncio.get_running_loop()
    installed: list = []
    try:
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
        installed.append(("loop", signal.SIGTERM))
    except (NotImplementedError, RuntimeError, ValueError):
        pass  # Windows Proactor / 非主线程：走 SIGBREAK fallback
    if not installed:
        sigbreak = getattr(signal, "SIGBREAK", None)
        if sigbreak is not None:
            try:
                signal.signal(sigbreak, lambda *_: loop.call_soon_threadsafe(task.cancel))
                installed.append(("signal", sigbreak))
            except (ValueError, OSError, RuntimeError):
                pass  # 非主线程等：跳过，依赖 SIGINT/外部取消
    return installed


def _remove_signal_handlers(installed: list) -> None:
    if not installed:
        return
    loop = asyncio.get_running_loop()
    for kind, sig in installed:
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError, OSError):
            if kind == "loop":
                loop.remove_signal_handler(sig)
            else:
                signal.signal(sig, signal.SIG_DFL)
