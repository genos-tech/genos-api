"""What a write says about another team's shared work (MIP-4298).

The read tools answer, in a team a project is shared with, for what the person can open there
(`project_scope.read_reach`). The write tools change only the work of the connection's own team.
A write that names shared work the person can read says so and why; the words of a missing id
("not found") are for everything the person cannot read, which is the rule each function here asks
before it says more.
"""

from __future__ import annotations

from typing import Any

from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.acl import task_acl_user_ids
from origin.search_engine.agent.tools.base import ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.project_gone import in_deleted_project
from origin.search_engine.agent.tools.project_scope import shared_with_caller
from origin.services.share_roles import is_view_only_project
from origin.views.utils.scope_guards import is_team_member


def _shared_here(project: Any, ctx: ToolContext) -> bool:
    """Is `project` another team's, and one the person can open from the team of the call?"""
    return project is not None and project.project_id in shared_with_caller(ctx).get(
        str(project.team_id or ""), ()
    )


def _words(subject: str, project: Any, ctx: ToolContext) -> str:
    said = f"{subject} can be read here but not changed: "
    if is_view_only_project(project.project_id, ctx.user_id):
        return said + (
            "its project is shared with your team as View only, so the Genos app does not let "
            "you change it either. Nothing was changed."
        )
    if project.archived_at:
        return said + "its project is archived. Nothing was changed."
    said += (
        "it belongs to another team, which shares the project with yours, and changes made here "
        "reach only your own team's work. Nothing was changed. To change it, open it in the "
        "Genos app."
    )
    if is_team_member(project.team_id, ctx.user_id):
        said += (
            " You are a member of that team too, so Genos connected to the team that owns it can "
            "change it as well."
        )
    return said


def task_words(task: TaskMaster, ctx: ToolContext) -> str | None:
    """Why `task` (loaded with `select_related("project")`) cannot be changed from here, when the
    person can read it here; else None. The same rule as `fetch_task`: a live task of a shared
    project, whose readers include the person."""
    if str(task.team_id or "") == ctx.team_id or task.is_deleted or in_deleted_project(task):
        return None
    project = task.project
    if not _shared_here(project, ctx) or str(task.team_id or "") != str(project.team_id):
        return None
    if ctx.user_id not in task_acl_user_ids(task.project_id, task.assignee_id, task.reporter_id):
        return None
    return _words(f"{task.display_id} (task {task.task_id})", project, ctx)


def other_team_task(task: TaskMaster, ctx: ToolContext) -> ToolError:
    """What a write raises for a task of another team. A person who can read it hears why (a plain
    `ToolError`: they are not probing); anyone else hears what they would for a missing id, as a
    `ToolForbidden`, so the MCP refusal alarm still counts it (MIP-1531)."""
    words = task_words(task, ctx)
    if words:
        return ToolError(words)
    return ToolForbidden(f"Task {task.task_id} not found.")


def other_team_project(project: Any, ctx: ToolContext, missing: str = "") -> ToolError:
    """`other_team_task` for a write that names another team's project. `missing` is the caller's
    own "not found" sentence."""
    if _shared_here(project, ctx):
        return ToolError(_words(f"Project {project.project_id}", project, ctx))
    return ToolForbidden(missing or f"Project {project.project_id} not found.")
