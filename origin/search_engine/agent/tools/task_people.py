"""People on a task, for the agent tools (MIP-878).

A collaborator, and a person named in a `member` custom field, are put on a
task by someone with no picker in front of them: they give a user id. The UI's
pickers offer the team's members (and the create path drops anyone else, in
`people_allowed_on`), so the tools accept the same people and say so when they
refuse one. A collaborator has to be someone who can open the task (a member of
its project, or its assignee or reporter: `may_collaborate`, MIP-1567), because
they are told about it; the REST PUT refuses a new one the same way, but the tools
say so in words, because over MCP a silently dropped id reads as success.
"""

from __future__ import annotations

import uuid
from typing import Any, Iterable

from apis.request_id import log_failure
from origin.models.common.user_models import CustomUser
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.services.milestone_service import AssigneeSplit, assignee_note
from origin.services.task_collaborators import may_collaborate, may_name_person
from origin.views.utils.scope_guards import is_project_member


def person_id(raw: Any, project: Any, where: str, *, readers: Any = None) -> str:
    """The canonical id of a person who may be put on a task in `project`: a
    member of its team or of the project itself (`may_name_person`), who exists
    and has not deleted their account.

    With `readers` (a collection of ids, possibly empty) the person is a
    COLLABORATOR instead: a member of the project, or one of `readers` (the task's
    assignee and reporter), because they have to be able to open the task."""
    if project is None:
        raise ToolError(f"{where}: the task is in no project, so nobody can be put on it.")
    try:
        uid = str(uuid.UUID(str(raw).strip()))
    except (ValueError, AttributeError):
        raise ToolError(
            f"{where}: {raw!r} is not a user id. Use get_team_members or "
            "list_project_members to find one."
        )
    user = CustomUser.objects.filter(id=uid).first()
    if readers is not None:
        # One answer for an unknown, a deleted and an outside user: whether an id exists is not
        # for the caller to learn.
        if user is None or user.is_deleted or not may_collaborate(project, uid, readers):
            raise ToolError(
                f"{where}: user {uid} is not a member of this project, so they could not "
                "open the task. Add them to the project first, or use list_project_members "
                "to find a valid user id."
            )
        return uid
    if user is None or user.is_deleted or not may_name_person(project, uid):
        raise ToolError(
            f"{where}: user {uid} is not a member of this team or project. Use "
            "get_team_members or list_project_members to find valid user ids."
        )
    return uid


def several_assignees_result(
    project: Any, split: AssigneeSplit | None, ctx: ToolContext
) -> dict[str, Any]:
    """The keys a tool's reply adds when several people were sent as a milestone's assignees
    (MIP-4385): the first is the assignee, and the reply says what became of the others.
    Empty when at most one person was sent."""
    note = assignee_note(project, split, viewer_id=ctx.user_id)
    if note is None:
        return {}
    return {
        "assignee_note": note["message"],
        "added_as_collaborator_ids": note["addedAsCollaboratorIds"],
        "left_off_ids": note["leftOffIds"],
    }


def not_in_project_hint(
    project: Any, assignee_ids: Iterable[Any], ctx: ToolContext
) -> dict[str, Any] | None:
    """For an AI app that assigned somebody who is not in `project` (MIP-4177): say so, and that
    they can be added. A suggestion after the write, never a refusal. The app asks its person
    first in the web and on the phone, so the model is told to ask too.

    MCP only, and no name from the workspace in the text: the reply already carries the people,
    and this sentence is an instruction to a model."""
    if ctx.surface != "mcp" or project is None:
        return None
    try:
        outside = [
            uid
            for uid in dict.fromkeys(str(raw) for raw in assignee_ids if raw)
            if not is_project_member(project.project_id, uid)
        ]
        if not outside:
            return None
        how = (
            "Ask the person whether to add them: `manage_project_members` with action 'add'."
            if is_project_member(project.project_id, ctx.user_id)
            else "Only a member of the project can add them."
        )
    except Exception as e:  # noqa: BLE001 - the write happened; the hint is best effort
        log_failure("not_in_project hint failed", e)
        return None
    return {
        "kind": "not_in_project",
        "message": (
            "Assigned, but not in the project: the people in `user_ids`. They can open what is "
            f"assigned to them and not the rest of the project. {how}"
        ),
        "project_id": project.project_id,
        "user_ids": outside,
        "candidates": [],
    }


def plan_collaborators(
    raw: Any,
    project: Any,
    current_ids: set[str],
    *,
    where: str = "`collaborators`",
    readers: Any = (),
) -> list[str]:
    """The task's whole new collaborator list, as canonical user ids, or a
    ToolError naming the first id that can't be used. `[]` clears.

    The list REPLACES the current one, as the UI's picker does. Someone who is
    already a collaborator is kept without being checked again: they may have left
    the team since, and refusing them would make it impossible to keep the others
    or to remove them. Anyone new has to be someone who can open the task: a member of its
    project, or one of `readers` (its assignee and reporter).
    """
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ToolError(f"{where} must be a list of user ids (got {raw!r}). Use [] to clear.")
    ids: list[str] = []
    for item in raw:
        try:
            uid = str(uuid.UUID(item.strip()))
        except ValueError:
            raise ToolError(
                f"{where}: {item!r} is not a user id. Use get_team_members or "
                "list_project_members to find one."
            )
        if uid not in ids:
            ids.append(uid)
    for uid in ids:
        if uid not in current_ids:
            person_id(uid, project, where, readers=readers)
    return ids


def canonical_user_id(raw: Any, where: str) -> str:
    """`raw` as a canonical user id, or a ToolError that says what to send instead.

    For a person a model named by something that is not an id (`reporter_id: "alice"`): the
    lookups behind `assign_task`'s rule take a UUID, and what they do with anything else is
    not an answer a model can act on (MIP-1561)."""
    try:
        return str(uuid.UUID(str(raw).strip()))
    except (ValueError, AttributeError):
        raise ToolError(
            f"{where}: {raw!r} is not a user id. Use get_team_members or "
            "list_project_members to find one, or get_current_user for yourself."
        )
