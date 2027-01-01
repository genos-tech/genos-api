"""`get_open_work` (MIP-4215): where every open task of a milestone, folder or project stands, in
one call. MCP-only, as `secretary/__init__.py` says why: published to a connected client, never
shown to the in-app agent."""

from __future__ import annotations

from origin.search_engine.agent.tools import register_tool
from origin.views.public.mcp.open_work.get_open_work import GET_OPEN_WORK, with_open_work_pointer

register_tool(GET_OPEN_WORK)

__all__ = ["GET_OPEN_WORK", "with_open_work_pointer"]
