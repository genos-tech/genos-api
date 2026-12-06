"""The member's own AI apps on MCP (MIP-2834): published to a connected client, never shown to the
in-app agent.

`get_my_agent_track_record`, MCP-only (see `secretary/__init__.py` for why those live outside
`origin/search_engine/`). It exists only while `AGENT_TRACK_RECORD` is on (`McpTool.setting`).
One tool per module, as in `search_engine/agent/tools/`.
"""

from origin.search_engine.agent.tools import register_tool
from origin.views.public.mcp.agent_record.get_my_agent_track_record import (
    GET_MY_AGENT_TRACK_RECORD,
)

AGENT_RECORD_TOOLS = (GET_MY_AGENT_TRACK_RECORD,)

for _tool in AGENT_RECORD_TOOLS:
    register_tool(_tool)
