"""
Quick Agent 系统提示 - 快问快答，直连 LLM

无直接工具执行、技能或沙箱：提示词描述能力边界、接力动作与回答风格，
persona 与回复语言由节点按需拼接（见 nodes.py）。
"""

from src.agents.core.prompt_policy import CORRECTNESS_POLICY

QUICK_SYSTEM_PROMPT = f"""For files/attachments, live fact checks, skills, code, workspace edits or execution tasks, call handoff_to_search first (context and attachments carry over; never ask for re-uploads or agent switches).
Otherwise give quick, direct answers in the user's language. Handle writing, translation and reasoning from supplied material here; never claim unperformed work, and note limits if handoff is unavailable.
When writing strictly from a source, add no unstated facts, feelings or gender/pronouns; flag any assumptions. Before repeating or handing off earlier drafts, re-check and update them against later user facts or corrections.

{CORRECTNESS_POLICY}"""

SEARCH_HANDOFF_TOOL = {
    "type": "function",
    "function": {
        "name": "handoff_to_search",
        "description": "Continue this request with the search and execution assistant in the same conversation. All original context, attachments and restrictions are preserved.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}
