"""Keep archived conversations out of the next turn's working checkpoint."""

from typing import Annotated, NotRequired

from langchain.agents.middleware.types import AgentMiddleware, AgentState, PrivateStateAttr
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.types import Overwrite


class CompactHistoryState(AgentState):
    _archived_human_count: NotRequired[Annotated[int, PrivateStateAttr]]
    _archived_mail_ids: NotRequired[Annotated[list[str], PrivateStateAttr]]


def compact_history(state, *, child=False, keep_current_turn=False):
    event = state.get("_summarization_event")
    messages = state.get("messages")
    if not isinstance(event, dict) or not isinstance(messages, list) or not event.get("file_path"):
        return None
    anchor = event.get("cutoff_message_id")
    cutoff = event.get("cutoff_index")
    created = event.get("created_at_index")
    if (
        not anchor
        or type(cutoff) is not int
        or not isinstance(event.get("summary_message"), HumanMessage)
    ):
        return None
    if event.get("_working_history_compacted") or not all(
        isinstance(m, BaseMessage) for m in messages
    ):
        return None
    boundary = next((i for i, message in enumerate(messages) if message.id == anchor), None)
    if not boundary:
        return None
    # Mid-turn consumers still need the current tool/activity transcript.
    if keep_current_turn and not any(
        isinstance(m, HumanMessage) and not m.name for m in messages[boundary:]
    ):
        return None

    # Match the recovery guard: a repeated unresolved ID stays ambiguous even
    # after one response. Preserve its entire suffix for the normal replay checks.
    pending: dict[str, int] = {}
    controls: dict[str, int] = {}
    settled = 0
    goal_boundary = boundary
    for i in range(boundary):
        message = messages[i]
        if isinstance(message, HumanMessage) and message.name in {
            "evidence_context",
            "task_context",
            "subagent_context",
        }:
            controls[message.name] = i
        elif isinstance(message, AIMessage):
            for call in (*message.tool_calls, *message.invalid_tool_calls):
                identity = call.get("id")
                if not identity:
                    return None
                if call.get("name") == "update_goal" and state.get("_goal_audit"):
                    goal_boundary = settled
                pending[identity] = pending.get(identity, 0) + 1
        elif isinstance(message, ToolMessage) and pending.get(message.tool_call_id) == 1:
            del pending[message.tool_call_id]
        if not pending:
            settled = i + 1

    start = min(goal_boundary, settled)
    retained = sorted(i for i in controls.values() if i < start)
    removed = start - len(retained)
    if removed <= 0:
        return None
    # Old checkpoints and the durable archive remain addressable. Overwrite
    # also forces a LangGraph delta snapshot, so the next read stops here.
    active = [messages[i] for i in retained] + messages[start:]
    updated_event = {
        **event,
        "cutoff_index": boundary - removed,
        "_working_history_compacted": True,
    }
    if type(created) is int:
        updated_event["created_at_index"] = created + boundary - cutoff - removed
    from src.infra.storage.checkpoint import _is_human_message

    hidden_humans = sum(_is_human_message(messages[i]) for i in range(start)) - sum(
        _is_human_message(messages[i]) for i in retained
    )
    update = {
        "messages": Overwrite(active),
        "_summarization_event": updated_event,
        "_archived_human_count": state.get("_archived_human_count", 0) + hidden_humans,
    }

    # Parent/child mail delivery uses stable IDs to suppress redelivery after a crash.
    archived_mail = {
        m.id
        for i in range(start)
        if i not in retained
        and isinstance(m := messages[i], HumanMessage)
        and m.id
        and (m.name == "subagent_message" or (child and not m.name))
    }
    if archived_mail:
        update["_archived_mail_ids"] = sorted(
            archived_mail.union(state.get("_archived_mail_ids", ()))
        )
    return update


class CompactHistoryMiddleware(AgentMiddleware[CompactHistoryState]):
    state_schema = CompactHistoryState

    def __init__(self, *, child=False):
        super().__init__()
        self.child = child

    def before_agent(self, state, runtime):
        return compact_history(state, child=self.child)

    def before_model(self, state, runtime):
        return compact_history(state, child=self.child, keep_current_turn=True)

    def after_agent(self, state, runtime):
        return compact_history(state, child=self.child)
