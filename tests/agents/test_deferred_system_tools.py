from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.tools import BaseTool

from src.agents.search_agent import context as search_context
from src.agents.search_agent.context import SearchAgentContext
from src.agents.team_agent import context as team_context
from src.agents.team_agent.context import TeamAgentContext


class _FakeTool(BaseTool):
    name: str
    description: str = ""

    def _run(self, *args, **kwargs):
        return "sync"

    async def _arun(self, *args, **kwargs):
        return "async"


@pytest.fixture
def lean_settings(monkeypatch):
    from src.kernel.schemas.user import TokenPayload

    monkeypatch.setattr(
        "src.infra.tool.deferred_manager.restore_discovered_tools", AsyncMock(return_value=[])
    )

    monkeypatch.setattr(
        "src.infra.auth.tool_authority.resolve_tool_user",
        AsyncMock(
            side_effect=lambda user_id: (
                TokenPayload(
                    sub="user-1",
                    username="owner",
                    permissions=["memory:read", "memory:write", "memory:delete"],
                )
                if user_id == "user-1"
                else None
            )
        ),
    )
    for module in (team_context, search_context):
        monkeypatch.setattr(module.settings, "ENABLE_SKILLS", False)
        monkeypatch.setattr(module.settings, "ENABLE_MEMORY", False)
        monkeypatch.setattr(module.settings, "ENABLE_SANDBOX", False)
        monkeypatch.setattr(module.settings, "ENABLE_MCP", False)
        monkeypatch.setattr(module.settings, "ENABLE_DEFERRED_TOOL_LOADING", True)


@pytest.mark.parametrize(
    ("module", "context_type"),
    [(team_context, TeamAgentContext), (search_context, SearchAgentContext)],
)
@pytest.mark.asyncio
async def test_context_defers_system_tools_even_when_mcp_is_disabled(
    monkeypatch,
    lean_settings,
    module,
    context_type,
) -> None:
    inline = _FakeTool(name="inline_system", description="Inline system tool")
    deferred = _FakeTool(name="deferred_system", description="Deferred system tool")

    async def internal_tools(**_kwargs):
        return [inline], [deferred]

    monkeypatch.setattr(module, "get_internal_tools_by_exposure_for_user", internal_tools)
    context = context_type(session_id="session-1", user_id="user-1")

    await context.setup()
    await context.get_tools()

    assert "inline_system" in {tool.name for tool in context.tools}
    assert "deferred_system" not in {tool.name for tool in context.tools}
    assert context.deferred_manager is not None
    assert context.deferred_manager.get_tool("deferred_system") is deferred


@pytest.mark.parametrize(
    ("module", "context_type"),
    [(team_context, TeamAgentContext), (search_context, SearchAgentContext)],
)
@pytest.mark.asyncio
async def test_memory_delete_is_deferred_while_retain_and_recall_stay_inline(
    monkeypatch,
    lean_settings,
    module,
    context_type,
) -> None:
    monkeypatch.setattr(module.settings, "ENABLE_MEMORY", True)

    async def no_internal(**_kwargs):
        return [], []

    monkeypatch.setattr(module, "get_internal_tools_by_exposure_for_user", no_internal)
    context = context_type(session_id="session-1", user_id="user-1")

    await context.setup()
    await context.get_tools()

    direct = {tool.name for tool in context.tools}
    assert {"memory_retain", "memory_recall"}.issubset(direct)
    assert "memory_delete" not in direct
    assert context.deferred_manager is not None
    assert context.deferred_manager.get_tool("memory_delete") is not None
    assert "memory_delete" in context.deferred_manager.get_deferred_stubs_string()


@pytest.mark.asyncio
async def test_memory_delete_stays_inline_when_deferred_loading_disabled(
    monkeypatch,
    lean_settings,
) -> None:
    monkeypatch.setattr(team_context.settings, "ENABLE_MEMORY", True)
    monkeypatch.setattr(team_context.settings, "ENABLE_DEFERRED_TOOL_LOADING", False)

    async def no_internal(**_kwargs):
        return [], []

    monkeypatch.setattr(
        team_context,
        "get_internal_tools_by_exposure_for_user",
        no_internal,
    )
    context = TeamAgentContext(session_id="session-1", user_id="user-1")

    await context.setup()

    direct = {tool.name for tool in context.tools}
    assert {"memory_retain", "memory_recall", "memory_delete"}.issubset(direct)
    assert context.deferred_manager is None


@pytest.mark.parametrize(
    ("module", "context_type"),
    [(team_context, TeamAgentContext), (search_context, SearchAgentContext)],
)
@pytest.mark.asyncio
async def test_memory_sop_search_tools_loads_memory_delete(
    monkeypatch,
    lean_settings,
    module,
    context_type,
) -> None:
    """记忆指南 SOP 端到端：search_tools 按名/按能力词搜索都能命中并提升 memory_delete。"""
    monkeypatch.setattr(module.settings, "ENABLE_MEMORY", True)

    async def no_internal(**_kwargs):
        return [], []

    monkeypatch.setattr(module, "get_internal_tools_by_exposure_for_user", no_internal)
    context = context_type(session_id="session-1", user_id="user-1")

    await context.setup()
    await context.get_tools()

    # SOP 前提：memory_delete 在延迟通道里，search_tools 入口由节点注入
    assert context.deferred_manager is not None
    assert context.deferred_manager.get_tool("memory_delete") is not None

    from src.infra.tool.tool_search_tool import ToolSearchTool

    search_tool = ToolSearchTool(manager=context.deferred_manager, search_limit=25)

    # 指南点名工具名 → 按名搜索可提升
    result = await search_tool.ainvoke({"query": "memory_delete"})
    assert "## memory_delete" in result
    assert context.deferred_manager.is_discovered("memory_delete")
    discovered_names = [t.name for t in context.deferred_manager.get_discovered_tools()]
    assert "memory_delete" in discovered_names

    # 自然语言能力词也要命中
    result = await search_tool.ainvoke({"query": "delete memory"})
    assert "## memory_delete" in result


def test_agent_nodes_wire_search_tool_whenever_deferred_manager_exists() -> None:
    """结构断言：主 Agent 节点在 deferred_manager 非空时注入 search_tools（SOP 入口）。"""
    from inspect import getsource

    from src.agents.search_agent import nodes as search_nodes

    for nodes in (search_nodes,):
        source = getsource(nodes)
        assert "context.deferred_manager is not None" in source
        assert "ToolSearchTool(" in source
        assert "ToolSearchMiddleware(" in source


@pytest.mark.asyncio
async def test_compatibility_registration_does_not_reinline_deferred_env_tool(
    monkeypatch,
    lean_settings,
) -> None:
    env_tool = _FakeTool(name="env_var_list", description="List environment variables")

    async def internal_tools(**_kwargs):
        return [], [env_tool]

    monkeypatch.setattr(
        team_context,
        "get_internal_tools_by_exposure_for_user",
        internal_tools,
    )
    monkeypatch.setattr("src.infra.tool.env_var_tool.get_env_var_tools", lambda: [env_tool])
    context = TeamAgentContext(session_id="session-1", user_id="user-1")

    await context.setup()

    assert "env_var_list" not in {tool.name for tool in context.tools}
    assert context.deferred_manager is not None
    assert context.deferred_manager.get_tool("env_var_list") is env_tool


@pytest.mark.asyncio
async def test_disabling_deferred_loading_inlines_all_authorized_system_tools(
    monkeypatch,
    lean_settings,
) -> None:
    monkeypatch.setattr(team_context.settings, "ENABLE_DEFERRED_TOOL_LOADING", False)
    inline = _FakeTool(name="inline_system")
    normally_deferred = _FakeTool(name="normally_deferred")

    async def internal_tools(**_kwargs):
        return [inline], [normally_deferred]

    monkeypatch.setattr(
        team_context,
        "get_internal_tools_by_exposure_for_user",
        internal_tools,
    )
    context = TeamAgentContext(session_id="session-1", user_id="user-1")

    await context.setup()

    assert {"inline_system", "normally_deferred"}.issubset({tool.name for tool in context.tools})
    assert context.deferred_manager is None


@pytest.mark.asyncio
async def test_deferred_system_tools_do_not_force_small_mcp_set_to_defer(
    monkeypatch,
    lean_settings,
) -> None:
    monkeypatch.setattr(team_context.settings, "ENABLE_MCP", True)
    monkeypatch.setattr(team_context.settings, "DEFERRED_TOOL_THRESHOLD", 100)
    system = _FakeTool(name="deferred_system")
    mcp = _FakeTool(name="github:create", description="Create issue")
    object.__setattr__(mcp, "server", "github")

    async def internal_tools(**_kwargs):
        return [], [system]

    async def global_tools(_user_id):
        return [mcp], SimpleNamespace(_server_tool_policies={})

    async def no_disabled(_user_id):
        return set()

    monkeypatch.setattr(
        team_context,
        "get_internal_tools_by_exposure_for_user",
        internal_tools,
    )
    monkeypatch.setattr(team_context, "get_global_mcp_tools", global_tools)
    monkeypatch.setattr(team_context, "get_db_disabled_mcp_tool_names", no_disabled)
    context = TeamAgentContext(session_id="session-1", user_id="user-1")

    await context.setup()
    await context.get_tools()

    assert "github:create" in {tool.name for tool in context.tools}
    assert context.deferred_manager is not None
    assert context.deferred_manager.get_tool("deferred_system") is system
    assert context.deferred_manager.get_tool("github:create") is None


@pytest.mark.asyncio
async def test_team_context_registers_one_search_skills_after_filtering(
    monkeypatch,
    lean_settings,
) -> None:
    monkeypatch.setattr(team_context.settings, "ENABLE_SKILLS", True)

    async def no_internal(**_kwargs):
        return [], []

    class _SkillManager:
        def __init__(self, user_id):
            self.user_id = user_id

        async def get_effective_skills(self):
            return {
                "allowed": {"name": "allowed", "description": "可用技能", "enabled": True},
                "blocked": {"name": "blocked", "description": "禁用技能", "enabled": True},
            }

    monkeypatch.setattr(
        team_context,
        "get_internal_tools_by_exposure_for_user",
        no_internal,
    )
    monkeypatch.setattr(team_context, "SkillManager", _SkillManager)
    context = TeamAgentContext(
        session_id="session-1",
        user_id="user-1",
        disabled_skills=["blocked"],
    )

    await context.setup()

    search_tools = [tool for tool in context.tools if tool.name == "search_skills"]
    assert len(search_tools) == 1
    assert "Name: allowed" in search_tools[0]._run("allowed")
    assert search_tools[0]._run("blocked") == "No Skills matched that query."


@pytest.mark.asyncio
async def test_team_context_omits_search_skills_for_empty_inventory(
    monkeypatch,
    lean_settings,
) -> None:
    monkeypatch.setattr(team_context.settings, "ENABLE_SKILLS", True)

    async def no_internal(**_kwargs):
        return [], []

    class _SkillManager:
        def __init__(self, user_id):
            self.user_id = user_id

        async def get_effective_skills(self):
            return {}

    monkeypatch.setattr(
        team_context,
        "get_internal_tools_by_exposure_for_user",
        no_internal,
    )
    monkeypatch.setattr(team_context, "SkillManager", _SkillManager)
    context = TeamAgentContext(session_id="session-1", user_id="user-1")

    await context.setup()

    assert "search_skills" not in {tool.name for tool in context.tools}


@pytest.mark.parametrize(
    "module,context_type", [(search_context, SearchAgentContext), (team_context, TeamAgentContext)]
)
@pytest.mark.parametrize("mcp_enabled", [False, True])
async def test_internal_discovery_survives_next_turn_without_large_mcp_catalog(
    monkeypatch, lean_settings, module, context_type, mcp_enabled
):
    from src.infra.tool import deferred_manager

    monkeypatch.setattr(module.settings, "ENABLE_MCP", mcp_enabled)
    monkeypatch.setattr(module.settings, "DEFERRED_TOOL_THRESHOLD", 100)
    listed = _FakeTool(name="list_assistants")
    updated = _FakeTool(name="update_assistant")
    blocked = _FakeTool(name="create_assistant")
    monkeypatch.setattr(
        module,
        "get_internal_tools_by_exposure_for_user",
        AsyncMock(return_value=([], [listed, updated, blocked])),
    )
    monkeypatch.setattr(
        module,
        "get_global_mcp_tools",
        AsyncMock(return_value=([], SimpleNamespace(_server_tool_policies={}))),
    )
    monkeypatch.setattr(module, "get_db_disabled_mcp_tool_names", AsyncMock(return_value=set()))
    restore = AsyncMock(
        return_value=["update_assistant", "removed_tool", "list_assistants", "create_assistant"]
    )
    monkeypatch.setattr(deferred_manager, "restore_discovered_tools", restore)
    context = context_type(
        session_id="chief-session", user_id="user-1", disabled_tools=["create_assistant"]
    )
    await context.setup()
    await context.get_tools()
    assert context.deferred_manager.discovered_names == ["update_assistant", "list_assistants"]
    restore.assert_awaited_once_with("chief-session")


@pytest.mark.parametrize(
    "module,cls", [(search_context, SearchAgentContext), (team_context, TeamAgentContext)]
)
async def test_registry_excluded_env_tools_stay_excluded(monkeypatch, lean_settings, module, cls):
    monkeypatch.setattr(
        module, "get_internal_tools_by_exposure_for_user", AsyncMock(return_value=([], []))
    )
    context = cls(session_id="session-1", user_id="user-1")
    await context.setup()
    assert not any(tool.name.startswith("env_var_") for tool in context.tools)
