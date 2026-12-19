"""SSE 通道客户端：连接解析 / 结果回传 / offline / 退避序列。

服务端契约（M1 真机实测）：GET /api/sandbox/channel 返回 SSE，帧形如
``event: hello\\ndata: {...}\\n\\n`` / ``event: tool_call\\ndata: {...}\\n\\n``，
注释行 ``: heartbeat`` 作心跳；结果 POST /api/sandbox/results/{call_id}；
退出 POST /api/sandbox/offline。
"""

import asyncio
import json
import random

import httpx
import pytest

from lambchat_sandbox.transport import (
    ChannelClient,
    ResultRejectedError,
    ToolCall,
    TransportAuthError,
    TransportError,
    UpdateRequiredError,
    _FrameParser,
    backoff_delay,
)

SERVER = "https://lc.example"
PAT = "pat-secret-1"


@pytest.mark.parametrize("status", [401, 429, 503])
async def test_control_status_logs_rejection_code_without_credentials(status, caplog):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, text=PAT))
    ) as http:
        client = ChannelClient(SERVER, PAT, client=http)
        with pytest.raises(TransportError):
            await client.control_active("session", "run")
    assert f"Desktop control authority HTTP {status}" in caplog.text
    assert PAT not in caplog.text


HEARTBEAT = ": heartbeat\n\n"


@pytest.mark.parametrize(
    "active,expected", [(True, True), (False, False), (1, False), ("true", False)]
)
async def test_control_lifecycle_uses_authenticated_bounded_request(active, expected):
    def handler(request):
        assert request.url.path == "/api/sandbox/control/status"
        assert request.url.params["session_id"] == "session"
        assert request.url.params["run_id"] == "run"
        assert request.headers["authorization"] == "Bearer " + PAT
        assert request.extensions["timeout"]["read"] == 3.0
        return httpx.Response(200, json={"active": active})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ChannelClient(SERVER, PAT, client=http)
        assert await client.control_active("session", "run") is expected


def _frame(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"


GOOD_STREAM = (
    HEARTBEAT
    + _frame("hello", '{"sandbox_id": "sbx-1", "heartbeat_s": 15}')
    + HEARTBEAT
    + _frame(
        "tool_call",
        '{"call_id": "c1", "user_id": "u1", "op": "exec",'
        ' "payload": {"command": "echo hi"}, "timeout": 5.0, "ts": 1}',
    )
    + _frame(
        "tool_call",
        '{"call_id": "c2", "user_id": "u1", "op": "download",'
        ' "payload": {"path": "a.txt"}, "timeout": 10.0, "ts": 2}',
    )
)


def _sse_transport(
    log: list[httpx.Request], content: bytes, *, status: int = 200
) -> httpx.MockTransport:
    """假造 SSE 服务端；记录收到的请求供断言。"""

    def handler(request: httpx.Request) -> httpx.Response:
        log.append(request)
        return httpx.Response(
            status,
            content=content,
            headers={"content-type": "text/event-stream"},
        )

    return httpx.MockTransport(handler)


def _api_transport(log: list[httpx.Request], *, status: int = 200) -> httpx.MockTransport:
    """假造结果回传服务端（任意路径返回同一 JSON）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        log.append(request)
        return httpx.Response(status, json={"ok": True})

    return httpx.MockTransport(handler)


def _client(transport: httpx.AsyncBaseTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=transport, timeout=None)


def _channel_client(transport: httpx.AsyncBaseTransport) -> ChannelClient:
    return ChannelClient(SERVER, PAT, client=_client(transport))


class _OneShotStream(httpx.AsyncByteStream):
    """一次性异步字节流：模拟真实网络响应——消费即尽，绝不可重放。"""

    def __init__(self, payload: bytes, chunk_size: int = 8) -> None:
        self._chunks = [payload[i : i + chunk_size] for i in range(0, len(payload), chunk_size)]
        self._iterated = False

    async def __aiter__(self):
        if self._iterated:
            raise RuntimeError("one-shot stream iterated twice")
        self._iterated = True
        for chunk in self._chunks:  # 8 字节分块：顺带压测跨块行重组
            yield chunk


class _RealStreamTransport(httpx.AsyncBaseTransport):
    """真实流服务端：``Response(200, stream=...)``，无 ``_content`` 缓存、不可重放。

    ``httpx.Response(status, content=...)`` 会预读出可重放的 ``_content``，
    二次 ``aiter_lines()`` 从字节 0 整体重放——这正是掩盖 ``StreamConsumed``
    假绿的根源；本 transport 堵死该路径。
    """

    def __init__(self, log: list[httpx.Request], payload: bytes) -> None:
        self._log = log
        self._payload = payload

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._log.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            stream=_OneShotStream(self._payload),
        )


# ---------- connect：hello + tool_call 迭代 ----------


async def test_connect_returns_hello_and_iterates_tool_calls():
    log: list[httpx.Request] = []
    client = _channel_client(_sse_transport(log, GOOD_STREAM.encode("utf-8")))
    hello, calls = await client.connect()

    assert hello == {"sandbox_id": "sbx-1", "heartbeat_s": 15}
    assert [c async for c in calls] == [
        ToolCall(call_id="c1", op="exec", payload={"command": "echo hi"}, timeout=5.0),
        ToolCall(call_id="c2", op="download", payload={"path": "a.txt"}, timeout=10.0),
    ]

    assert len(log) == 1  # 单连接语义：一次 connect 只发一个 GET
    req = log[0]
    assert req.method == "GET"
    assert req.url.path == "/api/sandbox/channel"
    assert req.headers["Authorization"] == f"Bearer {PAT}"
    assert req.headers["Accept"] == "text/event-stream"
    await client.close()


async def test_real_one_shot_stream_yields_hello_and_all_tool_calls():
    """真实流（不可重放）上 hello + 多条 tool_call 全部正常收到。

    修复前的假绿：``Response(content=...)`` 带 ``_content`` 缓存，connect() 与
    迭代器各自 ``aiter_lines()`` 时第二个从字节 0 重放；真实流上第二次调用必抛
    ``StreamConsumed``——本测试即为其回归防线。
    """
    log: list[httpx.Request] = []
    client = _channel_client(_RealStreamTransport(log, GOOD_STREAM.encode("utf-8")))
    hello, calls = await client.connect()

    assert hello == {"sandbox_id": "sbx-1", "heartbeat_s": 15}
    assert [c async for c in calls] == [
        ToolCall(call_id="c1", op="exec", payload={"command": "echo hi"}, timeout=5.0),
        ToolCall(call_id="c2", op="download", payload={"path": "a.txt"}, timeout=10.0),
    ]
    await client.close()


async def test_connect_drops_tool_call_arriving_before_hello():
    stream = (
        HEARTBEAT
        + _frame("tool_call", '{"call_id": "early", "op": "exec", "payload": {}, "timeout": 1.0}')
        + _frame("hello", '{"sandbox_id": "sbx-3"}')
        + _frame("tool_call", '{"call_id": "late", "op": "exec", "payload": {}, "timeout": 2.0}')
    )
    log: list[httpx.Request] = []
    client = _channel_client(_sse_transport(log, stream.encode("utf-8")))
    hello, calls = await client.connect()

    assert hello == {"sandbox_id": "sbx-3"}
    # 计划既定简化：hello 前的 tool_call 不缓存不回放，hello 后的正常收到
    assert [c async for c in calls] == [
        ToolCall(call_id="late", op="exec", payload={}, timeout=2.0)
    ]
    await client.close()


async def test_connect_skips_bad_json_missing_fields_and_unknown_events():
    stream = (
        HEARTBEAT
        + _frame("hello", '{"sandbox_id": "sbx-2"}')
        + _frame("tool_call", "{not valid json")
        + _frame("tool_call", '{"op": "exec", "payload": {}}')  # 缺 call_id
        + _frame("ping", '{"call_id": "cx", "op": "x", "payload": {}, "timeout": 1}')  # 未知事件
        + _frame("tool_call", '{"call_id": "c3", "op": "exec", "payload": {}, "timeout": 1.5}')
    )
    log: list[httpx.Request] = []
    client = _channel_client(_sse_transport(log, stream.encode("utf-8")))
    hello, calls = await client.connect()

    assert hello == {"sandbox_id": "sbx-2"}
    assert [c async for c in calls] == [ToolCall(call_id="c3", op="exec", payload={}, timeout=1.5)]
    await client.close()


async def test_connect_stream_closed_before_hello_raises_transport_error():
    log: list[httpx.Request] = []
    client = _channel_client(_sse_transport(log, (HEARTBEAT * 3).encode("utf-8")))
    with pytest.raises(TransportError) as excinfo:
        await client.connect()
    assert not isinstance(excinfo.value, TransportAuthError)
    await client.close()


@pytest.mark.parametrize("status", [401, 403])
async def test_connect_auth_failure_raises_transport_auth_error(status):
    log: list[httpx.Request] = []
    client = _channel_client(_sse_transport(log, b"", status=status))
    with pytest.raises(TransportAuthError):
        await client.connect()
    assert len(log) == 1  # 不重连：只发一次请求
    await client.close()


async def test_connect_non_2xx_raises_transport_error():
    log: list[httpx.Request] = []
    client = _channel_client(_sse_transport(log, b"oops", status=500))
    with pytest.raises(TransportError) as excinfo:
        await client.connect()
    assert not isinstance(excinfo.value, TransportAuthError)
    assert "500" in str(excinfo.value)
    await client.close()


# ---------- 426 版本门（服务端最低版本拒连，M4 T8 客户端消费） ----------


def _version_gate_body(message: str = "daemon version 0.0.1 is below minimum 0.1.0") -> bytes:
    return json.dumps(
        {
            "detail": {
                "code": "daemon_version_unsupported",
                "message": message,
                "args": {"version": "0.0.1", "min": "0.1.0"},
            }
        }
    ).encode("utf-8")


async def test_connect_426_version_gate_raises_update_required():
    """426 + body 错误码 daemon_version_unsupported → UpdateRequiredError，
    异常串携带服务端 message（daemon 据此提示升级并停机，不退避重连）。"""
    log: list[httpx.Request] = []
    client = _channel_client(_sse_transport(log, _version_gate_body(), status=426))
    with pytest.raises(UpdateRequiredError) as excinfo:
        await client.connect()
    assert "0.0.1" in str(excinfo.value)  # 服务端 message 透传
    assert isinstance(excinfo.value, TransportError)  # 仍是 TransportError 子类
    assert len(log) == 1
    await client.close()


@pytest.mark.parametrize(
    "body",
    [
        b"Upgrade Required",  # 纯文本（非 JSON）
        b'{"detail": {"code": "other_code", "message": "x"}}',  # 非版本门错误码
        b'{"detail": "flat string"}',  # detail 非对象
        b"not json at all",
    ],
)
async def test_connect_426_without_version_gate_code_stays_transport_error(body):
    """426 但 body 不是 daemon_version_unsupported（或不可解析）：普通
    TransportError——升级判定宁缺毋滥，交给调用方按普通断连处理。"""
    log: list[httpx.Request] = []
    client = _channel_client(_sse_transport(log, body, status=426))
    with pytest.raises(TransportError) as excinfo:
        await client.connect()
    assert not isinstance(excinfo.value, UpdateRequiredError)
    await client.close()


async def test_connect_426_without_message_falls_back_to_generic_text():
    """错误码对但 message 缺失/空白：兜底文案，仍是 UpdateRequiredError。"""
    client = _channel_client(
        _sse_transport(
            [], json.dumps({"detail": {"code": "daemon_version_unsupported"}}).encode(), status=426
        )
    )
    with pytest.raises(UpdateRequiredError):
        await client.connect()
    await client.close()


async def test_connect_network_error_propagates_unwrapped():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client = _channel_client(httpx.MockTransport(handler))
    # 网络异常原样上抛（由 daemon 外层按 backoff 重连），不包装不吞掉
    with pytest.raises(httpx.ConnectError):
        await client.connect()
    await client.close()


# ---------- post_result / post_offline ----------


async def test_post_result_sends_body_without_none_fields():
    log: list[httpx.Request] = []
    client = _channel_client(_api_transport(log))
    await client.post_result(
        "call-9",
        {
            "stage": "done",
            "status": "ok",
            "stdout": "out",
            "stderr": None,
            "exit_code": 0,
            "error": None,
        },
    )

    assert len(log) == 1
    req = log[0]
    assert req.method == "POST"
    assert req.url.path == "/api/sandbox/results/call-9"
    assert json.loads(req.content) == {
        "stage": "done",
        "status": "ok",
        "stdout": "out",
        "exit_code": 0,
    }
    assert req.headers["Authorization"] == f"Bearer {PAT}"
    await client.close()


async def test_post_result_quotes_call_id_in_path():
    log: list[httpx.Request] = []
    client = _channel_client(_api_transport(log))
    await client.post_result("call/9?x=1", {"stage": "done", "status": "ok"})

    req = log[0]
    # raw_path 才是编码后的真实路径（path 属性会解码且 ? 会被重切成 query）
    assert req.url.raw_path == b"/api/sandbox/results/call%2F9%3Fx%3D1"
    await client.close()


async def test_post_result_auth_failure_raises_transport_auth_error():
    log: list[httpx.Request] = []
    client = _channel_client(_api_transport(log, status=401))
    with pytest.raises(TransportAuthError):
        await client.post_result("call-9", {"stage": "done", "status": "ok"})
    await client.close()


async def test_post_offline_posts_to_offline_endpoint():
    log: list[httpx.Request] = []
    client = _channel_client(_api_transport(log))
    await client.post_offline()

    assert len(log) == 1
    req = log[0]
    assert req.method == "POST"
    assert req.url.path == "/api/sandbox/offline"
    assert req.headers["Authorization"] == f"Bearer {PAT}"
    await client.close()


async def test_post_offline_auth_failure_raises_transport_auth_error():
    log: list[httpx.Request] = []
    client = _channel_client(_api_transport(log, status=401))
    with pytest.raises(TransportAuthError):
        await client.post_offline()
    await client.close()


# ---------- POST per-request 超时（全局 timeout=None 是给 SSE 流的） ----------


async def test_post_result_applies_per_request_timeout():
    """F4：结果回传带 10s per-request 超时。client 全局 timeout=None 服务的是
    SSE 长连接（心跳流不能被读超时切断），POST 沿用同一默认时，服务端半死
    （accept 后不回包）会让 ack/done 永久挂起，拖垮整个 daemon 主循环。"""
    log: list[httpx.Request] = []
    client = _channel_client(_api_transport(log))
    await client.post_result("call-9", {"stage": "done", "status": "ok"})

    assert log[0].extensions["timeout"] == {
        "connect": 10.0,
        "read": 10.0,
        "write": 10.0,
        "pool": 10.0,
    }
    await client.close()


async def test_post_offline_applies_per_request_timeout():
    """offline 通知同样带 10s 超时：退出路径不能被一个挂死的 POST 无限拖延。"""
    log: list[httpx.Request] = []
    client = _channel_client(_api_transport(log))
    await client.post_offline()

    assert log[0].extensions["timeout"] == {
        "connect": 10.0,
        "read": 10.0,
        "write": 10.0,
        "pool": 10.0,
    }
    await client.close()


async def test_connect_keeps_no_timeout_for_sse_stream():
    """SSE 通道保持无超时：长连接靠心跳注释行保活，不能被 10s 读超时误杀。"""
    log: list[httpx.Request] = []
    client = _channel_client(_sse_transport(log, GOOD_STREAM.encode("utf-8")))
    hello, calls = await client.connect()
    assert hello is not None
    async for _ in calls:
        pass

    assert all(v is None for v in log[0].extensions["timeout"].values())
    await client.close()


async def test_connect_url_carries_version_query():
    """版本地基：connect 的 URL 带 ?version=——服务端访问日志可直接看到 daemon 版本。"""
    from lambchat_sandbox import __version__

    log: list[httpx.Request] = []
    client = _channel_client(_sse_transport(log, GOOD_STREAM.encode("utf-8")))
    hello, calls = await client.connect()
    assert hello is not None
    async for _ in calls:
        pass

    assert log[0].url.params["version"] == __version__
    await client.close()


async def test_connect_url_carries_platform_query(monkeypatch):
    """平台地基（M4 T3）：connect 的 URL 带 ?platform=<归一平台>——服务端随
    register/heartbeat 存入注册表第三段，文件命令生成分支据此选引用规则。"""
    from lambchat_sandbox import platform as plat

    monkeypatch.setattr(plat, "_sys_platform", "win32")
    log: list[httpx.Request] = []
    client = _channel_client(_sse_transport(log, GOOD_STREAM.encode("utf-8")))
    hello, calls = await client.connect()
    assert hello is not None
    async for _ in calls:
        pass

    assert log[0].url.params["platform"] == "win32"
    await client.close()


async def test_close_closes_underlying_client():
    raw = httpx.AsyncClient(transport=_api_transport([]), timeout=None)
    client = ChannelClient(SERVER, PAT, client=raw)
    await client.close()
    assert raw.is_closed


# ---------- _FrameParser 解析路径（直接单测） ----------


def test_frame_parser_joins_multi_line_data_with_newline():
    parser = _FrameParser()
    assert parser.feed("event: tool_call") is None
    assert parser.feed('data: {"call_id": "m1",') is None
    assert parser.feed('data: "op": "exec"}') is None
    frame = parser.feed("")  # 空行触发帧产出，多 data 行以 \n 拼接
    assert frame is not None
    assert frame.event == "tool_call"
    assert frame.data == '{"call_id": "m1",\n"op": "exec"}'


def test_frame_parser_ignores_frame_without_event_line():
    parser = _FrameParser()
    assert parser.feed('data: {"call_id": "x"}') is None
    assert parser.feed("") is None  # 只有 data、缺 event 行：整帧静默丢弃
    assert parser.feed("event: hello") is None
    assert parser.feed('data: {"a": 1}') is None
    frame = parser.feed("")  # 丢弃不影响后续正常帧
    assert frame is not None
    assert (frame.event, frame.data) == ("hello", '{"a": 1}')


# ---------- backoff_delay ----------


class _MidRand(random.Random):
    """uniform 恒返回区间中点 → 抖动乘数恰为 1.0，可精确断言基线序列。"""

    def uniform(self, a: float, b: float) -> float:
        return (a + b) / 2


def test_backoff_delay_doubles_and_caps_at_60():
    rand = _MidRand()
    assert [backoff_delay(n, rand=rand) for n in range(1, 9)] == [1, 2, 4, 8, 16, 32, 60, 60]


def test_backoff_delay_attempt_floored_at_one():
    assert backoff_delay(0, rand=_MidRand()) == 1.0
    assert backoff_delay(-3, rand=_MidRand()) == 1.0


def test_backoff_delay_jitter_stays_within_20_percent():
    rand = random.Random(1234)
    for attempt in range(1, 10):
        base = min(60.0, 2.0 ** (attempt - 1))
        delay = backoff_delay(attempt, rand=rand)
        assert 0.8 * base <= delay <= 1.2 * base, (attempt, delay, base)


def test_backoff_delay_is_deterministic_per_seed():
    first = [backoff_delay(n, rand=random.Random(7)) for n in range(1, 6)]
    second = [backoff_delay(n, rand=random.Random(7)) for n in range(1, 6)]
    assert first == second
    bases = [1, 2, 4, 8, 16]
    assert any(d != b for d, b in zip(first, bases))  # 确实带抖动，不是恒等基线


# ---------- connect URL：确认策略上报（服务端统一确认门，spec §3.5） ----------


async def test_connect_url_carries_confirm_policy():
    log: list[httpx.Request] = []
    client = ChannelClient(
        SERVER,
        PAT,
        confirm_policy="none",
        client=_client(_sse_transport(log, GOOD_STREAM.encode("utf-8"))),
    )
    _, _ = await client.connect()

    assert len(log) == 1
    url = str(log[0].url)
    assert "confirm_policy=none" in url
    assert "version=" in url and "platform=" in url


async def test_connect_url_omits_confirm_policy_when_empty():
    log: list[httpx.Request] = []
    client = _channel_client(_sse_transport(log, GOOD_STREAM.encode("utf-8")))
    _, _ = await client.connect()

    assert "confirm_policy=" not in str(log[0].url)


# ---------- 通道读超时：心跳静默挂死防护 ----------


def test_channel_client_builds_heartbeat_aware_read_timeout():
    """默认客户端不再是 timeout=None：SSE 读超时对齐心跳节奏（15s 心跳 ×3
    容错=45s）——后端重启/代理吞掉断开时，静默通道在 45s 内判定断线进入
    退避重连，而不是永远挂在 read 上。"""
    client = ChannelClient(SERVER, PAT)
    assert client._client.timeout.connect == 10.0
    assert client._client.timeout.read == 45.0


# ---------------------------------------------------------------------------
# 多机 daemon：channel URL 携带机器身份
# ---------------------------------------------------------------------------


async def test_channel_url_carries_machine_identity():
    log: list[httpx.Request] = []
    client = ChannelClient(
        SERVER,
        PAT,
        machine_id="m123abc",
        machine_name="My Linux Box",
        client=_client(_sse_transport(log, GOOD_STREAM.encode("utf-8"))),
    )
    hello, _ = await client.connect()
    assert hello["sandbox_id"]
    req = log[0]
    assert "machine_id=m123abc" in str(req.url)
    assert "machine_name=My%20Linux%20Box" in str(req.url)


async def test_channel_url_omits_machine_params_when_unset():
    log: list[httpx.Request] = []
    client = ChannelClient(
        SERVER,
        PAT,
        client=_client(_sse_transport(log, GOOD_STREAM.encode("utf-8"))),
    )
    await client.connect()
    assert "machine_id=" not in str(log[0].url)
    assert "machine_name=" not in str(log[0].url)


async def test_post_result_appends_machine_id_query_when_set():
    """机器绑定回传：有 machine_id 的 daemon 把标识带在 query 上（服务端据此
    校验回传机与下发目标机一致，防同用户多机冒答）。"""
    log: list[httpx.Request] = []
    client = ChannelClient(SERVER, PAT, machine_id="m-123", client=_client(_api_transport(log)))
    await client.post_result("call-9", {"stage": "ack"})

    req = log[0]
    assert req.url.params.get("machine_id") == "m-123"
    await client.close()


async def test_post_result_without_machine_id_omits_query():
    """legacy daemon（无 machine_id）：query 不带该参数（服务端跳过绑定校验）。"""
    log: list[httpx.Request] = []
    client = _channel_client(_api_transport(log))
    await client.post_result("call-9", {"stage": "ack"})

    assert log[0].url.params.get("machine_id") is None
    await client.close()


async def test_post_offline_appends_machine_id_when_set():
    """多机 daemon 的优雅下线必须带 machine_id（服务端定向注销本机；不带则
    服务端走 legacy 分支查不到注册表，下线退化为等 35s TTL——真机冒烟实测）。"""
    log: list[httpx.Request] = []
    client = ChannelClient(SERVER, PAT, machine_id="m-123", client=_client(_api_transport(log)))
    await client.post_offline()

    assert log[0].url.path == "/api/sandbox/offline"
    assert log[0].url.params.get("machine_id") == "m-123"
    await client.close()


async def test_post_offline_without_machine_id_omits_query():
    log: list[httpx.Request] = []
    client = _channel_client(_api_transport(log))
    await client.post_offline()

    assert log[0].url.params.get("machine_id") is None
    await client.close()


# ----------
# hello 阶段独立短超时（2026-09-09 生产断联：连接已被发布切换/代理掐死但
# 首帧永不到达，daemon 挂满 45s 读超时才进退避，掉线窗口被拉到分钟级）
# ----------


class _HangingStream(httpx.AsyncByteStream):
    """建立连接后一个字节都不发的僵死流。"""

    def __init__(self) -> None:
        self._release = asyncio.Event()

    async def __aiter__(self):
        await self._release.wait()
        yield b""  # pragma: no cover - 测试期内不抵达


class _HangingTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_HangingStream(),
        )


async def test_connect_hello_timeout_raises_transport_error(monkeypatch):
    """hello 迟迟不到（僵死连接）时按 hello 独立超时快速失败，不挂满 45s
    读超时——TransportError 进既有退避重连，掉线窗口压到秒级。"""
    import lambchat_sandbox.transport as transport_module

    monkeypatch.setattr(transport_module, "_HELLO_TIMEOUT_S", 0.1)

    client = _channel_client(_HangingTransport())
    import time as time_mod

    t0 = time_mod.monotonic()
    with pytest.raises(TransportError, match="hello"):
        await client.connect()
    dt = time_mod.monotonic() - t0
    assert dt < 2, f"hello 超时应快速失败，耗时 {dt:.1f}s"
    await client.close()


async def test_stream_transfers_include_machine_identity():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=b"synthetic")

    client = ChannelClient(
        SERVER,
        PAT,
        machine_id="mac 1",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    await client.post_stream_result("c", [], deadline_s=1)
    async with client.get_stream("c", deadline_s=1) as chunks:
        assert b"".join([chunk async for chunk in chunks]) == b"synthetic"
    assert len(requests) == 2
    assert all(request.url.params.get("machine_id") == "mac 1" for request in requests)
    await client.close()


async def test_channel_drops_call_assigned_to_another_machine():
    stream = (
        _frame("hello", "{}")
        + _frame("tool_call", json.dumps({"call_id": "wrong", "op": "exec", "machine_id": "mac2"}))
        + _frame("tool_call", json.dumps({"call_id": "right", "op": "exec", "machine_id": "mac1"}))
    )
    client = ChannelClient(
        SERVER,
        PAT,
        machine_id="mac1",
        client=httpx.AsyncClient(transport=_sse_transport([], stream.encode())),
    )
    _, calls = await client.connect()
    assert [call.call_id async for call in calls] == ["right"]
    await client.close()


@pytest.mark.parametrize("assignment", [{}, {"machine_id": None}, {"machine_id": ""}])
async def test_registered_machine_rejects_unbound_calls(assignment):
    stream = (
        _frame("hello", "{}")
        + _frame("tool_call", json.dumps({"call_id": "unbound", "op": "exec", **assignment}))
        + _frame("tool_call", json.dumps({"call_id": "bound", "op": "exec", "machine_id": "mac1"}))
    )
    client = ChannelClient(
        SERVER,
        PAT,
        machine_id="mac1",
        client=httpx.AsyncClient(transport=_sse_transport([], stream.encode())),
    )
    try:
        _, calls = await client.connect()
        assert [call.call_id async for call in calls] == ["bound"]
    finally:
        await client.close()


async def test_late_done_rejected_by_assignment_does_not_break_channel():
    stream = _frame("hello", "{}") + _frame(
        "tool_call", json.dumps({"call_id": "next", "op": "exec", "machine_id": "mac1"})
    )

    def handler(request):
        if request.url.path.endswith("/channel"):
            return httpx.Response(200, content=stream.encode())
        if request.url.path.endswith("/expired"):
            return httpx.Response(409, json={"detail": {"code": "sandbox_result_mismatch"}})
        return httpx.Response(200, json={"status": "ok"})

    client = ChannelClient(
        SERVER,
        PAT,
        machine_id="mac1",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    _, calls = await client.connect()
    await client.post_result("expired", {"stage": "done", "status": "ok"})
    assert [call.call_id async for call in calls] == ["next"]
    await client.post_result("next", {"stage": "done", "status": "ok"})
    await client.close()


@pytest.mark.parametrize(
    "stage,code", [("ack", "sandbox_result_mismatch"), ("done", "other_conflict")]
)
async def test_result_rejection_still_raises_for_ack_or_unrelated_conflict(stage, code):
    client = ChannelClient(
        SERVER,
        PAT,
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(409, json={"detail": {"code": code}})
            )
        ),
    )
    with pytest.raises(TransportError, match="HTTP 409"):
        await client.post_result("c", {"stage": stage})
    await client.close()


@pytest.mark.parametrize(
    "url",
    ["http://remote.example", "http://192.168.1.2:8000", "https://user:secret@remote.example"],
)
def test_channel_rejects_unencrypted_or_credentialed_remote_url(url):
    from lambchat_sandbox.config import ConfigError

    with pytest.raises(ConfigError):
        ChannelClient(url, PAT)


async def test_result_redirect_never_forwards_private_payload():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "https://other.example/stolen"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=True)
    channel = ChannelClient(SERVER, PAT, client=client)
    try:
        with pytest.raises(TransportError):
            await channel.post_result("call-1", {"stage": "done", "result": {"private": "capture"}})
        assert len(requests) == 1 and requests[0].url.host == "lc.example"
    finally:
        await channel.close()


@pytest.mark.parametrize("stream", [False, True])
async def test_assignment_rejection_is_scoped_to_the_call(stream):
    client = ChannelClient(
        SERVER,
        PAT,
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    409, json={"detail": {"code": "sandbox_result_mismatch"}}
                )
            )
        ),
    )
    try:
        with pytest.raises(ResultRejectedError):
            if stream:
                await client.post_stream_result("expired", [], deadline_s=30)
            else:
                await client.post_result("expired", {"stage": "ack"})
    finally:
        await client.close()


async def test_expired_stream_upload_assignment_does_not_disconnect_channel():
    client = ChannelClient(
        SERVER,
        PAT,
        machine_id="mac1",
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    409, json={"detail": {"code": "sandbox_result_mismatch"}}
                )
            )
        ),
    )
    try:
        with pytest.raises(ResultRejectedError):
            async with client.get_stream("expired", deadline_s=10):
                pytest.fail("expired upload must not start")
    finally:
        await client.close()


@pytest.mark.parametrize("stage", ["ack", "done"])
async def test_result_receipt_retries_one_lost_response_without_changing_call(stage):
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(200, json={"status": "ok"})

    client = _channel_client(httpx.MockTransport(handler))
    try:
        await client.post_result("same-call", {"stage": stage, "status": "ok"})
    finally:
        await client.close()
    assert len(requests) == 2
    assert requests[0].url == requests[1].url
    assert requests[0].content == requests[1].content


async def test_result_receipt_retry_is_bounded():
    attempts = []

    def handler(request):
        attempts.append(request)
        raise httpx.RemoteProtocolError("lost response")

    client = _channel_client(httpx.MockTransport(handler))
    try:
        with pytest.raises(httpx.RemoteProtocolError):
            await client.post_result("same-call", {"stage": "done", "status": "ok"})
    finally:
        await client.close()
    assert len(attempts) == 2


async def test_connect_times_out_when_stream_handshake_stalls(monkeypatch):
    from lambchat_sandbox import transport as transport_module

    monkeypatch.setattr(transport_module, "_CHANNEL_CONNECT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(transport_module, "_HELLO_TIMEOUT_S", 0.05)

    class StalledHandshakeTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    client = _channel_client(StalledHandshakeTransport())
    try:
        with pytest.raises(TransportError):
            await asyncio.wait_for(client.connect(), timeout=1.0)
    finally:
        await client.close()


async def test_connect_marks_live_call_stream_for_eof_cancellation():
    log: list[httpx.Request] = []
    client = _channel_client(_RealStreamTransport(log, GOOD_STREAM.encode("utf-8")))
    try:
        _hello, calls = await client.connect()
        assert getattr(calls, "cancel_on_eof", False) is True
        await calls.aclose()
    finally:
        await client.close()


class _ScriptedChunkStream(httpx.AsyncByteStream):
    """Stream yielding pre-defined (delay_s, chunk) steps, optionally hanging at the end."""

    def __init__(self, steps: list[tuple[float, bytes]], *, hang_after: bool = False) -> None:
        self._steps = steps
        self._hang_after = hang_after
        self._release = asyncio.Event()

    async def __aiter__(self):
        for delay, chunk in self._steps:
            if delay > 0:
                await asyncio.sleep(delay)
            yield chunk
        if self._hang_after:
            await self._release.wait()


class _ScriptedStreamTransport(httpx.AsyncBaseTransport):
    def __init__(self, steps: list[tuple[float, bytes]], *, hang_after: bool = False) -> None:
        self._steps = steps
        self._hang_after = hang_after

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            stream=_ScriptedChunkStream(self._steps, hang_after=self._hang_after),
        )


async def test_live_stream_times_out_when_heartbeat_stops_without_httpx_read_timeout(monkeypatch):
    import lambchat_sandbox.transport as transport_module

    monkeypatch.setattr(transport_module, "_CHANNEL_READ_TIMEOUT_S", 0.08)
    monkeypatch.setattr(transport_module, "_STREAM_WATCHDOG_POLL_S", 0.02)

    client = _channel_client(
        _ScriptedStreamTransport(
            [(0.0, _frame("hello", '{"sandbox_id": "sbx-1"}').encode("utf-8"))],
            hang_after=True,
        )
    )
    try:
        _hello, calls = await client.connect()
        with pytest.raises(TransportError) as excinfo:
            await asyncio.wait_for(anext(calls), timeout=1.0)
        assert not isinstance(excinfo.value, TransportAuthError)
    finally:
        await client.close()


async def test_live_stream_ignores_blank_lines_and_times_out_without_heartbeat(monkeypatch):
    import lambchat_sandbox.transport as transport_module

    monkeypatch.setattr(transport_module, "_CHANNEL_READ_TIMEOUT_S", 0.08)
    monkeypatch.setattr(transport_module, "_STREAM_WATCHDOG_POLL_S", 0.02)

    steps = [(0.0, _frame("hello", '{"sandbox_id": "sbx-1"}').encode("utf-8"))]
    steps.extend((0.02, b"\n") for _ in range(12))
    client = _channel_client(_ScriptedStreamTransport(steps, hang_after=True))
    try:
        _hello, calls = await client.connect()
        with pytest.raises(TransportError) as excinfo:
            await asyncio.wait_for(anext(calls), timeout=1.0)
        assert not isinstance(excinfo.value, TransportAuthError)
    finally:
        await client.close()


async def test_live_stream_heartbeat_resets_liveness_deadline(monkeypatch):
    import lambchat_sandbox.transport as transport_module

    monkeypatch.setattr(transport_module, "_CHANNEL_READ_TIMEOUT_S", 0.12)
    monkeypatch.setattr(transport_module, "_STREAM_WATCHDOG_POLL_S", 0.02)

    steps = [
        (0.0, _frame("hello", '{"sandbox_id": "sbx-1"}').encode("utf-8")),
        (0.05, HEARTBEAT.encode("utf-8")),
        (0.05, HEARTBEAT.encode("utf-8")),
        (0.05, HEARTBEAT.encode("utf-8")),
        (
            0.05,
            _frame("tool_call", '{"call_id": "c-live", "op": "exec", "payload": {}}').encode(
                "utf-8"
            ),
        ),
    ]
    client = _channel_client(_ScriptedStreamTransport(steps))
    try:
        _hello, calls = await client.connect()
        received = [call.call_id async for call in calls]
        assert received == ["c-live"]
    finally:
        await client.close()


async def test_live_stream_detects_system_sleep_wake_wall_clock_jump(monkeypatch):
    import time as time_mod

    import lambchat_sandbox.transport as transport_module

    monkeypatch.setattr(transport_module, "_CHANNEL_READ_TIMEOUT_S", 45.0)
    monkeypatch.setattr(transport_module, "_STREAM_WATCHDOG_POLL_S", 0.02)
    monkeypatch.setattr(transport_module, "_SLEEP_JUMP_THRESHOLD_S", 15.0)
    monkeypatch.setattr(transport_module, "_SLEEP_WALL_IDLE_THRESHOLD_S", 30.0)

    wall_offset = {"delta": 0.0}
    real_time = time_mod.time
    calls_seen = {"n": 0}

    def fake_wall_time() -> float:
        calls_seen["n"] += 1
        # Simulate laptop sleep after initial activity timestamp is recorded.
        if calls_seen["n"] >= 2:
            wall_offset["delta"] = 60.0
        return real_time() + wall_offset["delta"]

    monkeypatch.setattr(transport_module, "_wall_time", fake_wall_time)

    client = _channel_client(
        _ScriptedStreamTransport(
            [(0.0, _frame("hello", '{"sandbox_id": "sbx-1"}').encode("utf-8"))],
            hang_after=True,
        )
    )
    try:
        _hello, calls = await client.connect()
        with pytest.raises(TransportError) as excinfo:
            await asyncio.wait_for(anext(calls), timeout=1.0)
        assert not isinstance(excinfo.value, TransportAuthError)
    finally:
        await client.close()


async def test_live_stream_aclose_is_bounded_when_underlying_close_hangs(monkeypatch):
    import lambchat_sandbox.transport as transport_module

    monkeypatch.setattr(transport_module, "_CLOSE_TIMEOUT_S", 0.05)

    class HungCM:
        async def __aexit__(self, *exc_info):
            await asyncio.Event().wait()

    async def empty():
        if False:
            yield  # pragma: no cover

    stream = transport_module._LiveCallStream(empty(), HungCM())
    await asyncio.wait_for(stream.aclose(), timeout=0.5)


@pytest.mark.parametrize(
    "status,headers,body",
    [
        (401, {"content-type": "text/html; charset=utf-8"}, b"<html>Captive Portal</html>"),
        (403, {"content-type": "text/html; charset=utf-8"}, b"<html>403 Forbidden</html>"),
        (
            403,
            {"content-type": "application/json", "cf-mitigated": "challenge"},
            b'{"error":"challenge"}',
        ),
    ],
)
async def test_proxy_html_or_waf_401_403_raises_transient_transport_error(status, headers, body):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers, content=body)

    client = _channel_client(httpx.MockTransport(handler))
    try:
        with pytest.raises(TransportError) as excinfo:
            await client.connect()
        assert not isinstance(excinfo.value, TransportAuthError)
    finally:
        await client.close()
