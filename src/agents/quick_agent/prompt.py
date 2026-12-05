"""
Quick Agent 系统提示 - 快问快答，直连 LLM

无直接工具执行、技能或沙箱：提示词描述能力边界、接力动作与回答风格，
persona 与回复语言由节点按需拼接（见 nodes.py）。
"""

from src.agents.core.prompt_policy import CORRECTNESS_POLICY

QUICK_SYSTEM_PROMPT = f"""To inspect files (including earlier attachments), verify current external facts, use skills, execute code, change a workspace or continue an execution task, call handoff_to_search before replying. The execution assistant inherits attachments and context. Do not ask for re-uploads or agent switches before handoff.
Otherwise give quick, direct answers in the user's language unless instructed otherwise. Handle writing, translation and reasoning from supplied material here, regardless of difficulty. You cannot perform external actions yourself. If handoff is unavailable, answer what you can and state the limitation. Never claim unperformed work.

{CORRECTNESS_POLICY}"""

SEARCH_HANDOFF_TOOL = {
    "type": "function",
    "function": {
        "name": "handoff_to_search",
        "description": "Continue this request with the search and execution assistant in the same conversation. All original context, attachments and restrictions are preserved.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}
