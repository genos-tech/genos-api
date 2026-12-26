"""Which projects a tool caller may read as a whole: the one rule for the tools that answer for a
project (its tasks, tags, sprints, milestones, members and counts).

`member_or_owned_*` are the team's own projects, what a write may touch. `read_reach` adds the
projects other teams shared with this one that the caller can open there
(`scope_guards.shared_projects_open_from`): for the tools that only read."""

from __future__ import annotations

from typing import Any, NamedTuple

from django.db.models import Exists, OuterRef, Q, QuerySet

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.agent.tools.base import ToolContext
from origin.views.utils.scope_guards import on_team_q, shared_projects_open_from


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


class Reach(NamedTuple):
    """The projects a read answers for in the team the call is made from."""

    team_id: str
    own: frozenset[int]
    # `{owner team id: project ids}`, the other teams' projects open from this one.
    shared: dict[str, list[int]]

    @property
    def shared_ids(self) -> set[int]:
        return {pid for ids in self.shared.values() for pid in ids}

    @property
    def project_ids(self) -> set[int]:
        return set(self.own) | self.shared_ids

    def rows(self, prefix: str = "") -> Q:
        """The rows to read: the team's own, and those a shared project's own team holds for it.
        The team half only: the caller says which projects, and who may read a row. `prefix`
        reaches `team_id` and `project_id` from another model (`"task__"`)."""
        condition = Q(**{f"{prefix}team_id": self.team_id})
        for owner_team_id, ids in self.shared.items():
            condition |= Q(**{f"{prefix}team_id": owner_team_id, f"{prefix}project_id__in": ids})
        return condition

    def holds(self, team_id: Any, project_id: int | None) -> bool:
        """Is this row (its team, its project) among `rows`?"""
        team = str(team_id or "")
        return team == self.team_id or project_id in self.shared.get(team, ())

    def ancestor_rule(self, project_ids):
        """`ancestor_rule.rule_for_projects`, each project read as its own team's."""
        from origin.search_engine.agent.tools import ancestor_rule  # noqa: PLC0415

        return ancestor_rule.rule_for_projects(project_ids, self.team_id, shared=self.shared)


def shared_with_caller(ctx: ToolContext) -> dict[str, list[int]]:
    """`{owner team id: project ids}` of the other teams' projects a read may answer for."""
    if ctx.own_team_only:
        return {}
    return shared_projects_open_from(ctx.user_id, ctx.team_id)


def open_from_here(ctx: ToolContext, team_id: Any, project_id: int | None) -> bool:
    """Is a row of this team and project one the caller reads from the team of the call? No query
    for the team's own."""
    if str(team_id or "") == ctx.team_id:
        return True
    return project_id in shared_with_caller(ctx).get(str(team_id or ""), ())


def read_reach(ctx: ToolContext, *, with_deleted: bool = False) -> Reach:
    """The caller's `Reach`. `with_deleted` as in `member_or_owned_projects`, for the team's own
    projects; a deleted shared project is never among them."""
    return Reach(
        ctx.team_id,
        frozenset(member_or_owned_project_ids(ctx, with_deleted=with_deleted)),
        shared_with_caller(ctx),
    )


def end_is_outside(other: Any, project_ids: Any, access: Any) -> bool:
    """Is the other end of a dependency edge one the answer counts and does not name? An end in a
    project: one outside `project_ids`. An end with no project: one the caller may not open
    (`access`, a `LabelAccess`: its assignee or reporter, in the team of the call)."""
    if other.project_id:
        return other.project_id not in project_ids
    return not access.task_readable(other)


def readable_projects(reach: Reach) -> QuerySet[ProjectMaster]:
    """The live projects of `reach`."""
    return ProjectMaster.objects.filter(project_id__in=reach.project_ids, is_deleted=False)
