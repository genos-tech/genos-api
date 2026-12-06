"""`get_my_agent_track_record` (MIP-2834): MCP-only, see `agent_record/__init__.py`.

Per AI app, how the member's own apps' task changes held up. Read-only; the rules are in
`origin/services/agent_track_record.py`.
"""

from __future__ import annotations

from typing import Any

from origin.search_engine.agent.tools import Tool, ToolContext, ToolError
from origin.services import agent_track_record


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    try:
        days = agent_track_record.window_days(args.get("days"))
        agent = agent_track_record.agent_arg(args.get("agent"))
    except agent_track_record.BadArgument as exc:
        raise ToolError(str(exc)) from exc
    payload = agent_track_record.build(
        viewer_id=ctx.user_id, team_id=ctx.team_id, days=days, agent=agent
    )
    apps = payload["agents"]
    payload["__summary__"] = (
        "; ".join(f"{a['agent']}: {a['summary']}" for a in apps)
        if apps
        else f"No AI app of the member changed tasks in the last {days} days."
    )
    return payload


GET_MY_AGENT_TRACK_RECORD = Tool(
    name="get_my_agent_track_record",
    description="Read how the member's own AI apps' task changes held up, per app.",
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "days": {
                "type": "INTEGER",
                "description": "The window: 7, 14 or 31 days. Default 31.",
            },
            "agent": {
                "type": "STRING",
                "description": "Only one app: claude, chatgpt, api_key or other_app.",
            },
        },
    },
    run=_run,
    mcp_only=True,
)
