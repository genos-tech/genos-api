"""The pictures in a task, a comment or a note, for an AI app (MIP-4212).

The text an AI app reads holds a picture as an address under `/media/`, which answers 401 to it.
`get_pictures` gives the pictures themselves as MCP image content. One read, MCP-only (see
`secretary/__init__.py` for why such tools live outside `origin/search_engine/`).
"""

from origin.search_engine.agent.tools import register_tool
from origin.views.public.mcp.pictures.get_pictures import GET_PICTURES

register_tool(GET_PICTURES)
