from deepagents.middleware.summarization import SummarizationMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage


def archived_state(messages, cutoff):
    return {
        "messages": messages,
        "_summarization_event": {
            "cutoff_index": cutoff,
            "cutoff_message_id": messages[cutoff].id,
            "summary_message": HumanMessage("archived decisions", id="s"),
            "file_path": "/conversation_history/thread.001.md",
            "created_at_index": len(messages),
        },
    }


def test_compaction_preserves_model_context_and_stops_delta_replay():
    from src.infra.agent.middleware.compact_history import compact_history

    old = [HumanMessage("old", id=f"old-{i}") for i in range(100)]
    tail = [AIMessage("recent", id="recent"), HumanMessage("continue", id="new")]
    state = archived_state(old + tail, 100)
    update = compact_history(state)
    active = update["messages"].value
    assert active == tail
    project = SummarizationMiddleware._apply_event_to_messages
    assert project(active, update["_summarization_event"]) == project(
        state["messages"], state["_summarization_event"]
    )
    assert update["_archived_human_count"] == 100
    assert compact_history({**state, **update, "messages": active}) is None


def test_compaction_retains_cross_boundary_tool_call_and_latest_control_message():
    from src.infra.agent.middleware.compact_history import compact_history

    call = AIMessage("", id="ai", tool_calls=[{"id": "r", "name": "execute", "args": {}}])
    control = HumanMessage("last snapshot", name="task_context", id="control")
    result = ToolMessage("confirmed", tool_call_id="r", id="result")
    state = archived_state([HumanMessage("old", id="old"), control, call, result], 3)
    update = compact_history(state)
    assert update["messages"].value == [control, call, result]
    assert update["_summarization_event"]["cutoff_index"] == 2
    assert update["_archived_human_count"] == 1


def test_unavailable_archive_or_missing_anchor_preserves_original_history():
    from src.infra.agent.middleware.compact_history import compact_history

    state = archived_state([HumanMessage("a", id="a"), HumanMessage("b", id="b")], 1)
    event = state["_summarization_event"]
    assert compact_history({**state, "_summarization_event": {**event, "file_path": None}}) is None
    assert (
        compact_history({**state, "_summarization_event": {**event, "cutoff_message_id": "gone"}})
        is None
    )


def test_reused_unanswered_call_id_cannot_disappear_after_compaction():
    from src.infra.agent.middleware.compact_history import compact_history

    first = AIMessage("", id="a", tool_calls=[{"id": "r", "name": "execute", "args": {}}])
    second = first.model_copy(update={"id": "b"})
    result = ToolMessage("confirmed once", id="c", tool_call_id="r")
    state = archived_state(
        [HumanMessage("old", id="old"), first, second, result, HumanMessage("later", id="new")], 4
    )
    update = compact_history(state)
    assert update["messages"].value == state["messages"][1:]


async def test_compacted_checkpoint_can_resume_without_fetching_archived_deltas():
    from unittest.mock import patch

    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph

    from src.agents.quick_agent.state import QuickAgentState
    from src.infra.agent.middleware.compact_history import compact_history

    saver = InMemorySaver()
    builder = StateGraph(QuickAgentState)
    builder.add_node("compact", compact_history)
    builder.add_edge(START, "compact")
    builder.add_edge("compact", END)
    graph = builder.compile(checkpointer=saver)
    cfg = {"configurable": {"thread_id": "long"}}
    old = [HumanMessage("old", id=f"old-{i}") for i in range(50)]
    recent = HumanMessage("keep", id="tail")
    await graph.ainvoke(archived_state(old + [recent], 50), cfg)
    with patch.object(
        saver, "aget_delta_channel_history", side_effect=AssertionError("cold history read")
    ):
        live = await graph.aget_state(cfg)
    assert live.values["messages"] == [recent]
    assert live.values["_archived_human_count"] == 50
    older = [s async for s in graph.aget_state_history(cfg)]
    assert any(s.values.get("messages") == old + [recent] for s in older)


def test_compacted_checkpoint_retains_fork_turn_number_and_older_checkpoints_still_match():
    from types import SimpleNamespace

    from langgraph.checkpoint.serde.types import _DeltaSnapshot

    from src.infra.agent.middleware.compact_history import compact_history
    from src.infra.storage.checkpoint import _matches_fork_boundary

    old = HumanMessage("first turn", id="old")
    tail = HumanMessage("second turn", id="new")
    state = archived_state([old, tail], 1)
    update = compact_history(state)
    snapshot = SimpleNamespace(
        checkpoint={
            "channel_values": {
                "messages": _DeltaSnapshot(update["messages"].value),
                "_archived_human_count": update["_archived_human_count"],
            }
        }
    )
    assert _matches_fork_boundary(snapshot, turn_index=2, target_type="user")
    assert not _matches_fork_boundary(snapshot, turn_index=1, target_type="user")
    previous = SimpleNamespace(checkpoint={"channel_values": {"messages": [old]}})
    assert _matches_fork_boundary(previous, turn_index=1, target_type="user")


def test_second_summary_accumulates_fork_offset_without_dropping_bound_reasoning_policy():
    from src.infra.agent.middleware.compact_history import compact_history

    old = [HumanMessage("old", id=f"old-{i}") for i in range(3)]
    tail = AIMessage(
        content=[{"type": "thinking", "thinking": "bound"}, {"type": "text", "text": "keep"}],
        id="recent",
    )
    state = archived_state(old + [tail, HumanMessage("continue", id="new")], 3)
    state["_archived_human_count"] = 5
    result = compact_history(state)
    assert result["_archived_human_count"] == 8
    project = SummarizationMiddleware._apply_event_to_messages
    assert project(result["messages"].value, result["_summarization_event"]) == project(
        state["messages"], state["_summarization_event"]
    )


async def test_forked_child_receives_same_effective_history_without_archived_prefix():
    from langchain.agents import create_agent
    from langgraph.checkpoint.memory import InMemorySaver

    from src.infra.agent.subagent_sessions import SubagentSessions
    from tests.agents.core.test_fork_subagent_contract import _ScriptedChatModel

    saver = InMemorySaver()
    model = _ScriptedChatModel(script=[AIMessage(content="done")])

    async def build(role, inbox):
        return create_agent(model, middleware=[inbox], checkpointer=saver)

    sessions = SubagentSessions(
        session_id="parent",
        user_id="owner",
        build_graph=build,
        checkpointer=saver,
        fork_types=frozenset({"worker"}),
    )
    source = archived_state([HumanMessage("cold", id="a"), HumanMessage("recent", id="b")], 1)
    await sessions.start("worker", "continue", call_id="fork", config={}, initial_state=source)
    contents = [m.content for m in model.calls[-1]]
    assert "recent" in contents and "archived decisions" in contents and "cold" not in contents
    assert source["messages"][0].content == "cold"


def test_child_archive_keeps_only_receipt_ids_for_previously_delivered_messages():
    from src.infra.agent.middleware.compact_history import compact_history
    from src.infra.agent.subagent_sessions import SubagentSessions

    state = archived_state(
        [HumanMessage("private payload", id="delivered"), HumanMessage("new", id="tail")], 1
    )
    update = compact_history(state, child=True)
    assert update["_archived_mail_ids"] == ["delivered"]
    sessions = SubagentSessions(
        session_id="parent", user_id="owner", build_graph=None, checkpointer=None
    )
    sessions.records["child"] = {"pending": [{"id": "delivered", "content": "private payload"}]}
    assert sessions.drain("child", update["messages"].value, update["_archived_mail_ids"]) == []


def test_midturn_compaction_preserves_current_tool_transcript_until_turn_end():
    from src.infra.agent.middleware.compact_history import CompactHistoryMiddleware

    hook = CompactHistoryMiddleware()
    state = archived_state(
        [HumanMessage("current task", id="task"), AIMessage("working", id="step")], 1
    )
    assert hook.before_model(state, None) is None
    assert hook.after_agent(state, None)["messages"].value == state["messages"][1:]
