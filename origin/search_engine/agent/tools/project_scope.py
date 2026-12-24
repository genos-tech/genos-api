"""Which projects a tool caller may read as a whole: the one rule for the tools that list, filter or
look up a project's tasks, tags and sprints."""

from __future__ import annotations

from django.db.models import Exists, OuterRef, Q

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.agent.tools.base import ToolContext
from origin.views.utils.scope_guards import on_team_q


def member_or_owned_project_ids(ctx: ToolContext) -> set[int]:
    """The team's live projects the caller is on, or owns while on the team."""
    member = ProjectMembers.objects.filter(project_id=OuterRef("pk"), attendee_id=ctx.user_id)
    owned = Q(owner_id=ctx.user_id) & on_team_q(OuterRef("team_id"), ctx.user_id)
    return set(
        ProjectMaster.objects.filter(
            Q(Exists(member)) | owned, team_id=ctx.team_id, is_deleted=False
        ).values_list("project_id", flat=True)
    )
