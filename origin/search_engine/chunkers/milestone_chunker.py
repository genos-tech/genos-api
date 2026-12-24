"""Milestone chunker.

One chunk per milestone holding its title + description, so milestones
are searchable by title and body — mirroring the task chunker.

A milestone is conceptually a task with `is_milestone=True`; the backing
`TaskMaster` row (`MilestoneMaster.task`) owns its body/comments. We
surface that backing `task_id` on the chunk so a Spotlight result can
deep-link to the milestone via the same
`/workspace/tasks/project/<project>/task/<task>` view the rest of the app
already uses to open milestones — no new route needed.

ACL = project members of the milestone's project, plus its multi-
assignees (`MilestoneAssignees`) and its reporter, so a user can find
milestones they're on even outside project membership (same rule as the
task chunker's assignee/reporter widening).

Skipped: `is_deleted=True` rows, and milestones with no team or no
title/description text to index.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Iterator, Optional

from django.db.models import Q

from origin.models.project.prj_models import ProjectMembers
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.search_engine.acl_dirty import DirtyScopes
from origin.search_engine.agent.acl import active_project_owners
from origin.search_engine.agent.tools.template_prompts import without_untouched_prompts
from origin.search_engine.chunkers.base import (
    Chunk,
    EntityChunks,
    iso,
    make_snippet,
    typed_display_id,
)
from origin.search_engine.text_extraction import extract_text
from origin.services.member_removal import active_team_member_ids


def iter_milestone_chunks(
    since: Optional[datetime] = None,
    dirty: Optional[DirtyScopes] = None,
    team_id: Optional[str] = None,
) -> Iterator[EntityChunks]:
    """Yield one EntityChunks (single chunk) per milestone.

    With `since`, also every milestone in a project whose membership
    changed (`dirty`): the project members are its ACL.
    """
    qs = MilestoneMaster.objects.filter(is_deleted=False).select_related(
        "team", "project", "task__project"
    )
    if team_id is not None:
        qs = qs.filter(team_id=team_id)
    if since is not None:
        window = Q(ts_updated_at__gte=since)
        if dirty and dirty.project_ids:
            window |= Q(project_id__in=dirty.project_ids)
        qs = qs.filter(window)
    milestones = list(qs)
    if not milestones:
        return

    # Pre-load project-member ACLs.
    project_ids = {m.project_id for m in milestones if m.project_id}
    members_by_project: dict[int, list[str]] = defaultdict(list)
    for row in ProjectMembers.objects.filter(project_id__in=project_ids).values(
        "project_id", "attendee_id"
    ):
        if row["attendee_id"] is not None:
            members_by_project[row["project_id"]].append(str(row["attendee_id"]))

    # The project's owner reads its milestones with no member row of their own, while they are
    # on the team (MIP-1591).
    owner_by_project = active_project_owners(project_ids)

    # Pre-load multi-assignees per milestone.
    milestone_ids = [m.milestone_id for m in milestones]
    assignees_by_ms: dict[int, list[str]] = defaultdict(list)
    for row in MilestoneAssignees.objects.filter(milestone_id__in=milestone_ids).values(
        "milestone_id", "user_id"
    ):
        if row["user_id"] is not None:
            assignees_by_ms[row["milestone_id"]].append(str(row["user_id"]))

    # The assignees and the reporter read it like a task's holders: outside the project only
    # while they are on the team (the project's, else the milestone's own), as `task_chunker`
    # does for a task. One lookup per team.
    holders_by_team: dict[str, set[str]] = defaultdict(set)
    for m in milestones:
        team = (m.project and m.project.team_id) or m.team_id
        if not team:
            continue
        holders_by_team[str(team)].update(assignees_by_ms.get(m.milestone_id, []))
        if m.reporter_id:
            holders_by_team[str(team)].add(str(m.reporter_id))
    still_on_team: dict[str, set[str]] = {
        t: active_team_member_ids(t, ids) for t, ids in holders_by_team.items()
    }

    for m in milestones:
        if not m.team_id:
            continue
        team_id = str(m.team_id)
        project_id = str(m.project_id) if m.project_id else None

        acl = set(members_by_project.get(m.project_id, [])) if m.project_id else set()
        if m.project_id in owner_by_project:
            acl.add(owner_by_project[m.project_id])
        holders = set(assignees_by_ms.get(m.milestone_id, []))
        if m.reporter_id:
            holders.add(str(m.reporter_id))
        holder_team = str((m.project and m.project.team_id) or m.team_id)
        acl.update(holders & still_on_team.get(holder_team, set()))

        title_clean = (m.title or "").strip()
        # Untouched template prompts are not content (MIP-799).
        body_text = extract_text(without_untouched_prompts(m.description))
        search_text = "\n".join(p for p in [title_clean, body_text] if p).strip()
        # Nothing to index (no title and no body).
        if not search_text:
            continue

        entity_id = f"milestone:{m.milestone_id}"
        chunk = Chunk(
            chunk_id=f"milestone:{m.milestone_id}:title_content",
            entity_type="milestone",
            entity_id=entity_id,
            chunk_type="milestone_title_content",
            team_id=team_id,
            acl_user_ids=sorted(acl),
            title=m.title or f"Milestone {m.milestone_id}",
            search_text=search_text,
            snippet_text=make_snippet(search_text),
            project_id=project_id,
            # Mirrors the task chunker's `task_status` overlay so a
            # milestone row can render the same status chip a task row
            # does. `MilestoneMaster.status` is the milestone's own
            # status field (defaulted "Open"), not the backing task's.
            # Already in the v2 mappings as a keyword, so no mapping
            # change — but existing milestone docs stay bare until they
            # are reingested (`iter_milestone_chunks` is incremental on
            # `ts_updated_at`), and readers must treat it as optional.
            task_status=m.status or None,
            # Backing task — lets Spotlight open the milestone via the
            # existing task deep-link. None for legacy milestones whose
            # backing task hasn't been auto-created yet.
            task_id=str(m.task_id) if m.task_id else None,
            task_display_id=typed_display_id(m.task) if m.task_id else None,
            created_at=iso(m.ts_created_at),
            updated_at=iso(m.ts_updated_at),
        )
        yield EntityChunks(entity_type="milestone", entity_id=entity_id, chunks=[chunk])
