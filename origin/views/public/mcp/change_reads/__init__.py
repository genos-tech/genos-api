"""What an AI app session read before a change (MIP-2833), on MCP only.

`get_change_reads` lives outside `origin/search_engine/` like the other MCP-only tools (see
`secretary/__init__.py`): the in-app agent never declares or runs it. Published only while the
Django setting `AGENT_CHANGE_READS` is on (`McpTool.setting`, default off).
"""

from __future__ import annotations

from origin.search_engine.agent.tools import register_tool
from origin.views.public.mcp.change_reads.get_change_reads import GET_CHANGE_READS

CHANGE_READS_TOOLS = (GET_CHANGE_READS,)

for _tool in CHANGE_READS_TOOLS:
    register_tool(_tool)
