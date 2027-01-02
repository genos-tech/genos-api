"""The caller's right to file a task under another task (MIP-899).

Shared by `create_task` and `update_task`. A parent's title is shown on the
task filed under it, so a task the caller can't read can't be a parent, even
in the same team and project. The structural checks (it exists, the same
team and project, no cycle) are `origin.services.task_reparent`'s.
"""

from __future__ import annotations

from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.acl import task_acl_user_ids
from origin.search_engine.agent.tools import shared_write
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.agent.tools.project_gone import in_deleted_project
from origin.search_engine.agent.tools.task_access import unreadable


def require_readable_parent(parent_task_id: int, ctx: ToolContext) -> None:
    """Raise `ToolForbidden` when `parent_task_id` is a task in the caller's
    team that the caller can't read. A task that doesn't exist, or sits in
    another team, is left to the structural checks, which answer for it."""
    parent = TaskMaster.objects.select_related("project").filter(task_id=parent_task_id).first()
    # A parent of a soft-deleted project is left to `find_parent` too (MIP-1621), which answers it as a missing one.
    if parent is None or in_deleted_project(parent):
        return
    if str(parent.team_id or "") != ctx.team_id:
        # Shared work the person can read is refused in the words a display id gets (MIP-4298).
        if words := shared_write.task_words(parent, ctx):
            raise ToolError(words)
        return
    if ctx.user_id not in task_acl_user_ids(
        parent.project_id, parent.assignee_id, parent.reporter_id
    ):
        raise unreadable(parent, ctx, f"Not authorized to file a task under task {parent_task_id}.")
