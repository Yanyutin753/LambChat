"""daemon 主循环：确认门控 / 执行回传 / 审计 / 退避重连 / 优雅下线。

测试策略：注入 fake client_factory / executor / 内存 Auditor。确认门已统一在服务端
（spec §3.5），daemon 是纯执行器。
常驻循环的退出手法——连接流结束后 daemon 会重连，用「connect 即抛
TransportAuthError 的终结 client」让 run_daemon 自然上抛退出，顺带锁死
「认证失败不重连、直接上抛」的语义；优雅下线路径用 wait_for 取消驱动。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from lambchat_sandbox import cli
from lambchat_sandbox import daemon as daemon_module
from lambchat_sandbox.audit import Auditor
from lambchat_sandbox.config import SandboxConfig
from lambchat_sandbox.daemon import DEFAULT_EXEC_TIMEOUT_S, _graceful_shutdown, run_daemon
from lambchat_sandbox.executor import ExecutorError
from lambchat_sandbox.transport import (
    ResultRejectedError,
    ToolCall,
    TransportAuthError,
    TransportError,
    UpdateRequiredError,
)

PAT = "pat-secret-1"


async def test_cua_without_run_identity_cannot_reuse_another_agents_control(monkeypatch):
    from unittest.mock import AsyncMock

    from lambchat_sandbox import desktop_control

    control = SimpleNamespace(owner=("owner", "run"), execute=AsyncMock(), bind=AsyncMock())
    monkeypatch.setattr(desktop_control, "local_control", lambda **kwargs: control)
    client = FakeClient()
    await daemon_module._process_cua_call(
        client,
        _call("missing-run", op="cua_state"),
        session_id="other",
        path="/",
        started=time.monotonic(),
        auditor=MemoryAuditor(),
    )
    control.execute.assert_not_awaited()
    control.bind.assert_not_awaited()
    assert client.posted[-1][1]["result"]["error"] == "desktop_control_busy"


async def test_channel_close_failure_keeps_control_recoverable(monkeypatch):
    from unittest.mock import AsyncMock

    from lambchat_sandbox import desktop_control

    events = []
    worker = SimpleNamespace(close=AsyncMock(side_effect=TimeoutError("still stopping")))
    control = desktop_control.DesktopControl(events.append, cleanup=worker.close)
    control.owner = ("session", "run")
    monkeypatch.setattr(daemon_module, "_CUA_WORKER", worker)
    monkeypatch.setattr(desktop_control, "local_control", lambda **kwargs: control)
    await daemon_module._handle_channel(
        FakeClient(), _aiter([]), cfg=_cfg(), executor=FakeExecutor(), auditor=MemoryAuditor()
    )
    assert control.ended == "disconnected"
    assert control.cleanup_failed
    assert control.paused
    assert events[-1] == {"state": "unavailable"}
    worker.close.side_effect = None
    await control.finish("disconnected")
    assert control.owner is None


# ---------- fakes ----------


class MemoryAuditor(Auditor):
    """内存审计器：记录 (session_id, event)，可选向共享事件流登记全局顺序。"""

    def __init__(self, events: list[str] | None = None) -> None:
        super().__init__(Path("/dev/null"))
        self.records: dict[str, list[dict]] = defaultdict(list)
        self._events = events

    def log(self, session_id: str, event: dict) -> None:
        self.records[session_id].append(dict(event))
        if self._events is not None:
            self._events.append(f"audit:{session_id}:{event.get('event')}")


class FakeClient:
    """通道客户端替身：脚本化 tool_call 流 / connect 抛错 / 永不产出的挂起流。"""

    def __init__(
        self,
        *,
        calls: list[ToolCall] | None = None,
        connect_error: Exception | None = None,
        hang: bool = False,
        events: list[str] | None = None,
    ) -> None:
        self._calls = list(calls or [])
        self._connect_error = connect_error
        self._hang = hang
        self._events = events
        self.posted: list[tuple[str, dict]] = []
        self.streamed: list[tuple[str, list[dict], float]] = []
        self.offline_count = 0
        self.close_count = 0

    async def connect(self):
        if self._connect_error is not None:
            raise self._connect_error
        if self._hang:
            return {"sandbox_id": "sbx-hang"}, _never()
        return {"sandbox_id": "sbx-fake"}, _aiter(self._calls)

    async def post_result(self, call_id: str, body: dict) -> None:
        self.posted.append((call_id, dict(body)))
        if self._events is not None:
            self._events.append(f"post:{call_id}:{body.get('stage')}")

    async def post_stream_result(self, call_id: str, lines, *, deadline_s: float) -> None:
        self.streamed.append((call_id, list(lines), deadline_s))
        if self._events is not None:
            self._events.append(f"post-stream:{call_id}")

    async def post_offline(self) -> None:
        self.offline_count += 1
        if self._events is not None:
            self._events.append("offline")

    async def close(self) -> None:
        self.close_count += 1
        if self._events is not None:
            self._events.append("closed")


class BrokenOfflineClient(FakeClient):
    """post_offline 必炸的替身：验证优雅下线的尽力而为语义。"""

    async def post_offline(self) -> None:
        raise TransportError("offline: HTTP 500")


class FakeFactory:
    """按脚本顺序发放 client 的工厂替身。"""

    def __init__(self, clients: list[FakeClient]) -> None:
        self._clients = list(clients)
        self.created: list[FakeClient] = []

    def __call__(self) -> FakeClient:
        client = self._clients.pop(0)
        self.created.append(client)
        return client


class FakeExecutor:
    """执行器替身：记录参数，返回脚本化结果或抛脚本化异常。"""

    def __init__(self, result: dict | None = None, error: Exception | None = None) -> None:
        self._result = (
            result
            if result is not None
            else {
                "status": "ok",
                "stdout": "out\n",
                "stderr": "",
                "exit_code": 0,
                "error": None,
            }
        )
        self._error = error
        self.calls: list[tuple[str, str, float]] = []
        self.env_extras: list[dict[str, str] | None] = []

    def execute(
        self,
        command: str,
        virtual_cwd: str,
        timeout: float,
        env_extra: dict[str, str] | None = None,
        *,
        detach: bool = False,
    ) -> dict:
        self.calls.append((command, virtual_cwd, timeout))
        self.env_extras.append(env_extra)
        if self._error is not None:
            raise self._error
        return dict(self._result)


class SleepRecorder:
    """sleep_fn 替身：记录退避秒数、绝不真睡。"""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


async def _aiter(calls: list[ToolCall]):
    for call in calls:
        yield call


async def _never():
    await asyncio.Event().wait()  # 挂起等待取消：模拟常驻 SSE 无任务
    yield  # pragma: no cover - 永不抵达


# ---------- helpers ----------


def _cfg(policy: str = "none", data_root: Path | None = None) -> SandboxConfig:
    return SandboxConfig(
        server_url="https://lc.example",
        data_root=data_root if data_root is not None else Path("/tmp/sbx-workspaces"),
        confirm_policy=policy,
    )


def _call(
    call_id: str = "c1",
    *,
    op: str = "exec",
    payload: dict | None = None,
    timeout: float = 5.0,
) -> ToolCall:
    if payload is None:
        payload = {"command": "echo hi", "cwd": "/workspace/s1"}
    return ToolCall(call_id=call_id, op=op, payload=payload, timeout=timeout)


def _terminator() -> FakeClient:
    """终结 client：connect 即抛认证错误，让常驻循环自然退出。"""
    return FakeClient(connect_error=TransportAuthError("channel: HTTP 401"))


async def _run(cfg, factory, *, executor, auditor, sleep=None):
    """跑 run_daemon 直到 TransportAuthError 上抛；返回退避记录器。"""
    sleep_fn = sleep if sleep is not None else SleepRecorder()
    with pytest.raises(TransportAuthError):
        await run_daemon(
            cfg,
            pat=PAT,
            client_factory=factory,
            executor=executor,
            auditor=auditor,
            sleep_fn=sleep_fn,
        )
    return sleep_fn


# ---------- 放行路径 ----------


async def test_allow_path_posts_ack_then_executes_then_done():
    events: list[str] = []
    client = FakeClient(calls=[_call()], events=events)
    executor = FakeExecutor(
        result={"status": "ok", "stdout": "hi\n", "stderr": "", "exit_code": 0, "error": None}
    )
    auditor = MemoryAuditor()

    await _run(
        _cfg("none"),
        FakeFactory([client, _terminator()]),
        executor=executor,
        auditor=auditor,
    )

    # 短命令免 ack（watchdog 延迟 ack）：done 直接携带执行器五字段
    assert client.posted == [
        (
            "c1",
            {
                "stage": "done",
                "status": "ok",
                "stdout": "hi\n",
                "stderr": "",
                "exit_code": 0,
                "error": None,
            },
        ),
    ]
    assert events == ["post:c1:done", "closed"]  # 关旧连接后才重连
    # 执行器收到帧内原始 command/cwd/timeout
    assert executor.calls == [("echo hi", "/workspace/s1", 5.0)]
    # 流结束后重连前关闭旧连接
    assert client.close_count == 1


async def test_allow_path_audits_received_allowed_executed_per_session():
    client = FakeClient(
        calls=[
            _call("c1", payload={"command": "echo a", "cwd": "/workspace/s1"}),
            _call("c2", payload={"command": "echo b", "cwd": "/workspace/s2"}),
        ]
    )
    auditor = MemoryAuditor()

    await _run(
        _cfg("none"),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(),
        auditor=auditor,
    )

    assert [e["event"] for e in auditor.records["s1"]] == ["received", "allowed", "executed"]
    assert [e["event"] for e in auditor.records["s2"]] == ["received", "allowed", "executed"]
    assert "command" not in auditor.records["s1"][0]


async def test_exec_payload_env_passed_to_executor_sanitized():
    """exec 载荷的 env（服务端用户 env 变量）净化后透传 executor；非法条目丢弃。"""
    client = FakeClient(
        calls=[
            _call(
                payload={
                    "command": "echo $LC_FLAG",
                    "cwd": "/workspace/s6",
                    "env": {"LC_FLAG": "1", "bad": 3, "nope": None},
                }
            )
        ]
    )
    executor = FakeExecutor()

    await _run(
        _cfg("all"),
        FakeFactory([client, _terminator()]),
        executor=executor,
        auditor=MemoryAuditor(),
    )

    assert executor.env_extras == [{"LC_FLAG": "1"}]


async def test_exec_payload_env_absent_passes_none():
    client = FakeClient(calls=[_call()])
    executor = FakeExecutor()

    await _run(
        _cfg("all"),
        FakeFactory([client, _terminator()]),
        executor=executor,
        auditor=MemoryAuditor(),
    )

    assert executor.env_extras == [None]


async def test_exec_policy_all_executes_without_local_gate():
    """确认门已统一在服务端（spec §3.5）：daemon 收到即执行，policy=all 也不拦截。"""
    client = FakeClient(calls=[_call(payload={"command": "rm -rf /tmp/x", "cwd": "/workspace/s3"})])
    executor = FakeExecutor()

    await _run(
        _cfg("all"),
        FakeFactory([client, _terminator()]),
        executor=executor,
        auditor=MemoryAuditor(),
    )

    assert executor.calls == [("rm -rf /tmp/x", "/workspace/s3", 5.0)]
    assert [body for _, body in client.posted][0]["stage"] == "done"


class _SlowExecutor(FakeExecutor):
    """阻塞 0.15s 的执行器：跨过 watchdog 延时阈值（测试中调小）。"""

    def execute(self, command, virtual_cwd, timeout, env_extra=None, *, detach=False):
        time.sleep(0.15)
        return super().execute(command, virtual_cwd, timeout, env_extra)


async def test_long_exec_gets_delayed_ack_short_exec_skips_it(monkeypatch, tmp_path):
    """命令结果提速：短命令 done 直发（零 ack 往返）；长命令到点由 watchdog
    补 ack——服务端 30s ACK 死线不受影响。"""
    monkeypatch.setattr(daemon_module, "_EXEC_ACK_DELAY_S", 0.05)
    slow = FakeClient(
        calls=[_call(payload={"command": "sleep 1", "cwd": "/workspace/s1"}, timeout=30.0)]
    )
    fast = FakeClient(
        calls=[_call("c2", payload={"command": "echo hi", "cwd": "/workspace/s1"}, timeout=30.0)]
    )

    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([slow, _terminator()]),
        executor=_SlowExecutor(),
        auditor=MemoryAuditor(),
    )
    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([fast, _terminator()]),
        executor=FakeExecutor(),
        auditor=MemoryAuditor(),
    )

    # 长命令：ack（watchdog 补发）→ done
    assert [b.get("stage") for _, b in slow.posted] == ["ack", "done"]
    # 短命令：免 ack，done 直接到达
    assert [b.get("stage") for _, b in fast.posted] == ["done"]


async def test_late_call_rejected_as_expired(monkeypatch, tmp_path):
    """F3②：请求滞留（daemon 卡顿）到 exec 死线后拒绝执行——结果注定无人
    接收，done(expired) 快速失败且 executor 不被调用。

    （原用「慢 ack 占用执行窗口」触发；watchdog 延迟 ack 后 ack 不在执行
    关键路径上，改为直接拨快时钟触发同一条迟到检查。）
    """
    client = FakeClient(
        calls=[_call(payload={"command": "x", "cwd": "/workspace/s5"}, timeout=0.3)]
    )
    auditor = MemoryAuditor()

    real_monotonic = time.monotonic
    state = {"n": 0}

    def stepped_clock():
        # 第 1 次（received/started）取真实时刻，其后每次 +10s → 迟到检查必中
        state["n"] += 1
        return real_monotonic() + (10.0 if state["n"] > 1 else 0.0)

    # Keep the event loop on its real clock; only daemon deadline reads advance.
    monkeypatch.setattr(daemon_module, "time", SimpleNamespace(monotonic=stepped_clock))
    executor = FakeExecutor()
    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=executor,
        auditor=auditor,
    )

    assert client.posted == [("c1", {"stage": "done", "status": "error", "error": "expired"})]
    assert executor.calls == []
    assert [e["event"] for e in auditor.records["s5"]] == ["received", "allowed", "expired"]


# ---------- 执行结果透传 ----------


async def test_executor_timeout_result_translates_to_done_error_timeout():
    timeout_result = {
        "status": "error",
        "stdout": "",
        "stderr": "",
        "exit_code": None,
        "error": "timeout",
    }
    client = FakeClient(
        calls=[_call(payload={"command": "sleep 5", "cwd": "/workspace/s4"}, timeout=0.3)]
    )
    auditor = MemoryAuditor()

    await _run(
        _cfg("none"),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(result=timeout_result),
        auditor=auditor,
    )

    assert client.posted == [
        (
            "c1",
            {
                "stage": "done",
                "status": "error",
                "stdout": "",
                "stderr": "",
                "exit_code": None,
                "error": "timeout",
            },
        ),
    ]
    assert [e["event"] for e in auditor.records["s4"]] == ["received", "allowed", "executed"]


async def test_executor_raising_posts_error_done_and_keeps_channel():
    """非法 cwd 等执行器异常收敛为 done(error=str)，通道继续处理后续任务。"""
    error = ExecutorError("virtual_cwd 必须以 /workspace/ 开头: '/etc'")
    client = FakeClient(calls=[_call(payload={"command": "ls", "cwd": "/etc"})])
    executor = FakeExecutor(error=error)
    auditor = MemoryAuditor()

    await _run(
        _cfg("none"),
        FakeFactory([client, _terminator()]),
        executor=executor,
        auditor=auditor,
    )

    assert client.posted == [
        (
            "c1",
            {
                "stage": "done",
                "status": "error",
                "stdout": "",
                "stderr": "",
                "exit_code": None,
                "error": str(error),
            },
        ),
    ]
    # 非法 cwd 的 session_id 回落 unknown，审计仍完整
    assert [e["event"] for e in auditor.records["unknown"]] == ["received", "allowed", "executed"]


async def test_unsupported_op_posts_ack_then_error_done_without_confirm_or_execute():
    call = _call("c9", op="download", payload={"path": "a.txt", "cwd": "/workspace/s9"})
    client = FakeClient(calls=[call])
    executor = FakeExecutor()
    auditor = MemoryAuditor()

    await _run(
        _cfg("all"),  # 即使 all 也不应触发确认：op 不认识直接回错误
        FakeFactory([client, _terminator()]),
        executor=executor,
        auditor=auditor,
    )

    assert client.posted == [
        ("c9", {"stage": "done", "status": "error", "error": "unsupported op: download"}),
    ]
    assert executor.calls == []
    assert [e["event"] for e in auditor.records["s9"]] == ["received"]


async def test_non_positive_timeout_falls_back_to_default():
    """帧缺失/为 0 的 timeout 回落默认值，避免 communicate(timeout=0) 立即超时。"""
    client = FakeClient(calls=[_call(timeout=0.0)])
    executor = FakeExecutor()

    await _run(
        _cfg("none"),
        FakeFactory([client, _terminator()]),
        executor=executor,
        auditor=MemoryAuditor(),
    )

    assert executor.calls[0][2] == DEFAULT_EXEC_TIMEOUT_S


# ---------- 重连循环 ----------


async def test_connection_error_reconnects_with_backoff():
    flaky = FakeClient(connect_error=RuntimeError("connection refused"))
    good = FakeClient(calls=[])  # 连接成功但流立即结束
    auditor = MemoryAuditor()
    sleep = SleepRecorder()

    await _run(
        _cfg("none"),
        FakeFactory([flaky, good, _terminator()]),
        executor=FakeExecutor(),
        auditor=auditor,
        sleep=sleep,
    )

    # 三次建连：失败 → 成功（流结束）→ 认证终结
    assert len(sleep.delays) == 2
    for delay in sleep.delays:
        assert 0.8 <= delay <= 1.2, delay  # backoff_delay(1) 基线 1s ±20% 抖动
    assert flaky.close_count == 1
    assert good.close_count == 1


@pytest.mark.parametrize("lost_stage", ["ack", "done"])
@pytest.mark.parametrize("repush", [False, True])
async def test_reconnect_ends_interrupted_call_without_waiting_or_replaying(lost_stage, repush):
    class LostReply(FakeClient):
        async def post_result(self, call_id, body):
            if body.get("stage") == lost_stage:
                raise TransportError("connection lost")
            await super().post_result(call_id, body)

    call = _call("interrupted", op="cua_state" if lost_stage == "ack" else "exec")
    first = LostReply(calls=[call])
    reconnected = FakeClient(calls=[call] if repush else [])
    executor = FakeExecutor()
    await _run(
        _cfg(),
        FakeFactory([first, reconnected, _terminator()]),
        executor=executor,
        auditor=MemoryAuditor(),
    )
    assert len(executor.calls) == (1 if lost_stage == "done" else 0)
    assert len(reconnected.posted) == 1
    call_id, result = reconnected.posted[0]
    assert call_id == "interrupted"
    assert result["stage"] == "done" and result["status"] == "error"
    assert "unknown" in result["error"] and "inspect" in result["error"]


async def test_interrupted_report_is_retried_until_the_server_accepts_it():
    class LostReport(FakeClient):
        async def post_result(self, call_id, body):
            raise TransportError("reply lost")

    dedupe = daemon_module._CallDedupe()
    dedupe.remember("interrupted")
    with pytest.raises(TransportError):
        await dedupe.report_interrupted(LostReport())
    assert not dedupe.is_terminal("interrupted")
    accepted = FakeClient()
    await dedupe.report_interrupted(accepted)
    await dedupe.report_interrupted(accepted)
    assert len(accepted.posted) == 1
    assert dedupe.is_terminal("interrupted")


async def test_expired_interrupted_report_does_not_block_other_results():
    class ExpiredReport(FakeClient):
        async def post_result(self, call_id, body):
            if call_id == "expired":
                raise ResultRejectedError("assignment expired")
            await super().post_result(call_id, body)

    dedupe = daemon_module._CallDedupe()
    dedupe.remember("expired")
    dedupe.remember("pending")
    accepted = ExpiredReport()
    await dedupe.report_interrupted(accepted)
    assert dedupe.is_terminal("expired") and dedupe.is_terminal("pending")
    assert [call_id for call_id, _ in accepted.posted] == ["pending"]


async def test_reconnect_reports_acked_calls_cancelled_while_waiting_for_another_call(monkeypatch):
    async def blocked(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(daemon_module, "_process_cua_call", blocked)
    dedupe = daemon_module._CallDedupe()
    client = FakeClient()
    task = asyncio.create_task(
        daemon_module._handle_channel(
            client,
            _aiter([_call("first", op="cua_state"), _call("queued", op="cua_state")]),
            cfg=_cfg(),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
            dedupe=dedupe,
        )
    )
    try:
        async with asyncio.timeout(1):
            while len(client.posted) < 2:
                await asyncio.sleep(0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    reconnected = FakeClient()
    await dedupe.report_interrupted(reconnected)
    assert {call_id for call_id, _ in reconnected.posted} == {"first", "queued"}


async def test_backoff_resets_after_successful_connect():
    """连接成功清零退避：第二次退避仍是基线 1s 而非翻倍到 2s。"""
    first = FakeClient(calls=[])
    second = FakeClient(calls=[])
    sleep = SleepRecorder()

    await _run(
        _cfg("none"),
        FakeFactory([first, second, _terminator()]),
        executor=FakeExecutor(),
        auditor=MemoryAuditor(),
        sleep=sleep,
    )

    assert len(sleep.delays) == 2
    for delay in sleep.delays:
        assert 0.8 <= delay <= 1.2, delay


# ---------- 优雅下线 ----------


async def test_graceful_shutdown_orders_offline_close_then_audit():
    events: list[str] = []
    client = FakeClient(events=events)
    auditor = MemoryAuditor(events=events)

    await _graceful_shutdown(client, auditor)

    assert events == ["offline", "closed", "audit:daemon:shutdown"]
    assert client.offline_count == 1
    assert client.close_count == 1


async def test_graceful_shutdown_tolerates_offline_failure():
    client = BrokenOfflineClient()
    auditor = MemoryAuditor()

    await _graceful_shutdown(client, auditor)  # offline 失败不得阻断 close/审计

    assert client.close_count == 1
    assert [e["event"] for e in auditor.records["daemon"]] == ["shutdown"]


async def test_cancellation_triggers_graceful_shutdown():
    """取消（SIGTERM/SIGINT 等价物）→ post_offline + close + 审计 shutdown。"""
    events: list[str] = []
    client = FakeClient(hang=True, events=events)
    auditor = MemoryAuditor(events=events)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            run_daemon(
                _cfg("none"),
                pat=PAT,
                client_factory=lambda: client,
                executor=FakeExecutor(),
                auditor=auditor,
                sleep_fn=SleepRecorder(),
            ),
            timeout=0.2,
        )

    assert events == ["offline", "closed", "audit:daemon:shutdown"]


# ---------- CLI run / version 子命令 ----------


def _ns() -> argparse.Namespace:
    return argparse.Namespace()


def test_cmd_run_without_pat_returns_1(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: SandboxConfig())
    monkeypatch.setattr(cli, "load_pat", lambda **kwargs: None)
    assert cli.cmd_run(_ns()) == 1
    assert "login" in capsys.readouterr().err


def test_cmd_run_auth_error_returns_1_with_relogin_hint(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_pat", lambda **kwargs: PAT)
    monkeypatch.setattr(cli, "load_config", lambda: SandboxConfig())

    async def fake_daemon(cfg, *, pat):
        raise TransportAuthError("channel: HTTP 401")

    monkeypatch.setattr(cli, "run_daemon", fake_daemon)
    assert cli.cmd_run(_ns()) == 1
    assert "login" in capsys.readouterr().err


# ---------- 426 版本门消费（M4 T8：UpdateRequiredError 停机退出） ----------


async def test_run_daemon_update_required_stops_without_backoff_or_offline(capsys):
    """服务端 426 拒连（UpdateRequiredError）：打印升级提示后上抛停机——
    不退避重连（版本不会自己变新）、不 post_offline（本 daemon 从未注册，
    offline 只会误踢同账号在线的新版本 daemon）。"""
    client = FakeClient(
        connect_error=UpdateRequiredError("channel: daemon version 0.0.1 is below minimum 0.1.0")
    )
    factory = FakeFactory([client])
    sleep_fn = SleepRecorder()
    auditor = MemoryAuditor()

    with pytest.raises(UpdateRequiredError):
        await run_daemon(
            _cfg("none"),
            pat=PAT,
            client_factory=factory,
            executor=FakeExecutor(),
            auditor=auditor,
            sleep_fn=sleep_fn,
        )

    assert sleep_fn.delays == []  # 不退避
    assert len(factory.created) == 1  # 不重连：只创建过一次 client
    assert client.offline_count == 0  # 不 offline（防误踢在线 daemon）
    assert client.close_count == 1  # 但连接池仍被关闭
    assert not auditor.records.get("daemon")  # 无 shutdown 审计（从未上线）
    err = capsys.readouterr().err
    assert "lambchat_sandbox update" in err


def test_cmd_run_update_required_returns_1_with_update_hint(monkeypatch, capsys):
    """CLI 消费：UpdateRequiredError → 退出码 1（升级指引由 daemon 主循环打印，
    CLI 不重复刷屏）；不得误报成 login 提示或优雅下线。"""
    monkeypatch.setattr(cli, "load_pat", lambda **kwargs: PAT)
    monkeypatch.setattr(cli, "load_config", lambda: SandboxConfig())

    async def fake_daemon(cfg, *, pat):
        raise UpdateRequiredError("channel: daemon version 0.0.1 is below minimum 0.1.0")

    monkeypatch.setattr(cli, "run_daemon", fake_daemon)
    assert cli.cmd_run(_ns()) == 1
    captured = capsys.readouterr()
    assert "login" not in captured.err  # 不是 PAT 问题
    assert "下线" not in captured.out  # 不是优雅中断
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("exc", [KeyboardInterrupt, asyncio.CancelledError])
def test_cmd_run_interrupt_flavors_return_0(monkeypatch, capsys, exc):
    """SIGINT→KeyboardInterrupt、SIGTERM→CancelledError：都视为优雅下线。"""
    monkeypatch.setattr(cli, "load_pat", lambda **kwargs: PAT)
    monkeypatch.setattr(cli, "load_config", lambda: SandboxConfig())

    async def fake_daemon(cfg, *, pat):
        raise exc

    monkeypatch.setattr(cli, "run_daemon", fake_daemon)
    assert cli.cmd_run(_ns()) == 0
    assert "下线" in capsys.readouterr().out


def test_cmd_run_invokes_run_daemon_with_loaded_config_and_pat(monkeypatch):
    monkeypatch.setattr(cli, "load_pat", lambda **kwargs: PAT)
    cfg = SandboxConfig()
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    seen: dict[str, object] = {}

    async def fake_daemon(rcfg, *, pat):
        seen["cfg"] = rcfg
        seen["pat"] = pat

    monkeypatch.setattr(cli, "run_daemon", fake_daemon)
    assert cli.cmd_run(_ns()) == 0
    assert seen == {"cfg": cfg, "pat": PAT}


def test_main_config_error_is_friendly(monkeypatch, capsys):
    """顶层 ConfigError 捕获（M4 T8）：坏配置 → stderr 一行友好提示 +
    退出码 1，不吐 traceback（对齐 SelfUpdateError/网络错误的既有口径）。"""
    from lambchat_sandbox.config import ConfigError

    def boom_load():
        raise ConfigError("invalid JSON in /tmp/x/sandbox.json: Expecting value")

    monkeypatch.setattr(cli, "load_pat", lambda **kwargs: PAT)
    monkeypatch.setattr(cli, "load_config", boom_load)
    assert cli.main(["run"]) == 1
    err = capsys.readouterr().err
    assert "配置" in err
    assert "sandbox.json" in err
    assert "Traceback" not in err


def test_cmd_version_prints_package_version(capsys):
    """CLI version 子命令：打印包 __version__（与服务端 daemon_version 同源）。"""
    from lambchat_sandbox import __version__

    assert cli.cmd_version(_ns()) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_main_dispatches_version_subcommand(capsys):
    from lambchat_sandbox import __version__

    assert cli.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


# ---------- fs op 分发（M4 T3.5：win32 结构化文件操作直达 daemon） ----------


def _fs_call(
    call_id: str = "c1",
    *,
    op: str = "fs_read",
    payload: dict | None = None,
    timeout: float = 5.0,
) -> ToolCall:
    if payload is None:
        payload = {"path": "f.txt", "cwd": "/workspace/s1"}
    return ToolCall(call_id=call_id, op=op, payload=payload, timeout=timeout)


async def test_fs_read_dispatches_to_fsops_and_done_carries_result(tmp_path):
    """fs_read 真文件系统端到端：ack → done(status=ok, result=分页字段)；executor 不被触碰。"""
    (tmp_path / "s1").mkdir()
    (tmp_path / "s1" / "f.txt").write_text("l1\nl2\n", encoding="utf-8")
    client = FakeClient(
        calls=[_fs_call(payload={"path": "f.txt", "cwd": "/workspace/s1", "offset": 0, "limit": 1})]
    )
    executor = FakeExecutor()
    auditor = MemoryAuditor()

    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=executor,
        auditor=auditor,
    )

    assert client.posted == [
        ("c1", {"stage": "ack"}),
        (
            "c1",
            {
                "stage": "done",
                "status": "ok",
                "result": {
                    "encoding": "utf-8",
                    "content": "l1",
                    "total_lines": 2,
                    "start_line": 1,
                    "end_line": 1,
                    "next_offset": 1,
                },
            },
        ),
    ]
    assert executor.calls == []
    events = [e["event"] for e in auditor.records["s1"]]
    assert events == ["received", "allowed", "executed"]
    received = auditor.records["s1"][0]
    assert received["op"] == "fs_read" and "path" not in received


async def test_fs_write_executes_directly_under_policy_all(tmp_path):
    """写类 fs op 到达即执行（确认在服务端完成）：policy=all 也不拦截，真实落盘。"""
    client = FakeClient(
        calls=[
            _fs_call(
                op="fs_write",
                payload={"path": "sub/a.txt", "cwd": "/workspace/s1", "content_b64": "aGVsbG8="},
            )
        ]
    )
    auditor = MemoryAuditor()

    await _run(
        _cfg("all", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(),
        auditor=auditor,
    )

    assert (tmp_path / "s1" / "sub" / "a.txt").read_text(encoding="utf-8") == "hello"
    assert client.posted[0] == ("c1", {"stage": "ack"})
    assert client.posted[1] == ("c1", {"stage": "done", "status": "ok", "result": {}})
    assert [e["event"] for e in auditor.records["s1"]] == ["received", "allowed", "executed"]


async def test_fs_read_executes_under_commands_policy(tmp_path):
    """读类 fs op 照常执行（确认语义整体在服务端，daemon 不区分读写门控）。"""
    (tmp_path / "s1").mkdir()
    client = FakeClient(calls=[_fs_call()])
    auditor = MemoryAuditor()

    await _run(
        _cfg("commands", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(),
        auditor=auditor,
    )

    assert client.posted[1][1]["status"] == "ok"


class _UploadStreamClient(FakeClient):
    """get_stream 替身：脚本化帧字节分片（fs_upload_stream 的服务端拉流侧）。"""

    def __init__(self, chunks: list[bytes], **kwargs) -> None:
        super().__init__(**kwargs)
        self._stream_chunks = chunks

    def get_stream(self, call_id: str, *, deadline_s: float):
        chunks = self._stream_chunks

        class _Ctx:
            async def __aenter__(self):
                async def gen():
                    for c in chunks:
                        yield c

                return gen()

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


async def test_fs_upload_stream_dispatches_to_stream_handler_and_writes_file(tmp_path):
    """fs_upload_stream 必须路由进流式处理器并真实落盘。

    bb3cd54d 加入上传流式时漏把该 op 加进 fsops.STREAM_OPS——daemon 分发
    条件 ``call.op in STREAM_OPS`` 永不命中，上传快路径整条从未生效（回
    unsupported op，生产端粘滞降级到分块 base64）。本用例钉住路由：ack →
    单 GET 拉帧 → 写盘 → done(written)。"""
    from lambchat_sandbox.frames import FRAME_DATA, FRAME_EOF, FRAME_META, encode_frame

    (tmp_path / "s1").mkdir()
    frames = b"".join(
        [
            encode_frame(FRAME_META, b'{"size": 11}'),
            encode_frame(FRAME_DATA, b"hello "),
            encode_frame(FRAME_DATA, b"world"),
            encode_frame(FRAME_EOF),
        ]
    )
    client = _UploadStreamClient(
        chunks=[frames[:5], frames[5:]],
        calls=[
            _fs_call(
                op="fs_upload_stream",
                payload={"path": "up.bin", "cwd": "/workspace/s1", "max_bytes": 1024},
            )
        ],
    )
    auditor = MemoryAuditor()

    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(),
        auditor=auditor,
    )

    assert client.posted == [
        ("c1", {"stage": "ack"}),
        ("c1", {"stage": "done", "status": "ok", "result": {"written": 11}}),
    ]
    assert (tmp_path / "s1" / "up.bin").read_bytes() == b"hello world"
    assert [e["event"] for e in auditor.records["s1"]] == ["received", "allowed", "executed"]


async def test_fs_download_stream_ack_then_single_stream_post(tmp_path):
    """fs_download_stream：ack 照常，整个文件走一个流式 POST（行=fsops 流生成器）。"""

    (tmp_path / "s1").mkdir()
    body = b"stream-body"
    (tmp_path / "s1" / "f.bin").write_bytes(body)
    client = FakeClient(
        calls=[
            _fs_call(
                op="fs_download_stream",
                payload={"path": "f.bin", "cwd": "/workspace/s1"},
                timeout=42.0,
            )
        ]
    )
    auditor = MemoryAuditor()

    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(),
        auditor=auditor,
    )

    assert client.posted == [("c1", {"stage": "ack"})]  # 无 done：结果全在流里
    from lambchat_sandbox.frames import FRAME_DATA, FRAME_EOF, FRAME_META

    (call_id, frames, deadline) = client.streamed[0]
    assert call_id == "c1" and deadline == 42.0
    assert frames[0] == (FRAME_META, b'{"size": %d}' % len(body))
    assert frames[1] == (FRAME_DATA, body)
    assert frames[-1] == (FRAME_EOF, b"")
    assert [e["event"] for e in auditor.records["s1"]] == ["received", "allowed", "executed"]


async def test_fs_download_stream_file_error_flows_as_error_line(tmp_path):
    """缺文件：错误行随流送出（单行 error），通道不断。"""
    (tmp_path / "s1").mkdir()
    client = FakeClient(
        calls=[
            _fs_call(op="fs_download_stream", payload={"path": "missing", "cwd": "/workspace/s1"})
        ]
    )

    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(),
        auditor=MemoryAuditor(),
    )

    from lambchat_sandbox.frames import FRAME_ERROR

    ftype, payload = client.streamed[0][1][0]
    assert ftype == FRAME_ERROR
    import json as _json

    assert _json.loads(payload)["error"] == "file_not_found"


async def test_fs_download_stream_invalid_cwd_converges_to_error_done(tmp_path):
    """非法 cwd（ExecutorError）收敛为 error done，不炸通道——与 fs op 同语义。"""
    client = FakeClient(
        calls=[_fs_call(op="fs_download_stream", payload={"path": "f", "cwd": "/etc"})]
    )
    auditor = MemoryAuditor()

    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(),
        auditor=auditor,
    )

    assert client.posted[-1] == (
        "c1",
        {
            "stage": "done",
            "status": "error",
            "error": "virtual_cwd 必须以 /workspace/ 开头: '/etc'",
        },
    )
    assert client.streamed == []


async def test_fs_op_file_level_error_is_ok_status_with_result_error(tmp_path):
    """路径逃逸等结果级错误：done(status=ok, result.error=…)——模型可改路径重试。"""
    client = FakeClient(
        calls=[_fs_call(op="fs_read", payload={"path": "../../etc/passwd", "cwd": "/workspace/s1"})]
    )
    auditor = MemoryAuditor()

    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(),
        auditor=auditor,
    )

    body = client.posted[1][1]
    assert body["status"] == "ok"
    assert "escape" in body["result"]["error"]
    assert [e["event"] for e in auditor.records["s1"]] == ["received", "allowed", "executed"]


async def test_fs_op_crash_converges_to_error_done_and_keeps_channel(tmp_path, monkeypatch):
    """fsops 内部异常收敛为 done(status=error)，通道继续处理后续任务。"""
    from lambchat_sandbox import daemon as daemon_module

    def boom(op, payload, data_root):
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(daemon_module, "handle_fs_op", boom)
    ok_call = _call("c2", payload={"command": "echo ok", "cwd": "/workspace/s2"})
    client = FakeClient(calls=[_fs_call("c1"), ok_call])
    executor = FakeExecutor()
    auditor = MemoryAuditor()

    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=executor,
        auditor=auditor,
    )

    assert client.posted[0] == ("c1", {"stage": "ack"})
    assert client.posted[1] == (
        "c1",
        {"stage": "done", "status": "error", "error": "disk exploded"},
    )
    assert client.posted[2][1]["status"] == "ok"  # 后续 exec 正常（免 ack 直发 done）
    assert [e["event"] for e in auditor.records["s1"]] == ["received", "allowed", "executed"]


async def test_fs_op_invalid_cwd_converges_to_error_done(tmp_path):
    """非法 cwd 的 fs op：ExecutorError → done(status=error)，不断连。"""
    client = FakeClient(calls=[_fs_call(payload={"path": "f.txt", "cwd": "/etc"})])
    auditor = MemoryAuditor()

    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(),
        auditor=auditor,
    )

    body = client.posted[1][1]
    assert body["status"] == "error"
    assert "workspace" in body["error"]
    # 非法 cwd 的 session_id 回落 unknown
    assert [e["event"] for e in auditor.records["unknown"]] == ["received", "allowed", "executed"]


# ---------- 内嵌 Python 运行时装配（M4 T4：ensure_runtime + PATH 前置） ----------


async def _run_with_real_executor(cfg, monkeypatch, *, ensure_result, data_root):
    """不注入 executor（走 daemon 自建路径），monkeypatch pbs.ensure_runtime。

    返回 (client, ensure_calls)：client 收到一条 `echo $PATH` 的 exec 调用。
    """
    from lambchat_sandbox import daemon as daemon_module
    from lambchat_sandbox.executor import Executor

    ensure_calls: list[tuple] = []

    def fake_ensure(resources_dir, install_root):
        ensure_calls.append((resources_dir, install_root))
        return ensure_result

    monkeypatch.setattr(daemon_module.pbs, "ensure_runtime", fake_ensure)
    assert daemon_module.Executor is Executor  # 同一对象：monkeypatch ensure 即全链生效

    client = FakeClient(calls=[_call(payload={"command": "echo $PATH", "cwd": "/workspace/s1"})])
    auditor = MemoryAuditor()
    with pytest.raises(TransportAuthError):
        await run_daemon(
            cfg,
            pat=PAT,
            client_factory=FakeFactory([client, _terminator()]),
            auditor=auditor,
            sleep_fn=SleepRecorder(),
        )
    return client, ensure_calls


async def test_daemon_prepends_ensure_runtime_bin_dir_to_executor_path(tmp_path, monkeypatch):
    """embedded_python=true（默认）：daemon 启动装配内嵌运行时，executor 子进程
    PATH 首段是 ensure_runtime 返回的 bin 目录。"""
    fake_bin = tmp_path / "embedded-bin"
    cfg = _cfg("none", data_root=tmp_path)
    client, ensure_calls = await _run_with_real_executor(
        cfg, monkeypatch, ensure_result=fake_bin, data_root=tmp_path
    )

    assert ensure_calls == [(None, None)]  # 默认 resources/install 路径交给 pbs 模块
    done = client.posted[0][1]
    assert done["status"] == "ok"
    assert done["stdout"].strip().split(":")[0] == str(fake_bin)


async def test_daemon_skips_ensure_runtime_when_embedded_python_false(tmp_path, monkeypatch):
    """embedded_python=false：不装配、不前置（走系统 PATH）。"""
    from lambchat_sandbox import daemon as daemon_module

    def boom_ensure(resources_dir, install_root):  # pragma: no cover - 调用即失败
        raise AssertionError("embedded_python=false 不应调用 ensure_runtime")

    monkeypatch.setattr(daemon_module.pbs, "ensure_runtime", boom_ensure)
    cfg = SandboxConfig(
        server_url="https://lc.example",
        data_root=tmp_path,
        confirm_policy="none",
        embedded_python=False,
    )
    client = FakeClient(calls=[_call(payload={"command": "echo $PATH", "cwd": "/workspace/s1"})])
    with pytest.raises(TransportAuthError):
        await run_daemon(
            cfg,
            pat=PAT,
            client_factory=FakeFactory([client, _terminator()]),
            auditor=MemoryAuditor(),
            sleep_fn=SleepRecorder(),
        )

    done = client.posted[0][1]
    assert done["status"] == "ok"
    # PATH 首段是系统 PATH 首段（未被注入任何目录）
    assert done["stdout"].strip().split(":")[0] == os.environ["PATH"].split(":")[0]


async def test_daemon_falls_back_to_system_path_when_no_tarball(tmp_path, monkeypatch):
    """ensure_runtime 返回 None（无归档回退）：daemon 照常启动执行（仅告警）。"""
    cfg = _cfg("none", data_root=tmp_path)
    client, ensure_calls = await _run_with_real_executor(
        cfg, monkeypatch, ensure_result=None, data_root=tmp_path
    )
    assert ensure_calls  # 装配尝试发生过
    assert client.posted[0][1]["status"] == "ok"
    assert client.posted[0][1]["exit_code"] == 0


async def test_daemon_falls_back_when_ensure_runtime_raises(tmp_path, monkeypatch):
    """ensure_runtime 崩溃不阻断启动：回退系统 PATH 继续执行任务。"""
    from lambchat_sandbox import daemon as daemon_module

    def explode(resources_dir, install_root):
        raise RuntimeError("disk full")

    monkeypatch.setattr(daemon_module.pbs, "ensure_runtime", explode)
    cfg = _cfg("none", data_root=tmp_path)
    client = FakeClient(calls=[_call(payload={"command": "echo ok", "cwd": "/workspace/s1"})])
    with pytest.raises(TransportAuthError):
        await run_daemon(
            cfg,
            pat=PAT,
            client_factory=FakeFactory([client, _terminator()]),
            auditor=MemoryAuditor(),
            sleep_fn=SleepRecorder(),
        )

    assert client.posted[0][1] == {
        "stage": "done",
        "status": "ok",
        "stdout": "ok\n",
        "stderr": "",
        "exit_code": 0,
        "error": None,
    }


# ---------------------------------------------------------------------------
# Windows SIGBREAK fallback：Proactor 事件循环无 add_signal_handler 时的
# 同步信号处理器路径（经 call_soon_threadsafe 走同一条任务取消/优雅下线路）
# ---------------------------------------------------------------------------


async def test_sigbreak_fallback_installs_sync_handler_when_loop_unsupported(monkeypatch):
    """add_signal_handler 不可用（Windows Proactor）且存在 SIGBREAK 时，
    经 signal.signal 注册同步处理器（call_soon_threadsafe 取消任务）。"""
    import signal as signal_module

    from lambchat_sandbox import daemon as daemon_module

    loop = asyncio.get_running_loop()

    def _not_implemented(sig, callback):
        raise NotImplementedError("ProactorEventLoop")

    monkeypatch.setattr(loop, "add_signal_handler", _not_implemented)
    monkeypatch.setattr(signal_module, "SIGBREAK", signal_module.SIGUSR1, raising=False)

    installed = daemon_module._install_sigterm_cancel()
    try:
        assert ("signal", signal_module.SIGUSR1) in installed
        handler = signal_module.getsignal(signal_module.SIGUSR1)
        assert callable(handler)  # 同步处理器已注册
    finally:
        daemon_module._remove_signal_handlers(installed)


async def test_no_signal_support_returns_empty(monkeypatch):
    """无 SIGBREAK（非 Windows）且 loop 不支持：返回空（依赖 SIGINT/外部取消）。"""
    import signal as signal_module

    from lambchat_sandbox import daemon as daemon_module

    loop = asyncio.get_running_loop()

    def _not_implemented(sig, callback):
        raise NotImplementedError

    monkeypatch.setattr(loop, "add_signal_handler", _not_implemented)
    monkeypatch.delattr(signal_module, "SIGBREAK", raising=False)

    installed = daemon_module._install_sigterm_cancel()
    assert installed == []


# ----------
# call_id 去重 × 断联日志（2026-09-09 生产断联加固）
# ----------


async def test_duplicate_call_id_executes_once():
    """dispatch 断联重推是 at-least-once 投递：daemon 按 call_id 去重，重复
    帧记 audit 后跳过——重复执行用户机器上的命令是不可接受的副作用。"""
    client = FakeClient(calls=[_call("c1"), _call("c1"), _call("c2")])
    executor = FakeExecutor(
        result={"status": "ok", "stdout": "hi\n", "stderr": "", "exit_code": 0, "error": None}
    )
    auditor = MemoryAuditor()

    await _run(
        _cfg("none"),
        FakeFactory([client, _terminator()]),
        executor=executor,
        auditor=auditor,
    )

    # c1 只执行一次、c2 一次；done 也只各回一次
    assert len(executor.calls) == 2
    dones = [cid for cid, body in client.posted if body.get("stage") == "done"]
    assert dones == ["c1", "c2"]
    # 重复帧可能在首次执行结束前到达，此时补 ACK；终态无需再发。
    acks = [cid for cid, body in client.posted if body.get("stage") == "ack"]
    assert acks in ([], ["c1"])

    # 重复帧有专属审计记录，可事后核对
    duplicates = [
        event
        for records in auditor.records.values()
        for event in records
        if event.get("event") == "duplicate_skipped"
    ]
    assert len(duplicates) == 1
    assert duplicates[0]["call_id"] == "c1"


async def test_channel_break_logs_exception_type(capsys):
    """空消息异常（httpx.ReadTimeout/ConnectTimeout 的 str 为空串）断联时，
    日志必须带异常类型：『通道断开: ReadTimeout: 』而非『通道断开: 』——
    盲日志是 2026-09-09 断联排查的硬伤。"""

    class _EmptyTimeoutError(Exception):
        """str() 为空的异常替身（httpx 超时族的形态）。"""

    async def calls_then_break():
        yield _call("c1")
        raise _EmptyTimeoutError()

    class BreakAfterCall(FakeClient):
        async def connect(self):
            return {"sandbox_id": "sbx-fake"}, calls_then_break()

    breaker = BreakAfterCall(calls=[])
    terminator = _terminator()

    with pytest.raises(TransportAuthError):
        await run_daemon(
            _cfg("none"),
            pat=PAT,
            client_factory=FakeFactory([breaker, terminator]),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
            sleep_fn=SleepRecorder(),
        )

    err = capsys.readouterr().err
    assert "通道断开: _EmptyTimeoutError" in err


async def test_fs_op_executes_off_event_loop_thread(tmp_path, monkeypatch):
    """fs op 是同步磁盘 IO+base64（grep 无时间预算可达分钟级），曾内联跑在
    daemon 事件循环上——SSE 读循环与 watchdog ack 全停摆。exec 走 to_thread，
    fs op 必须同待遇。"""
    import threading

    from lambchat_sandbox import daemon as daemon_module

    seen_threads = []

    def record(op, payload, data_root):
        del op, payload, data_root
        seen_threads.append(threading.current_thread())
        return {"ok": True}

    monkeypatch.setattr(daemon_module, "handle_fs_op", record)
    client = FakeClient(
        calls=[_fs_call(op="fs_read", payload={"path": "f", "cwd": "/workspace/s1"})]
    )
    auditor = MemoryAuditor()

    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(),
        auditor=auditor,
    )

    assert client.posted[-1][1]["status"] == "ok"
    assert seen_threads, "handle_fs_op 未被调用"
    assert all(t is not threading.main_thread() for t in seen_threads)


async def test_cua_op_converges_structured_result(tmp_path):
    """cua op：走 to_thread 执行、结果进 result 字段；未授权/不支持平台都
    收敛为结构化 error（不炸通道、不卡死）。"""
    client = FakeClient(calls=[_fs_call(op="cua_status", payload={})])
    auditor = MemoryAuditor()

    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(),
        auditor=auditor,
    )

    body = client.posted[-1][1]
    assert body["status"] == "ok"
    result = body["result"]
    # 本机平台决定 platform 值：CI(Linux)=unsupported，mac=darwin——都是契约内
    assert result.get("platform") in ("darwin", "win32", "linux", "unsupported")
    assert "ready" in result


@pytest.mark.parametrize(
    "failure",
    [
        TransportError("get_stream: HTTP 409"),
        httpx.ReadError("network disconnected"),
        httpx.ReadTimeout("read timed out"),
    ],
)
async def test_upload_stream_transport_failure_reports_done_before_reconnect(tmp_path, failure):
    class FailedStreamClient(_UploadStreamClient):
        def get_stream(self, call_id: str, *, deadline_s: float):
            raise failure

    client = FailedStreamClient(
        [],
        calls=[
            _fs_call(
                op="fs_upload_stream",
                payload={"path": "test.bin", "cwd": "/workspace/s1"},
            )
        ],
    )
    await _run(
        _cfg("none", data_root=tmp_path),
        FakeFactory([client, _terminator()]),
        executor=FakeExecutor(),
        auditor=MemoryAuditor(),
    )
    assert client.posted == [
        ("c1", {"stage": "ack"}),
        ("c1", {"stage": "done", "status": "error", "error": "stream_transport_failed"}),
    ]


@pytest.mark.parametrize("failure", [httpx.ReadError("get failed"), TransportAuthError("expired")])
async def test_upload_stream_failed_result_preserves_original_error(tmp_path, failure):
    class FailedResultClient(_UploadStreamClient):
        def get_stream(self, call_id: str, *, deadline_s: float):
            raise failure

        async def post_result(self, call_id: str, body: dict) -> None:
            raise httpx.ConnectError("result unavailable")

    with pytest.raises(type(failure)) as caught:
        await daemon_module._process_upload_stream_call(
            FailedResultClient([]),
            _fs_call(op="fs_upload_stream", payload={"path": "test.bin", "cwd": "/workspace/s1"}),
            session_id="s1",
            path="test.bin",
            started=time.monotonic(),
            cfg=_cfg("none", data_root=tmp_path),
            auditor=MemoryAuditor(),
        )
    assert caught.value is failure


async def test_rejected_ack_skips_action_and_keeps_channel(monkeypatch):
    class RejectFirstClient(FakeClient):
        async def post_result(self, call_id, body):
            if call_id == "expired":
                raise ResultRejectedError("post_result: HTTP 409")
            await super().post_result(call_id, body)

    handled = []

    async def handle_cua(call_client, call, **kwargs):
        handled.append(call.call_id)

    monkeypatch.setattr(daemon_module, "_process_cua_call", handle_cua)
    client = RejectFirstClient()
    auditor = MemoryAuditor()
    await daemon_module._handle_channel(
        client,
        _aiter([_call("expired", op="cua_state"), _call("next", op="cua_state")]),
        cfg=_cfg(),
        executor=lambda *args: None,
        auditor=auditor,
    )
    assert handled == ["next"]
    assert client.offline_count == 0
    assert any(
        event["event"] == "result_rejected"
        for records in auditor.records.values()
        for event in records
    )


async def test_completed_duplicates_do_not_block_next_file_read(tmp_path):
    (tmp_path / "s1").mkdir()
    (tmp_path / "s1" / "f.txt").write_text("original")

    class SlowDuplicateClient(FakeClient):
        completed = False
        duplicate_http_attempts = 0

        async def post_result(self, call_id, body):
            if call_id == "finished" and body.get("stage") == "ack" and self.completed:
                self.duplicate_http_attempts += 1
                await asyncio.Event().wait()
            await super().post_result(call_id, body)
            if call_id == "finished" and body.get("stage") == "done":
                self.completed = True

    client = SlowDuplicateClient()
    executor = FakeExecutor()
    await asyncio.wait_for(
        daemon_module._handle_channel(
            client,
            _aiter([_call("finished"), *[_call("finished") for _ in range(3)], _fs_call("read")]),
            cfg=_cfg(data_root=tmp_path),
            executor=executor,
            auditor=MemoryAuditor(),
            dedupe=daemon_module._CallDedupe(),
        ),
        0.5,
    )
    assert client.duplicate_http_attempts == 0
    assert len(executor.calls) == 1
    assert any(
        cid == "read" and body.get("result", {}).get("content") == "original"
        for cid, body in client.posted
    )


async def test_unresolved_duplicate_still_reacks_without_reexecuting():
    dedupe = daemon_module._CallDedupe()
    assert dedupe.remember("pending")
    client, executor = FakeClient(), FakeExecutor()
    await daemon_module._handle_channel(
        client,
        _aiter([_call("pending"), _call("pending")]),
        cfg=_cfg(),
        executor=executor,
        auditor=MemoryAuditor(),
        dedupe=dedupe,
    )
    assert client.posted == [("pending", {"stage": "ack"}), ("pending", {"stage": "ack"})]
    assert executor.calls == []


async def test_lost_done_reply_keeps_duplicate_reack_after_reconnection():
    class LostReplyClient(FakeClient):
        async def post_result(self, call_id, body):
            if body.get("stage") == "done":
                raise TransportError("unconfirmed done reply")
            await super().post_result(call_id, body)

    dedupe, executor = daemon_module._CallDedupe(), FakeExecutor()
    with pytest.raises(TransportError):
        await daemon_module._handle_channel(
            LostReplyClient(),
            _aiter([_call("lost")]),
            cfg=_cfg(),
            executor=executor,
            auditor=MemoryAuditor(),
            dedupe=dedupe,
        )
    reconnected = FakeClient()
    await daemon_module._handle_channel(
        reconnected,
        _aiter([_call("lost")]),
        cfg=_cfg(),
        executor=executor,
        auditor=MemoryAuditor(),
        dedupe=dedupe,
    )
    assert len(executor.calls) == 1
    assert reconnected.posted == [("lost", {"stage": "ack"})]


async def test_lost_ack_reply_does_not_mark_a_call_terminal(tmp_path):
    (tmp_path / "s1").mkdir()
    (tmp_path / "s1" / "f.txt").write_text("original")

    class LostAckClient(FakeClient):
        async def post_result(self, call_id, body):
            if body.get("stage") == "ack":
                raise TransportError("unconfirmed ack reply")
            await super().post_result(call_id, body)

    dedupe = daemon_module._CallDedupe()
    call = _fs_call("lost-ack")
    with pytest.raises(TransportError):
        await daemon_module._handle_channel(
            LostAckClient(),
            _aiter([call]),
            cfg=_cfg(data_root=tmp_path),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
            dedupe=dedupe,
        )
    reconnected = FakeClient()
    await daemon_module._handle_channel(
        reconnected,
        _aiter([call, call]),
        cfg=_cfg(data_root=tmp_path),
        executor=FakeExecutor(),
        auditor=MemoryAuditor(),
        dedupe=dedupe,
    )
    assert reconnected.posted == [("lost-ack", {"stage": "ack"}), ("lost-ack", {"stage": "ack"})]


async def test_authoritatively_rejected_call_does_not_reack_every_late_duplicate(tmp_path):
    (tmp_path / "s1").mkdir()
    (tmp_path / "s1" / "f.txt").write_text("original")

    class RejectedClient(FakeClient):
        attempts = 0

        async def post_result(self, call_id, body):
            if call_id == "expired":
                self.attempts += 1
                raise ResultRejectedError("post_result: HTTP 409")
            await super().post_result(call_id, body)

    client = RejectedClient()
    await daemon_module._handle_channel(
        client,
        _aiter([_fs_call("expired"), _fs_call("expired"), _fs_call("read")]),
        cfg=_cfg(data_root=tmp_path),
        executor=FakeExecutor(),
        auditor=MemoryAuditor(),
        dedupe=daemon_module._CallDedupe(),
    )
    assert client.attempts == 1
    assert any(
        cid == "read" and body.get("result", {}).get("content") == "original"
        for cid, body in client.posted
    )


async def test_terminal_dedupe_entries_follow_existing_fifo_eviction():
    client, executor = FakeClient(), FakeExecutor()

    async def calls():
        for index, cid in enumerate(["first", "second", "first"]):
            yield _call(cid)
            while len([body for _, body in client.posted if body.get("stage") == "done"]) <= index:
                await asyncio.sleep(0)

    await daemon_module._handle_channel(
        client,
        calls(),
        cfg=_cfg(),
        executor=executor,
        auditor=MemoryAuditor(),
        dedupe=daemon_module._CallDedupe(capacity=1),
    )
    assert len(executor.calls) == 3
    assert [cid for cid, body in client.posted if body.get("stage") == "done"] == [
        "first",
        "second",
        "first",
    ]


async def test_accepted_stream_result_is_terminal_for_duplicate_http_acks(tmp_path):
    (tmp_path / "s1").mkdir()
    (tmp_path / "s1" / "f.txt").write_text("original")
    stream = _fs_call("stream", op="fs_download_stream")
    client = FakeClient()
    await daemon_module._handle_channel(
        client,
        _aiter([stream, stream, _fs_call("read")]),
        cfg=_cfg(data_root=tmp_path),
        executor=FakeExecutor(),
        auditor=MemoryAuditor(),
        dedupe=daemon_module._CallDedupe(),
    )
    assert len(client.streamed) == 1
    assert [cid for cid, body in client.posted if body.get("stage") == "ack"] == ["stream", "read"]


async def test_unconfirmed_stream_result_remains_unresolved_for_duplicate_reack(tmp_path):
    (tmp_path / "s1").mkdir()
    (tmp_path / "s1" / "f.txt").write_text("original")

    class LostStreamReply(FakeClient):
        async def post_stream_result(self, call_id, lines, *, deadline_s):
            raise TransportError("unconfirmed stream reply")

    dedupe = daemon_module._CallDedupe()
    stream = _fs_call("stream", op="fs_download_stream")
    with pytest.raises(TransportError):
        await daemon_module._handle_channel(
            LostStreamReply(),
            _aiter([stream]),
            cfg=_cfg(data_root=tmp_path),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
            dedupe=dedupe,
        )
    reconnected = FakeClient()
    await daemon_module._handle_channel(
        reconnected,
        _aiter([stream]),
        cfg=_cfg(data_root=tmp_path),
        executor=FakeExecutor(),
        auditor=MemoryAuditor(),
        dedupe=dedupe,
    )
    assert reconnected.posted == [("stream", {"stage": "ack"})]
    assert reconnected.streamed == []


@pytest.mark.parametrize(
    "failure", [TransportError("post_stream_result: HTTP 502"), httpx.ReadError("reset")]
)
async def test_download_stream_failure_reports_done_before_reconnect(tmp_path, failure):
    (tmp_path / "s1").mkdir()
    (tmp_path / "s1" / "f.txt").write_text("original")

    class FailedStreamClient(FakeClient):
        async def post_stream_result(self, call_id, lines, *, deadline_s):
            raise failure

    client = FailedStreamClient()
    with pytest.raises(type(failure)) as caught:
        await daemon_module._process_call(
            client,
            _fs_call("stream", op="fs_download_stream"),
            cfg=_cfg(data_root=tmp_path),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
        )
    assert caught.value is failure
    assert client.posted == [
        ("stream", {"stage": "ack"}),
        ("stream", {"stage": "done", "status": "error", "error": "stream_transport_failed"}),
    ]


@pytest.mark.parametrize(
    "op", ["fs_download_stream", "fs_upload_stream", "fs_download", "fs_upload", "exec"]
)
async def test_channel_overlaps_independent_transfers_with_bounded_inflight(
    monkeypatch, tmp_path, op
):
    active = peak = 0
    first_batch = asyncio.Event()
    release = asyncio.Event()
    seen = []

    async def process(client, call, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        seen.append(call.call_id)
        if active == 8:
            first_batch.set()
        try:
            await release.wait()
        finally:
            active -= 1
        return True

    monkeypatch.setattr(daemon_module, "_process_call", process)
    calls = [
        _call(str(i), op=op, payload={"cwd": "/workspace/s1", "path": f"{i}.bin"})
        for i in range(20)
    ]
    task = asyncio.create_task(
        daemon_module._handle_channel(
            FakeClient(),
            _aiter(calls),
            cfg=_cfg(data_root=tmp_path),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
        )
    )
    try:
        await asyncio.wait_for(first_batch.wait(), 1)
        assert len(seen) == 8
        release.set()
        await asyncio.wait_for(task, 1)
        assert peak == 8
        assert len(seen) == 20
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("middle", ["fs_delete", "fs_read", "fs_edit"])
async def test_channel_keeps_nontransfer_operations_as_ordering_barriers(
    monkeypatch, tmp_path, middle
):
    events = []

    async def process(client, call, **kwargs):
        events.append(f"start:{call.call_id}")
        await asyncio.sleep(0)
        events.append(f"end:{call.call_id}")
        return True

    monkeypatch.setattr(daemon_module, "_process_call", process)
    calls = [
        _call("first", op="fs_upload_stream", payload={"cwd": "/workspace/s1", "path": "a"}),
        _call("barrier", op=middle),
        _call("last", op="fs_download_stream", payload={"cwd": "/workspace/s1", "path": "b"}),
    ]
    await daemon_module._handle_channel(
        FakeClient(),
        _aiter(calls),
        cfg=_cfg(data_root=tmp_path),
        executor=FakeExecutor(),
        auditor=MemoryAuditor(),
    )
    assert events == [
        "start:first",
        "end:first",
        "start:barrier",
        "end:barrier",
        "start:last",
        "end:last",
    ]


async def test_channel_serializes_same_resolved_file_and_duplicate_calls(monkeypatch, tmp_path):
    (tmp_path / "s1").mkdir()
    (tmp_path / "s1" / "alias").symlink_to(tmp_path / "s1" / "target")
    events = []

    async def process(client, call, **kwargs):
        events.append(f"start:{call.call_id}")
        await asyncio.sleep(0)
        events.append(f"end:{call.call_id}")
        return True

    monkeypatch.setattr(daemon_module, "_process_call", process)
    calls = [
        _call(str(i), op=op, payload={"cwd": "/workspace/s1", "path": path})
        for i, (op, path) in enumerate(
            [
                ("fs_upload_stream", "target"),
                ("fs_download_stream", "alias"),
                ("fs_upload", "./target"),
            ]
        )
    ]
    await daemon_module._handle_channel(
        FakeClient(),
        _aiter(calls),
        cfg=_cfg(data_root=tmp_path),
        executor=FakeExecutor(),
        auditor=MemoryAuditor(),
    )
    assert events == ["start:0", "end:0", "start:1", "end:1", "start:2", "end:2"]


@pytest.mark.parametrize("error", [TransportError("lost reply"), TransportAuthError("expired PAT")])
async def test_channel_transfer_failure_interrupts_idle_reader_and_cancels_peers(
    monkeypatch, tmp_path, error
):
    cancelled = asyncio.Event()
    peer_started = asyncio.Event()

    async def process(client, call, **kwargs):
        if call.call_id == "fail":
            await peer_started.wait()
            raise error
        peer_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def calls():
        for cid in ["fail", "peer"]:
            yield _call(cid, op="fs_download_stream", payload={"cwd": "/workspace/s1", "path": cid})
        await asyncio.Event().wait()

    monkeypatch.setattr(daemon_module, "_process_call", process)
    with pytest.raises(type(error), match=str(error)):
        await asyncio.wait_for(
            daemon_module._handle_channel(
                FakeClient(),
                calls(),
                cfg=_cfg(data_root=tmp_path),
                executor=FakeExecutor(),
                auditor=MemoryAuditor(),
            ),
            1,
        )
    assert cancelled.is_set()


def test_dedupe_retains_active_transfer_during_fast_file_churn():
    dedupe = daemon_module._CallDedupe(capacity=2)
    dedupe._active.add("slow")
    assert dedupe.remember("slow")
    for i in range(30):
        assert dedupe.remember(str(i))
        dedupe.mark_terminal(str(i))
    assert not dedupe.remember("slow")
    assert len(dedupe._seen) == 2
    dedupe._active.discard("slow")
    for i in range(30, 34):
        dedupe.remember(str(i))
    assert "slow" not in dedupe._seen


async def test_channel_cancellation_drains_transfers_and_releases_dedupe_pins(
    monkeypatch, tmp_path
):
    started = asyncio.Event()
    stopped = asyncio.Event()
    dedupe = daemon_module._CallDedupe()

    async def process(client, call, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(daemon_module, "_process_call", process)
    call = _call("cancel", op="fs_upload_stream", payload={"cwd": "/workspace/s1", "path": "a"})
    task = asyncio.create_task(
        daemon_module._handle_channel(
            FakeClient(),
            _aiter([call]),
            cfg=_cfg(data_root=tmp_path),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
            dedupe=dedupe,
        )
    )
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()
    assert not dedupe._active


def test_hard_link_transfer_uses_ordering_barrier(tmp_path):
    workspace = tmp_path / "s1"
    workspace.mkdir()
    (workspace / "original").write_bytes(b"shared")
    os.link(workspace / "original", workspace / "alias")
    call = _call(op="fs_upload", payload={"cwd": "/workspace/s1", "path": "alias"})
    assert daemon_module._transfer_path(call, _cfg(data_root=tmp_path)) is None


@pytest.mark.parametrize("following", ["exec", "fs_read", "fs_upload_stream", "cua_click"])
async def test_long_command_does_not_block_independent_calls(monkeypatch, tmp_path, following):
    started = asyncio.Event()
    received = asyncio.Event()
    release = asyncio.Event()

    async def process(client, call, **kwargs):
        if call.call_id == "slow":
            started.set()
            await release.wait()
        else:
            await started.wait()
            received.set()
        return True

    monkeypatch.setattr(daemon_module, "_process_call", process)
    task = asyncio.create_task(
        daemon_module._handle_channel(
            FakeClient(),
            _aiter([_call("slow"), _fs_call("next", op=following)]),
            cfg=_cfg(data_root=tmp_path),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
        )
    )
    try:
        await asyncio.wait_for(received.wait(), 0.2)
    finally:
        release.set()
        await task


async def test_queued_file_operation_expires_without_running_or_blocking_exec(
    monkeypatch, tmp_path
):
    running = []
    release = asyncio.Event()
    independent = asyncio.Event()
    client = FakeClient()

    async def process(client, call, **kwargs):
        running.append(call.call_id)
        if call.call_id == "write":
            await release.wait()
        elif call.call_id == "command":
            independent.set()
        return True

    monkeypatch.setattr(daemon_module, "_process_call", process)
    task = asyncio.create_task(
        daemon_module._handle_channel(
            client,
            _aiter(
                [
                    _fs_call("write", op="fs_upload_stream"),
                    _fs_call("queued", op="fs_read", timeout=0.01),
                    _call("command"),
                ]
            ),
            cfg=_cfg(data_root=tmp_path),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
        )
    )
    try:
        await asyncio.wait_for(independent.wait(), 0.2)
        async with asyncio.timeout(0.2):
            while not any(
                cid == "queued" and body.get("error") == "expired" for cid, body in client.posted
            ):
                await asyncio.sleep(0.001)
        assert "queued" not in running
        assert ("queued", {"stage": "ack"}) in client.posted
    finally:
        release.set()
        await task


async def test_channel_serializes_desktop_operations_without_blocking_commands(
    monkeypatch, tmp_path
):
    events = []
    release = asyncio.Event()

    async def process(client, call, **kwargs):
        events.append("start:" + call.call_id)
        if call.call_id == "click":
            await release.wait()
        elif call.call_id == "command":
            release.set()
        events.append("end:" + call.call_id)
        return True

    monkeypatch.setattr(daemon_module, "_process_call", process)
    async with asyncio.timeout(0.5):
        await daemon_module._handle_channel(
            FakeClient(),
            _aiter(
                [
                    _call("click", op="cua_click"),
                    _call("observe", op="cua_state"),
                    _call("command"),
                ]
            ),
            cfg=_cfg(data_root=tmp_path),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
        )
    assert events.index("end:click") < events.index("start:observe")


async def test_channel_rejects_overload_without_executing_rejected_call(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon_module, "_MAX_PENDING_CALLS", 2)
    release = asyncio.Event()
    seen = []

    class Client(FakeClient):
        async def post_result(self, call_id, body):
            await super().post_result(call_id, body)
            if body.get("error") == "sandbox_busy":
                release.set()

    async def process(client, call, **kwargs):
        seen.append(call.call_id)
        await release.wait()
        return True

    monkeypatch.setattr(daemon_module, "_process_call", process)
    client = Client()
    async with asyncio.timeout(0.5):
        await daemon_module._handle_channel(
            client,
            _aiter([_call("one"), _call("two"), _call("busy"), _call("busy")]),
            cfg=_cfg(data_root=tmp_path),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
            dedupe=daemon_module._CallDedupe(),
        )
    assert seen == ["one", "two"]
    assert client.posted == [
        ("busy", {"stage": "done", "status": "error", "error": "sandbox_busy"})
    ]


async def test_rejected_duplicate_ack_does_not_cancel_other_active_calls(monkeypatch, tmp_path):
    release = asyncio.Event()
    completed = []

    class Client(FakeClient):
        async def post_result(self, call_id, body):
            if call_id == "slow" and body.get("stage") == "ack":
                raise ResultRejectedError("assignment expired")
            await super().post_result(call_id, body)

    async def process(client, call, **kwargs):
        if call.call_id == "slow":
            await release.wait()
        else:
            release.set()
        completed.append(call.call_id)
        return True

    monkeypatch.setattr(daemon_module, "_process_call", process)
    async with asyncio.timeout(0.5):
        await daemon_module._handle_channel(
            Client(),
            _aiter([_call("slow"), _call("slow"), _call("next")]),
            cfg=_cfg(data_root=tmp_path),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
            dedupe=daemon_module._CallDedupe(),
        )
    assert set(completed) == {"slow", "next"}


@pytest.mark.parametrize(
    "invalid",
    ["missing_eof", "missing_meta", "wrong_size", "trailing_data", "invalid_meta", "unknown_frame"],
)
async def test_incomplete_upload_never_replaces_existing_file(tmp_path, invalid):
    from lambchat_sandbox.frames import FRAME_DATA, FRAME_EOF, FRAME_META, encode_frame

    target = tmp_path / "s1" / "report.txt"
    target.parent.mkdir()
    target.write_bytes(b"original report")
    meta = encode_frame(FRAME_META, b'{"size": 3}')
    data = encode_frame(FRAME_DATA, b"new")
    eof = encode_frame(FRAME_EOF)
    streams = {
        "missing_eof": meta + data,
        "missing_meta": data + eof,
        "wrong_size": encode_frame(FRAME_META, b'{"size": 9}') + data + eof,
        "trailing_data": meta + data + eof + data,
        "invalid_meta": encode_frame(FRAME_META, b"[]") + data + eof,
        "unknown_frame": meta + encode_frame(99) + data + eof,
    }
    client = _UploadStreamClient([streams[invalid]])
    await daemon_module._process_upload_stream_call(
        client,
        _fs_call(op="fs_upload_stream", payload={"path": "report.txt", "cwd": "/workspace/s1"}),
        session_id="s1",
        path="report.txt",
        started=time.monotonic(),
        cfg=_cfg("none", data_root=tmp_path),
        auditor=MemoryAuditor(),
    )
    assert client.posted[-1][1]["status"] == "error"
    assert target.read_bytes() == b"original report"
    assert list(target.parent.iterdir()) == [target]


async def test_real_http_lost_receipts_keep_channel_processing_without_reexecution(monkeypatch):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx

    from lambchat_sandbox.transport import ChannelClient

    receipts = []
    dropped = set()

    async def serve(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            body = json.loads(await reader.readexactly(length))
            path = head.split(b" ")[1].decode()
            receipts.append((path, body))
            stage = body["stage"]
            if path.endswith("/first") and stage not in dropped:
                dropped.add(stage)
                return
            payload = b'{"status":"ok"}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                + str(len(payload)).encode()
                + b"\r\n\r\n"
                + payload
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = ChannelClient(
        f"http://127.0.0.1:{port}", PAT, client=httpx.AsyncClient(trust_env=False)
    )
    worker = SimpleNamespace(call=AsyncMock(return_value={"ok": True}), close=AsyncMock())
    monkeypatch.setattr(daemon_module, "_CUA_WORKER", worker)
    try:
        await asyncio.wait_for(
            daemon_module._handle_channel(
                client,
                _aiter(
                    [
                        _fs_call("first", op="cua_click", payload={}),
                        _fs_call("next", op="cua_click", payload={}),
                    ]
                ),
                cfg=_cfg(),
                executor=FakeExecutor(),
                auditor=MemoryAuditor(),
            ),
            5,
        )
    finally:
        await client.close()
        server.close()
        await server.wait_closed()
    assert worker.call.await_count == 2
    assert dropped == {"ack", "done"}
    first = [body for path, body in receipts if path.endswith("/first")]
    assert [body["stage"] for body in first] == ["ack", "ack", "done", "done"]
    assert first[0] == first[1] and first[2] == first[3]
    assert any(path.endswith("/next") and body["stage"] == "done" for path, body in receipts)


async def test_live_channel_clean_eof_cancels_in_flight_calls_instead_of_blocking_reconnect(
    monkeypatch, tmp_path
):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked(client, call, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    class LiveCalls:
        cancel_on_eof = True

        def __init__(self) -> None:
            self._yielded = False

        def __aiter__(self):
            return self

        async def __anext__(self) -> ToolCall:
            if not self._yielded:
                self._yielded = True
                return _call("long-running")
            await started.wait()
            raise StopAsyncIteration

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(daemon_module, "_process_call", blocked)
    with pytest.raises(TransportError):
        await asyncio.wait_for(
            daemon_module._handle_channel(
                FakeClient(),
                LiveCalls(),
                cfg=_cfg(data_root=tmp_path),
                executor=FakeExecutor(),
                auditor=MemoryAuditor(),
            ),
            timeout=1.0,
        )
    assert cancelled.is_set()


async def test_run_daemon_closes_call_stream_when_report_interrupted_fails():
    closed = []

    class TrackedCalls:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            closed.append(True)

    class FailReportClient(FakeClient):
        async def connect(self):
            return {"sandbox_id": "sbx-1"}, TrackedCalls()

        async def post_result(self, call_id, body):
            raise TransportError("post failed during report_interrupted")

    class SeededClient(FakeClient):
        async def post_result(self, call_id, body):
            if body.get("stage") == "done":
                raise TransportError("lost done")
            await super().post_result(call_id, body)

    sleep = SleepRecorder()
    await _run(
        _cfg(),
        FakeFactory([SeededClient(calls=[_call("c1")]), FailReportClient(), _terminator()]),
        executor=FakeExecutor(),
        auditor=MemoryAuditor(),
        sleep=sleep,
    )
    assert closed == [True]
    # First disconnect -> attempt=1 (~1s); report_interrupted failure must not reset attempt -> attempt=2 (~2s)
    assert len(sleep.delays) == 2
    assert sleep.delays[1] >= 1.5


async def test_exec_cancellation_signals_executor_cancel_event(tmp_path):
    import threading

    started = threading.Event()
    observed_cancel = threading.Event()

    class CancellableExecutor(FakeExecutor):
        def execute(
            self,
            command: str,
            virtual_cwd: str,
            timeout: float,
            env_extra=None,
            *,
            detach: bool = False,
            cancel_event: threading.Event | None = None,
        ) -> dict:
            started.set()
            assert cancel_event is not None
            if cancel_event.wait(timeout=2.0):
                observed_cancel.set()
            return {
                "status": "error",
                "stdout": "",
                "stderr": "",
                "exit_code": None,
                "error": "cancelled",
            }

    task = asyncio.create_task(
        daemon_module._process_exec_call(
            FakeClient(),
            _call("slow-exec", timeout=30.0),
            session_id="s1",
            command="sleep 30",
            virtual_cwd="/workspace/s1",
            started=time.monotonic(),
            cfg=_cfg(data_root=tmp_path),
            executor=CancellableExecutor(),
            auditor=MemoryAuditor(),
        )
    )
    await asyncio.to_thread(started.wait, 2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(observed_cancel.wait, 1.0)


async def test_run_daemon_bounds_hung_stream_and_client_close_during_reconnect(monkeypatch):
    monkeypatch.setattr(daemon_module, "_CLOSE_TIMEOUT_S", 0.05)

    class HungCalls:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            await asyncio.Event().wait()

    class HungCloseClient(FakeClient):
        async def connect(self):
            return {"sandbox_id": "sbx-hung"}, HungCalls()

        async def close(self):
            await asyncio.Event().wait()

    second_connected = asyncio.Event()

    class RecoveringClient(FakeClient):
        async def connect(self):
            second_connected.set()
            raise TransportAuthError("stop-loop")

    sleep = SleepRecorder()
    await asyncio.wait_for(
        _run(
            _cfg(),
            FakeFactory([HungCloseClient(), RecoveringClient()]),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
            sleep=sleep,
        ),
        timeout=1.0,
    )
    assert second_connected.is_set()


async def test_handle_channel_bounds_hung_desktop_control_finish(monkeypatch):
    from lambchat_sandbox import desktop_control

    monkeypatch.setattr(daemon_module, "_CLEANUP_TIMEOUT_S", 0.05)

    class HungControl:
        owner = ("session", "run")
        paused = False

        async def finish(self, reason: str) -> None:
            await asyncio.Event().wait()

    monkeypatch.setattr(desktop_control, "local_control", lambda **kwargs: HungControl())
    await asyncio.wait_for(
        daemon_module._handle_channel(
            FakeClient(),
            _aiter([]),
            cfg=_cfg(),
            executor=FakeExecutor(),
            auditor=MemoryAuditor(),
        ),
        timeout=0.5,
    )


async def test_wake_aware_backoff_sleep_returns_early_after_wall_clock_jump(monkeypatch):
    monkeypatch.setattr(daemon_module, "_WAKE_POLL_S", 0.02)
    monkeypatch.setattr(daemon_module, "_SLEEP_JUMP_THRESHOLD_S", 15.0)

    real_time = time.time
    ticks = {"n": 0}

    def fake_wall_time() -> float:
        ticks["n"] += 1
        return real_time() + (60.0 if ticks["n"] >= 2 else 0.0)

    monkeypatch.setattr(daemon_module, "_wall_time", fake_wall_time)
    await asyncio.wait_for(daemon_module._sleep_with_wake_detection(60.0), timeout=0.5)
