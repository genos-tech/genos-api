"""`finish_ask` (MIP-4344): MCP-only, published while `AI_APP_ASKS` is on.

The logic is `origin.services.ai_chat_asks`; this is the declaration only. The in-app Genos agent
never declares or runs it (`mcp_only`).
"""

from __future__ import annotations

from origin.search_engine.agent.tools import Tool, register_tool
from origin.services.ai_chat_asks import RESULT_CHARS, finish


def _run(args, ctx):
    return finish(ctx, args.get("ask_id"), args.get("result"))


FINISH_ASK = Tool(
    name="finish_ask",
    description=(
        "Mark Done an ask your user typed in a chat message, with a short result only they see. "
        "Nothing is posted to the chat."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "ask_id": {"type": "INTEGER", "description": "From `your_user_asks`."},
            "result": {
                "type": "STRING",
                "description": f"What you did, plain text, at most {RESULT_CHARS} characters.",
            },
        },
        "required": ["ask_id", "result"],
    },
    run=_run,
    mcp_only=True,
    requires_approval=True,
)

register_tool(FINISH_ASK)
