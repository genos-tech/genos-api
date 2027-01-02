"""The plain project a new person writes their first task in (MIP-4355).

The first steps' "Write your first task or note" opens the new-task form, and a task needs a
project. A new workspace holds only the sample projects Genos made, so one plain project is made
when the person presses it, and only when they have none. It is private: the person's own, until
they add someone.

"Of their own" is the rule `list_projects` uses on MCP (MIP-4267): a project of this team they are
in that is neither sample data (known by its markers alone) nor archived. It is found that way
every time, so no column marks it and a renamed or older project counts too.

Pressing twice, or in two tabs, never makes two: the search and the creation run in one
transaction that first locks the person's own user row, so the second request finds what the first
made.
"""

from __future__ import annotations

import secrets

from django.db import transaction

from origin.models.common.sample_data_models import SampleDataMarker
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import sample_data
from origin.services.project_manage import NAME_MAX, ProjectRefused, create_project

FALLBACK_NAME = "My work"
# A name may be taken by a project of somebody else in the team: a number is tried first, and a
# random ending is the last resort.
NUMBERED_TRIES = 5


def clean_name(raw) -> str:
    """The name asked for, tidied: one line, printable, short enough to leave room for an ending."""
    text = " ".join(raw.split()) if isinstance(raw, str) else ""
    text = "".join(ch for ch in text if ch.isprintable())[: NAME_MAX - 6].strip()
    return text or FALLBACK_NAME


def own_project(user, team_id) -> ProjectMaster | None:
    """The first plain project the person is in: their own before a colleague's, oldest first."""
    sample_ids = set(
        SampleDataMarker.objects.filter(
            team_id=team_id, object_type=sample_data.PROJECT
        ).values_list("object_id", flat=True)
    )
    joined = [
        row.project
        for row in ProjectMembers.objects.filter(
            team_id=team_id,
            attendee=user,
            project__is_deleted=False,
            project__archived_at__isnull=True,
        )
        .select_related("project")
        .order_by("project_id")
    ]
    plain = [project for project in joined if str(project.project_id) not in sample_ids]
    plain.sort(key=lambda project: str(project.owner_id) != str(user.pk))
    return plain[0] if plain else None


def ensure_own_project(user, team_id, name, *, request=None) -> tuple[ProjectMaster, bool]:
    """`(project, made)`: the person's plain project, made now when they had none. The caller has
    checked that they are a member of `team_id`."""
    base = clean_name(name)
    with transaction.atomic():
        CustomUser.objects.select_for_update().get(pk=user.pk)
        if found := own_project(user, team_id):
            return found, False
        team = TeamMaster.objects.get(team_id=team_id)
        candidates = [base] + [f"{base} {n}" for n in range(2, NUMBERED_TRIES + 1)]
        candidates.append(f"{base} {secrets.token_hex(2)}")
        for candidate in candidates[:-1]:
            try:
                return create_project(
                    team=team, owner=user, name=candidate, is_private=True, request=request
                ), True
            except ProjectRefused as refused:
                if refused.status != 409:
                    raise
        return create_project(
            team=team, owner=user, name=candidates[-1], is_private=True, request=request
        ), True
