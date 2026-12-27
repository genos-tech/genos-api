"""Repeating project tasks for a connected app (MIP-4107): `manage_task_repeat`, and `repeat` on
`get_task`.

MCP-only, so the tool is filed in `MCP_ONLY_REGISTRY`: Genos's own assistant neither declares nor
runs it. Importing the package registers it. Both exist only while `TASK_REPEATS_ENABLED` is on
(`McpTool.setting` / `McpTool.gated_by`); the rules are `services.task_repeats`.
"""

from origin.views.public.mcp.task_repeat import manage_task_repeat  # noqa: F401
