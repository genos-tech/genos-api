"""`list_projects` on MCP says when the person has no project of their own (MIP-4267).

A new workspace holds only the sample projects Genos made, or none. Asked to plan something, an AI
app would not file it in a sample, must not create a project without asking, and so saved nothing:
the person's first job ended in a question and no record. A personal note needs no project, so the
answer says to save the work there first and to offer a project afterwards.

A suggestion, never a refusal, and only while the person reaches no project of their own: once they
have one the answer is what it was. An archived project is not one to file new work in, and another
team's shared project is not theirs. An `augment`, so the in-app agent, which
shares the registry tool, sees none of it. Sample data is known by its markers alone
(`services/sample_data`), never by a project's name.
"""

from __future__ import annotations

from typing import Any

from origin.models.common.sample_data_models import SampleDataMarker
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.project_scope import read_reach, readable_projects
from origin.services import sample_data

KIND = "no_project_of_their_own"

ONLY_SAMPLES = (
    "The person has no project of their own yet: the sample projects here are made-up data that "
    "Genos made. Do not file their work in one, unless they say they use it."
)
NO_PROJECT = "The person has no project of their own yet."
WHAT_TO_DO = (
    " Their work is still recorded, without asking: when they give you work worth keeping (a plan, "
    'research, a change), save it before you answer as a personal note (`create_note`, `note_type` "personal"), '
    "which needs no project. Do not create a project. After the answer, offer it: when they have "
    "made a project in Genos (Tasks > New Project), you turn the note into tasks."
)


def with_own_project_hint(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    """Add the suggestion, or return `payload` as it is. Their whole reach is read, not the listed
    rows: a `name_filter` that matches nothing says nothing about their projects."""
    sample_ids = set(
        SampleDataMarker.objects.filter(
            team_id=ctx.team_id, object_type=sample_data.PROJECT
        ).values_list("object_id", flat=True)
    )
    reached = list(
        readable_projects(read_reach(ctx)).values_list("project_id", "team_id", "archived_at")
    )
    if any(
        str(project_id) not in sample_ids and str(team_id) == ctx.team_id and archived is None
        for project_id, team_id, archived in reached
    ):
        return payload
    has_samples = any(str(project_id) in sample_ids for project_id, _, _ in reached)
    why = ONLY_SAMPLES if has_samples else NO_PROJECT
    return {**payload, "suggestions": [{"kind": KIND, "message": why + WHAT_TO_DO}]}
