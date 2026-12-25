"""`list_project_members` tool — who is on ONE project (A1-ext, membership).

The membership graph (`ProjectMembers`) existed only as an ACL guard
inside other tools; nothing let the agent ANSWER "who is on the Website
Redesign project?" — `get_team_members` lists the whole team, which is
the wrong grain. This tool exposes the project-level roster.

ACL contract (same shape as `get_project_summary`):
  * Tenant guard: project.team_id must equal ctx.team_id.
  * Membership guard: ctx.user_id must itself appear in ProjectMembers
    for the requested project — a non-member may not enumerate another
    project's roster (it leaks organisational structure).
  * System / soft-deleted users are excluded from the result.

Emails only when `include_email` asks for them, as in `get_team_members`
(MIP-622).
"""

from __future__ import annotations

from typing import Any

from origin.models.common.mention_group_models import MentionGroupLink
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.agent.tools import group_access
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.project_scope import open_from_here, read_reach
from origin.services.hidden_scope import project_hidden_from


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    raw_project_id = args.get("project_id")
    try:
        project_id = int(raw_project_id)
    except (TypeError, ValueError):
        raise ToolError(f"`project_id` must be an integer (got {raw_project_id!r}).")

    try:
        project = ProjectMaster.objects.get(project_id=project_id, is_deleted=False)
    except ProjectMaster.DoesNotExist:
        raise ToolError(f"Project {project_id} not found.")

    if not open_from_here(ctx, project.team_id, project.project_id):
        # The words of a missing one, so a guessed id does not say which projects exist in
        # other teams (MIP-1519). Only the class differs: it counts toward the MCP refusal
        # alarm. Same pattern as `milestone_access.load_project`.
        raise ToolForbidden(f"Project {project_id} not found.")

    if project_hidden_from(project, ctx.user_id):
        # A hidden project reads as a missing one to a non-member (MIP-1947); the class still
        # counts toward the refusal alarm.
        raise ToolForbidden(f"Project {project_id} not found.")

    memberships = ProjectMembers.objects.filter(project_id=project_id).select_related("attendee")
    if project_id not in read_reach(ctx).project_ids:
        raise ToolForbidden(
            f"Not authorized to access project {project_id}. You are not a member of that project."
        )

    # The app's member list of a shared project shows no address.
    include_email = args.get("include_email") is True and str(project.team_id) == ctx.team_id
    # Who came in through a linked mention group (MIP-2941); nothing while the switch is off.
    via = group_access.via_by_user(ctx, MentionGroupLink.PROJECT, project_id)
    members = []
    for m in memberships:
        u = m.attendee
        if u is None or u.is_deleted or u.is_system_user:
            continue
        member = {
            "user_id": str(u.id),
            "username": u.username or "",
            "joined_at": m.ts_joined_at.isoformat() if m.ts_joined_at else None,
        }
        if include_email:
            member["email"] = u.email or ""
        member.update(via.get(str(u.id), {}))
        members.append(member)

    return {
        "project_id": project_id,
        "project_name": project.project_name,
        "members": members,
        "__summary__": f"{len(members)} member(s) on {project.project_name}",
    }


LIST_PROJECT_MEMBERS = Tool(
    name="list_project_members",
    description=(
        "List the members of ONE specific project (user_id, username, "
        "joined_at). Use this for 'who is on project X?' / "
        "'who's working on the redesign?' questions — NOT get_team_members, "
        "which lists the whole team regardless of project. Requires the "
        "project_id (find it via list_projects first if you only have a "
        "name). You must be a member of the project yourself."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "project_id": {
                "type": "INTEGER",
                "description": "The project's integer id (from list_projects).",
            },
            "include_email": {
                "type": "BOOLEAN",
                "description": (
                    "Also return each member's email. Only when the user asks "
                    "for an email address; names and ids answer everything else."
                ),
            },
        },
        "required": ["project_id"],
    },
    run=_run,
)
