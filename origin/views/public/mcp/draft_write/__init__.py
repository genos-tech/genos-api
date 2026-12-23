"""The one chat write a connected app has: a draft the member sends themselves (MIP-3520).

MCP-only, so it is filed in `MCP_ONLY_REGISTRY`: Genos's own assistant neither declares nor runs
it. Importing the package registers it.
"""

from origin.views.public.mcp.draft_write import create_chat_draft  # noqa: F401
