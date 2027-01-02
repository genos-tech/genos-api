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
from origin.services.member_roles import OWNER, can_manage, resolve_project_role
from origin.services.share_roles import is_view_only_project
from origin.views.utils.scope_guards import is_team_member

# What the Genos app asks of a person for a project's own writes. "Open it in the Genos app" is
# said only where the app would let them.
MEMBER = "member"  # milestones, sprints, tags and notes: anyone on the project
MANAGER = "manager"  # the name, code, labels and roles: its owner or an editor
PROJECT_OWNER = "owner"  # deleting it
OWNING_TEAM = "owning_team"  # adding people: the team that owns it
GROUP = "group"  # linking or unlinking a group: who manages the project, in the team that owns it
LEAVE = "leave"  # removing oneself: anyone on the project but its owner

# What a write on a note asks in the app.
NOTE_EDIT = "edit"
NOTE_COMMENT = "comment"  # anyone who can open the note
NOTE_STAR = "star"  # the person's own bookmark: anyone who can open the note
NOTE_SHARE = "share"  # only its owner

_ONLY = {
    MANAGER: "In the Genos app only the project's owner or an editor can do this, so ask one of "
    "them.",
    PROJECT_OWNER: "In the Genos app only the project's owner can do this.",
    OWNING_TEAM: "In the Genos app people of the team that owns the project add its members, so "
    "ask one of them. A manager of your own team can add your colleagues from the share.",
    GROUP: "In the Genos app only who manages the project, in the team that owns it, can link or "
    "unlink a group, so ask one of them.",
    LEAVE: "In the Genos app the project's owner cannot leave it.",
}


def _app_lets(project: Any, ctx: ToolContext, needs: str) -> bool:
    """Would the app let this person (who is on the shared project) do what `needs` asks?"""
    if needs == MEMBER:
        return True
    if needs == OWNING_TEAM:
        return is_team_member(project.team_id, ctx.user_id)
    role = resolve_project_role(project, ctx.user_id)
    if needs == LEAVE:
        return role != OWNER
    if needs == GROUP:
        return is_team_member(project.team_id, ctx.user_id) and can_manage(role)
    return role == OWNER if needs == PROJECT_OWNER else can_manage(role)


def _shared_here(project: Any, ctx: ToolContext) -> bool:
    """Is `project` another team's, and one the person can open from the team of the call?"""
    return project is not None and project.project_id in shared_with_caller(ctx).get(
        str(project.team_id or ""), ()
    )


def _words(
    subject: str, project: Any, ctx: ToolContext, app_refuses: str = "", *, access: bool = False
) -> str:
    """`app_refuses`: the sentence to end with where the app would not let them either. `access`:
    the write changes who has access, which View only and an archive do not stop."""
    said = f"{subject} can be read here but not changed: "
    if not access and is_view_only_project(project.project_id, ctx.user_id):
        return said + (
            "its project is shared with your team as View only, so the Genos app does not let "
            "you change it either. Nothing was changed."
        )
    if not access and project.archived_at:
        return said + "its project is archived. Nothing was changed."
    said += (
        "it belongs to another team, which shares the project with yours, and changes made here "
        "reach only your own team's work. Nothing was changed. "
    )
    if app_refuses:
        return said + app_refuses
    said += "To change it, open it in the Genos app."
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


def other_team_project(
    project: Any,
    ctx: ToolContext,
    missing: str = "",
    *,
    needs: str = MEMBER,
    subject: str = "",
    access: bool = False,
) -> ToolError:
    """`other_team_task` for a write that names another team's project, or something it holds
    (`subject`, such as "Milestone 5"). `missing` is the caller's own "not found" sentence."""
    if _shared_here(project, ctx):
        refuses = "" if _app_lets(project, ctx, needs) else _ONLY[needs]
        named = subject or f"Project {project.project_id}"
        return ToolError(_words(named, project, ctx, refuses, access=access))
    return ToolForbidden(missing or f"Project {project.project_id} not found.")


def other_team_row(
    row: Any, project: Any, ctx: ToolContext, subject: str, missing: str
) -> ToolError:
    """`other_team_project` for a row a project holds (a milestone, a sprint, a note): the reason
    is said only for a row its project's own team holds, which is what the reads show."""
    if project is not None and str(row.team_id or "") == str(project.team_id or ""):
        return other_team_project(project, ctx, missing, subject=subject)
    return ToolForbidden(missing)


def note_words(note_id: int, project: Any, ctx: ToolContext, *, need: str, app_lets: bool) -> str:
    """Why a task note of a shared project, which the person can read, cannot be changed from
    here. `need`: what the write asks in the app (`NOTE_*`); `app_lets`: may they do it there."""
    if need == NOTE_STAR:
        return (
            f"Note {note_id} can be read here but not starred from here: it belongs to another "
            "team, which shares the project with yours. Nothing was changed. You can star it in "
            "the Genos app."
        )
    refuses = ""
    if not app_lets:
        refuses = (
            "In the Genos app only the note's owner can change who it is shared with, so ask them."
            if need == NOTE_SHARE
            else "The Genos app does not let you edit it either; ask its owner."
        )
    return _words(f"Note {note_id}", project, ctx, refuses, access=need == NOTE_SHARE)
