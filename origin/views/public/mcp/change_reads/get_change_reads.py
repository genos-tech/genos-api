"""`get_change_reads` (MIP-2833): MCP-only, see `change_reads/__init__.py`.

The logic (the join of a change's run to the agent call log, who sees what, the access checks) lives
in `origin.services.change_reads`, which the app card endpoint calls too; this file is the tool
declaration only.
"""

from __future__ import annotations

from origin.search_engine.agent.tools import Tool
from origin.services.change_reads import (  # noqa: F401 (re-exported for the tests)
    MAX_ITEMS,
    NOTE_NO_RUN,
    NOTE_NOT_YOURS,
    NOTE_NOTHING_READ,
    WINDOW,
    change_reads,
)

GET_CHANGE_READS = Tool(
    name="get_change_reads",
    description="What the same AI app session read just before one of your changes on a task.",
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "task_id": {"type": "INTEGER", "description": "The task the change is on."},
            "activity_id": {
                "type": "INTEGER",
                "description": "The change, from get_task_history. Omit for your app's newest.",
            },
        },
        "required": ["task_id"],
    },
    run=change_reads,
    mcp_only=True,
)
