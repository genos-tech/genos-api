"""`record_question_answer` (MIP-3285): MCP-only, published while `AGENT_QUESTIONS` is on.

The logic is `origin.services.task_questions`; this is the declaration only. The in-app Genos agent
never declares or runs it (`mcp_only`).
"""

from __future__ import annotations

from origin.search_engine.agent.tools import Tool, register_tool
from origin.services.task_questions import record_answer


def _run(args, ctx):
    return record_answer(
        ctx,
        task_id=args.get("task_id"),
        question_comment_id=args.get("question_comment_id"),
        choice=args.get("choice"),
        answer_text=args.get("answer_text"),
        answered_where=args.get("answered_where"),
        answered_by=args.get("answered_by"),
        reply_comment_id=args.get("reply_comment_id"),
    )


RECORD_QUESTION_ANSWER = Tool(
    name="record_question_answer",
    description=(
        "Record the answer to a question asked in a task comment, wherever the person gave it "
        "(this chat, a terminal, a plain reply). Give `choice` (one of its options) or "
        "`answer_text`, and say where in `answered_where`. If the person answered with a plain "
        "comment on the task, pass `reply_comment_id` instead. Other agents then see it answered."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "task_id": {"type": "INTEGER", "description": "The task."},
            "question_comment_id": {
                "type": "INTEGER",
                "description": "The comment that holds the question, from get_task `questions`.",
            },
            "choice": {"type": "STRING", "description": "One of the question's options."},
            "answer_text": {"type": "STRING", "description": "The answer in words."},
            "answered_where": {
                "type": "STRING",
                "description": "Where it was given, short: 'Claude Code terminal', 'chat'.",
            },
            "answered_by": {
                "type": "STRING",
                "description": "User id of the person who answered. Default: the caller.",
            },
            "reply_comment_id": {
                "type": "INTEGER",
                "description": "The decider's later plain comment on the task that answers it.",
            },
        },
        "required": ["task_id", "question_comment_id"],
    },
    run=_run,
    mcp_only=True,
    requires_approval=True,
)

register_tool(RECORD_QUESTION_ANSWER)
