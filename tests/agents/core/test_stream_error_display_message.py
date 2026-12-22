"""agent ``_stream`` 错误事件文案的插值测试。

背景（生产 2026-12-22，issue #1434）：#1406/#1407 修复了直连 stream 终态
（trace_finalizer）的 ``{{machine}}`` 泄漏，但 ``SearchAgent._stream`` 与
``TeamAgent._stream`` 的 ``except Exception`` 分支仍用 ``str(e)``——AppError
只带 args 时是未插值模板原文，错误事件落库出现字面 ``{{machine}}``。
本文件锁定：两处 agent graph 的错误事件与 trace_finalizer 同口径走
``error_display_message``（AppError → display_message，其余 → str()/类型名）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.kernel.errors import AppError, ErrorCode

SEARCH_SOURCE = Path("src/agents/search_agent/graph.py").read_text()
TEAM_SOURCE = Path("src/agents/team_agent/graph.py").read_text()


class _FakePresenter:
    def __init__(self) -> None:
        self.run_id = "run-for-test"
        self.emitted: list[dict[str, Any]] = []

    def metadata(self) -> dict[str, Any]:
        return {"event": "metadata", "data": {}}

    def error(
        self,
        message: str,
        error_type: str = "Error",
        details: dict | None = None,
        code: str | None = None,
    ) -> dict[str, Any]:
        return {
            "event": "error",
            "data": {"error": message, "type": error_type, "code": code},
        }


def _make_agent(agent_cls: Any, error: BaseException) -> Any:
    agent = agent_cls()
    agent._initialized = True
    agent._graph = MagicMock()
    agent._graph.ainvoke = AsyncMock(side_effect=error)
    return agent


async def _collect_error_event(
    agent: Any, module_prefix: str, expected_exc: type[BaseException] = AppError
) -> dict[str, Any]:
    context = MagicMock()
    context.setup = AsyncMock()
    context.close = AsyncMock()
    presenter = _FakePresenter()
    error_events: list[dict[str, Any]] = []

    with (
        patch(f"{module_prefix}.set_user_context"),
        patch(f"{module_prefix}.SearchAgentContext", return_value=context)
        if "search" in module_prefix
        else patch(f"{module_prefix}.TeamAgentContext", return_value=context),
        patch(
            f"{module_prefix}.build_presenter_langsmith_metadata", new=AsyncMock(return_value={})
        ),
    ):
        with pytest.raises(expected_exc):
            async for event in agent._stream(
                "hi", session_id="sess-1", user_id="u1", presenter=presenter
            ):
                if event.get("event") == "error":
                    error_events.append(event)
    assert len(error_events) == 1
    return error_events[0]


@pytest.mark.asyncio
async def test_search_stream_error_event_interpolates_app_error_args() -> None:
    """SearchAgent._stream 错误事件必须插值 args，不得泄漏 {{machine}} 模板。"""
    from src.agents.search_agent.graph import SearchAgent

    agent = _make_agent(
        SearchAgent,
        AppError(ErrorCode.SANDBOX_MACHINE_OFFLINE, args={"machine": "m-42"}),
    )

    event = await _collect_error_event(agent, "src.agents.search_agent.graph")

    data = event["data"]
    assert "m-42" in data["error"]
    assert "{{machine}}" not in data["error"]
    assert data["code"] == "sandbox_machine_offline"


@pytest.mark.asyncio
async def test_team_stream_error_event_interpolates_app_error_args() -> None:
    """TeamAgent._stream 错误事件必须插值 args，不得泄漏 {{machine}} 模板。"""
    from src.agents.team_agent.graph import TeamAgent

    agent = _make_agent(
        TeamAgent,
        AppError(ErrorCode.SANDBOX_MACHINE_OFFLINE, args={"machine": "m-42"}),
    )

    event = await _collect_error_event(agent, "src.agents.team_agent.graph")

    data = event["data"]
    assert "m-42" in data["error"]
    assert "{{machine}}" not in data["error"]
    assert data["code"] == "sandbox_machine_offline"


@pytest.mark.asyncio
async def test_search_stream_error_event_keeps_plain_exception_text() -> None:
    """非 AppError 异常仍透传 str() 原文（空消息回退类型名）。"""
    from src.agents.search_agent.graph import SearchAgent

    agent = _make_agent(SearchAgent, RuntimeError("boom"))

    event = await _collect_error_event(
        agent, "src.agents.search_agent.graph", expected_exc=RuntimeError
    )

    assert "boom" in event["data"]["error"]


def test_error_display_message_helper_contract() -> None:
    """kernel 统一 helper：AppError 插值 / 其余 str() / 空串回退类型名。"""
    from src.kernel.errors import error_display_message

    app_err = AppError(ErrorCode.SANDBOX_MACHINE_OFFLINE, args={"machine": "m-7"})
    assert error_display_message(app_err) == "Selected sandbox machine 'm-7' is offline"

    assert error_display_message(RuntimeError("boom")) == "boom"

    class _EmptyError(RuntimeError):
        def __str__(self) -> str:
            return ""

    assert error_display_message(_EmptyError()) == "_EmptyError"


def test_stream_error_branches_use_shared_helper() -> None:
    # 源码结构校验：两处 _stream 错误分支接线统一 helper，防止回归裸 str(e)
    assert "error_display_message(e)" in SEARCH_SOURCE
    assert "error_display_message(e)" in TEAM_SOURCE
