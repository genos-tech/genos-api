"""Which projects a tool caller may read as a whole: the one rule for the tools that answer for a
project (its tasks, tags, sprints, milestones, members and counts)."""

from __future__ import annotations

from django.db.models import Exists, OuterRef, Q, QuerySet

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.agent.tools.base import ToolContext
from origin.views.utils.scope_guards import on_team_q


def member_or_owned_projects(
    ctx: ToolContext, *, with_deleted: bool = False
) -> QuerySet[ProjectMaster]:
    """The team's live projects the caller is on, or owns while on the team. `with_deleted` adds
    the soft-deleted ones, for a read by id that answers those by its own rule (`project_gone`)."""
    member = ProjectMembers.objects.filter(project_id=OuterRef("pk"), attendee_id=ctx.user_id)
    owned = Q(owner_id=ctx.user_id) & on_team_q(OuterRef("team_id"), ctx.user_id)
    projects = ProjectMaster.objects.filter(Q(Exists(member)) | owned, team_id=ctx.team_id)
    return projects if with_deleted else projects.filter(is_deleted=False)


def member_or_owned_project_ids(ctx: ToolContext, *, with_deleted: bool = False) -> set[int]:
    """The ids of `member_or_owned_projects`."""
    projects = member_or_owned_projects(ctx, with_deleted=with_deleted)
    return set(projects.values_list("project_id", flat=True))
