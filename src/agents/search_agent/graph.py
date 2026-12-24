"""
Search Agent - 基于 LangGraph 的 Graph Agent

外层 Graph 管理多个节点，agent_node 执行 LLM + 工具调用。
后续可扩展：检索节点、记忆节点、规划节点等。

架构:
    START -> agent_node -> END

优化点：
1. 去掉外层 checkpoint（只保留内层 MemorySaver）
2. 使用 stream_mode="updates" 减少事件开销

后续可扩展:
    - START -> retrieve_node -> agent_node -> END
    - START -> plan_node -> agent_node -> summarize_node -> END
"""

import asyncio
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Dict

from langchain_core.runnables import RunnableConfig

from src.agents.core.base import (
    BaseGraphAgent,
    GraphBuilder,
    build_presenter_langsmith_metadata,
    register_agent,
)
from src.agents.search_agent.context import SearchAgentContext
from src.agents.search_agent.nodes import agent_node
from src.agents.search_agent.state import SearchAgentState

# 设置用户上下文，供 backend 使用
from src.infra.backend.context import set_user_context
from src.infra.logging import get_logger
from src.infra.task.exceptions import TaskInterruptedError
from src.infra.writer.present import Presenter, PresenterConfig
from src.kernel.config import settings
from src.kernel.errors import error_display_message

logger = get_logger(__name__)


# ============================================================================
# SearchAgent 类
# ============================================================================


@register_agent("search")
class SearchAgent(BaseGraphAgent):
    """
    Search Agent

    基于 LangGraph 的多节点 Agent，当前包含 agent_node。
    可扩展：检索节点、记忆节点、规划节点等。
    """

    _agent_id = "search"
    _agent_name = "Search Agent"
    _name_key = "agents.search.name"
    _description = "基于 LangGraph 的搜索和执行 Agent"
    _description_key = "agents.search.description"
    _version = "1.0.0"
    _sort_order = 1  # 排序权重，数值越小越靠前
    _supports_sandbox = True  # 支持沙箱环境
    # Agent 选项配置（供前端渲染）
    _options = {
        "enable_thinking": {
            "type": "string",
            "default": "medium",
            "label": "Thinking",
            "label_key": "agentOptions.enableThinking.label",
            "description": "Control thinking intensity (supported models only)",
            "description_key": "agentOptions.enableThinking.description",
            "icon": "Brain",
            "options": [
                {"value": "low", "label_key": "agentOptions.enableThinking.options.low"},
                {"value": "medium", "label_key": "agentOptions.enableThinking.options.medium"},
                {"value": "high", "label_key": "agentOptions.enableThinking.options.high"},
                {"value": "max", "label_key": "agentOptions.enableThinking.options.max"},
            ],
        },
        "enable_code_interpreter": {
            "type": "boolean",
            "default": True,
            "label": "Code Interpreter",
            "label_key": "agentOptions.enableCodeInterpreter.label",
            "description": "Run lightweight JavaScript/TypeScript in an isolated interpreter",
            "description_key": "agentOptions.enableCodeInterpreter.description",
            "icon": "Settings",
        },
    }

    @property
    def state_class(self) -> type:
        return SearchAgentState

    def build_graph(self, builder: GraphBuilder) -> None:
        """
        构建 Graph

        当前结构: START -> agent_node -> END

        后续可扩展:
        - START -> retrieve_node -> agent_node -> END
        - START -> plan_node -> agent_node -> summarize_node -> END
        """
        builder.add_node("agent", agent_node)
        builder.set_entry_point("agent")
        builder.add_edge("agent", "END")

    async def initialize(self) -> None:
        """初始化 Agent"""
        if self._initialized:
            return

        # Keep the outer graph stateless for now: it only wraps one agent node, while
        # conversation history is persisted by the inner deep agent checkpointer.
        # If this outer graph grows into a multi-node workflow that needs resume or
        # per-node recovery, add an outer checkpointer with an isolated namespace or
        # thread id so it cannot collide with the inner graph's message state.
        builder = GraphBuilder(self.state_class)
        self.build_graph(builder)
        self._graph = builder.compile(
            checkpointer=None,
            recursion_limit=settings.SESSION_MAX_RUNS_PER_SESSION,
        )

        self._initialized = True
        logger.info(f"{self.name} initialized (no outer checkpointer)")

    async def _stream(
        self,
        message: str,
        session_id: str,
        user_id: str | None = None,
        presenter=None,
        **kwargs,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        执行 graph，事件由 agent_node 内部通过 presenter.emit 直接发送。

        这里只需要：
        1. yield metadata（让 manager.py 保存）
        2. 执行 graph
        3. yield done/error
        """
        if not self._initialized:
            await self.initialize()

        set_user_context(user_id or "default", session_id)

        # 如果没有传入 presenter，创建一个仅用于生成事件的
        if presenter is None:
            presenter = Presenter(
                PresenterConfig(
                    session_id=session_id,
                    agent_id=self.agent_id,
                    agent_name=self.name,
                    user_id=user_id,
                    enable_storage=True,
                )
            )

        # 创建并初始化 SearchAgentContext
        disabled_tools = kwargs.get("disabled_tools")
        disabled_skills = kwargs.get("disabled_skills")
        enabled_skills = kwargs.get("enabled_skills")
        disabled_mcp_tools = kwargs.get("disabled_mcp_tools")
        enabled_mcp_servers = kwargs.get("enabled_mcp_servers")
        context = SearchAgentContext(
            session_id=session_id,
            agent_id=self.agent_id,
            user_id=user_id,
            disabled_tools=disabled_tools,
            disabled_skills=disabled_skills,
            enabled_skills=enabled_skills,
            disabled_mcp_tools=disabled_mcp_tools,
            enabled_mcp_servers=enabled_mcp_servers,
            auto_mode=kwargs.get("auto_mode", False),
        )
        await context.setup()

        # 发送 metadata
        yield presenter.metadata()

        # 构建 config
        agent_options = kwargs.get("agent_options", {})

        langsmith_context = {
            "agent_options": agent_options,
            "disabled_tools": disabled_tools,
            "disabled_skills": disabled_skills,
            "enabled_skills": enabled_skills,
            "persona_system_prompt": kwargs.get("persona_system_prompt"),
            "disabled_mcp_tools": disabled_mcp_tools,
            "enabled_mcp_servers": enabled_mcp_servers,
            "base_url": kwargs.get("base_url", ""),
            "active_goal": kwargs.get("active_goal"),
            "recommendation_input": kwargs.get("recommendation_input"),
            "attachments": kwargs.get("attachments", []),
        }
        langsmith_metadata = await build_presenter_langsmith_metadata(
            presenter,
            langsmith_context,
        )

        hitl_resume = kwargs.get("hitl_resume")

        config: RunnableConfig = {
            "configurable": {
                "thread_id": session_id,
                "presenter": presenter,
                "context": context,
                "agent_options": agent_options,
                "disabled_tools": disabled_tools,
                "disabled_skills": disabled_skills,
                "enabled_skills": enabled_skills,
                "persona_system_prompt": kwargs.get("persona_system_prompt"),
                "disabled_mcp_tools": disabled_mcp_tools,
                "enabled_mcp_servers": enabled_mcp_servers,
                "base_url": kwargs.get("base_url", ""),  # 传递 base_url 给工具使用
                "active_goal": kwargs.get("active_goal"),
                "auto_mode": kwargs.get("auto_mode", False),
                "recommendation_input": kwargs.get("recommendation_input"),
                "hitl_resume": hitl_resume,
                "goal_started_at": kwargs.get("goal_started_at"),
            },
            "metadata": langsmith_metadata,
            "recursion_limit": settings.SESSION_MAX_RUNS_PER_SESSION,
        }

        # 初始状态
        attachments = kwargs.get("attachments", [])
        initial_state = {
            "input": message,
            "session_id": session_id,
            "messages": [],  # 历史消息由 agent_node 内部的 deep_agent 管理
            "output": "",
            "attachments": attachments,
        }
        logger.info(
            f"[SearchAgent] initial_state attachments: {len(attachments) if attachments else 0} items"
        )

        try:
            # 直接执行 graph（用 ainvoke 而非 astream，因为不需要处理流式事件）
            # 事件由 agent_node 内部通过 presenter.emit 直接保存
            graph_task = asyncio.ensure_future(self._graph.ainvoke(initial_state, config))
            self._stream_tasks[presenter.run_id] = graph_task

            await graph_task

        except asyncio.CancelledError:
            if not graph_task.done():
                graph_task.cancel()
                try:
                    await graph_task
                except (asyncio.CancelledError, TaskInterruptedError):
                    pass
            raise

        except TaskInterruptedError:
            if not graph_task.done():
                graph_task.cancel()
                try:
                    await graph_task
                except (asyncio.CancelledError, TaskInterruptedError):
                    pass
            raise

        except Exception as e:
            # 错误事件由 agent_node 内部处理，这里只 yield 给 manager
            # AppError 只带 args 时 str() 是 {{machine}} 模板原文（#1434），走统一插值
            err_code = getattr(e, "error_code", None)
            yield presenter.error(
                error_display_message(e), type(e).__name__, code=err_code.code if err_code else None
            )
            raise

        finally:
            # goal:end 必须在 done 之前发出，保证事件顺序正确
            # 放在 finally 中确保即使异常也能发出
            active_goal = kwargs.get("active_goal")
            goal_started_at = kwargs.get("goal_started_at")
            if active_goal is not None and not getattr(presenter, "hitl_suspended", False):
                yield {
                    "event": "goal:end",
                    "data": {
                        "goal": active_goal,
                        "started_at": goal_started_at,
                        "ended_at": datetime.now(timezone.utc).isoformat(),
                    },
                }
            self._stream_tasks.pop(presenter.run_id, None)
            await context.close()

        if getattr(presenter, "hitl_suspended", False):
            yield {
                "event": "hitl:suspended",
                "data": {
                    "session_id": session_id,
                    "run_id": presenter.run_id,
                    "status": "waiting_human",
                },
            }
        else:
            yield presenter.done()
