"""Creating one task: what every way of making one does the same (MIP-4104).

Three callers: the app's `POST /task/`, the `create_task` tool (in-app agent and MCP) and the public
API. Each reads its own input and answers in its own words; the steps they share are here, in the
order every caller takes them:

    permit = permit_create(project, user_id)     # on the project, not archived, not View only
    permit.check_limit()                         # the person's monthly number of tasks
    place = place_task(...)                      # milestone, parent and sprint, which agree
    task = create_task(permit, fields, ...)      # the row, its people, the counters, the chat card

`create_task` takes the permit rather than a project, so a task cannot be made without the first
step. The steps are apart because a caller judges its own input between them, and which of two
problems a person hears about first is part of its answer.

Not here: `create_task_plan` and the file import, which make many tasks in one go and announce them
in their own way, and a milestone's backing task (`milestone_service`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from origin.models.project.prj_models import ProjectMaster
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.search_engine.quota import TASK_CREATE_KEY, increment_usage
from origin.services.archive import project_read_only_response, refusal_text
from origin.services.milestone_service import ensure_backing_task
from origin.services.task_cache import invalidate_project_tasks_cache
from origin.services.task_card_post import post_task_created_card
from origin.services.task_collaborators import sync_task_collaborators
from origin.services.task_reparent import normalize_task_id, parent_implied_milestone
from origin.views.utils.quota_guards import check_monthly_creation_quota
from origin.views.utils.scope_guards import is_project_member

NOT_ON_PROJECT = "not_on_project"
READ_ONLY = "read_only"
LIMIT = "limit"

# Every spelling of "no parent" a client sends.
_NO_TASK = (None, "", "null")


class CreateRefused(Exception):
    """The person may not make this task. `reason` is one of the constants above; `response` is the
    answer a REST caller gives, `str()` its sentence for one that has none."""

    def __init__(self, reason: str, response: Response):
        super().__init__(refusal_text(response))
        self.reason = reason
        self.response = response


@dataclass(frozen=True)
class CreatePermit:
    """`user_id` may make tasks in `project`. Made by `permit_create`."""

    project: ProjectMaster
    user_id: str

    def check_limit(self) -> None:
        """Refuse when the person has made this month's number of tasks."""
        if refusal := check_monthly_creation_quota(self.user_id, TASK_CREATE_KEY, "task_create"):
            raise CreateRefused(LIMIT, refusal)


def own_draft(draft_task_id, user_id):
    """The create form's draft row `draft_task_id` names, when it is this person's own: a queryset
    of that one row, or of none."""
    if not str(draft_task_id).isdecimal():
        return TaskMaster.objects.none()
    return TaskMaster.objects.filter(
        task_id=int(draft_task_id), reporter_id=user_id, is_init_task=True, is_deleted=False
    )


def unused_draft(draft_task_id, user_id):
    """`own_draft`, when it is of this month and nothing was made of it yet.

    The form saves the draft before the person says what to make, and it counted then
    (`create_task`). A milestone made from the form takes that count over (MIP-4131) and marks the
    draft `is_milestone`, a flag no save can change, so one draft pays once. The row is not
    deleted. An older draft counted in an older month, so it pays for nothing."""
    return own_draft(draft_task_id, user_id).filter(
        is_milestone=False,
        ts_created_at__gte=timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0),
    )


def permit_create(
    project: ProjectMaster | None, user_id, *, member_ids: set[str] | None = None
) -> CreatePermit:
    """The permit, or `CreateRefused`. `project` is a live project, None when there is none.

    Membership is judged first, so a stranger is not told that a project is archived. `member_ids`
    is for a caller that has read the project's people already."""
    if project is None:
        on_it = False
    elif member_ids is not None:
        on_it = str(user_id) in member_ids
    else:
        on_it = is_project_member(project.project_id, user_id, live_only=True)
    if not on_it:
        # 404 rather than 403: project ids are sequential integers.
        raise CreateRefused(
            NOT_ON_PROJECT,
            Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND),
        )
    if refusal := project_read_only_response(project, user_id):
        raise CreateRefused(READ_ONLY, refusal)
    return CreatePermit(project=project, user_id=str(user_id))


@dataclass(frozen=True)
class TaskPlace:
    """Where a new task sits. The three agree: a task under a milestone's row, or under a task of
    that milestone, is in the milestone and in its sprint. `milestone` is the row of `milestone_id`."""

    milestone_id: Any = None
    parent_task_id: Any = None
    sprint_id: Any = None
    milestone: MilestoneMaster | None = None

    def fields(self) -> dict[str, Any]:
        """For `TaskMaster(...)`: only what is set."""
        out: dict[str, Any] = {}
        if self.milestone is not None:
            out["milestone"] = self.milestone
        if self.parent_task_id is not None:
            out["parent_task_id"] = self.parent_task_id
        if self.sprint_id is not None:
            out["sprint_id"] = self.sprint_id
        return out


def place_in_milestone(milestone: MilestoneMaster) -> TaskPlace:
    """Directly in a loaded milestone: under its backing task (made here if it has none, so the
    table nests the task beneath the milestone), in its sprint."""
    return TaskPlace(
        milestone_id=milestone.milestone_id,
        parent_task_id=ensure_backing_task(milestone).task_id,
        sprint_id=milestone.sprint_id,
        milestone=milestone,
    )


def place_task(*, milestone_id=None, parent_task_id=None, sprint_id=None) -> TaskPlace:
    """The place a request names, by ids the caller has checked. Values may be as a client sent
    them; one that decides nothing is handed back untouched, for the caller's own validation.

    - A parent decides: the task is in the milestone its parent is (or backs), in no other
      (MIP-1168), and a milestone the request named against that loses.
    - A milestone without a parent: the task hangs off the milestone's backing task, if it has one.
    - `sprint_id` counts only outside a milestone. A task has no sprint of its own there."""
    under_a_task = parent_task_id not in _NO_TASK
    if under_a_task:
        found, implied = parent_implied_milestone(normalize_task_id(parent_task_id))
        if found and implied != normalize_task_id(milestone_id):
            if milestone_id and implied is None:
                # Named a milestone, but the parent is in none: neither is the task.
                sprint_id = None
            milestone_id = implied
    if not milestone_id:
        return TaskPlace(None, parent_task_id, sprint_id)
    milestone = MilestoneMaster.objects.filter(milestone_id=milestone_id).first()
    if milestone is None or milestone.is_deleted:
        return TaskPlace(milestone_id, parent_task_id, None, milestone)
    if not under_a_task and milestone.task_id is not None:
        parent_task_id = milestone.task_id
    return TaskPlace(milestone_id, parent_task_id, milestone.sprint_id, milestone)


def create_task(
    permit: CreatePermit,
    fields: dict[str, Any],
    *,
    collaborator_ids=None,
    claim=None,
    tell_mentioned: bool = False,
    self_assign: bool = False,
) -> TaskMaster:
    """Make the task in the permit's project and do what follows every create.

    `fields` are `TaskMaster` values, the place included; the project and team are the permit's.
    `collaborator_ids` are people the caller has checked (None: none). Every task made here adds one
    to the person's monthly number. `claim` (`create_correlation.Claim`) is written with the task,
    in one transaction, and may raise to undo it. `tell_mentioned` tells the people an `@` in the body
    names, for a caller whose client does not. `self_assign` gives the person an Inbox line for a
    task assigned to themselves, which they did not see being made.

    The chat card is what tells the assignee. The create form's scaffold row gets none: its card
    comes when the form's PUT finishes the task. Only the row and its people can fail the call."""
    project = permit.project
    values = {**fields, "project": project, "team_id": project.team_id}
    if claim is None:
        # Together: a caller that hears of a failure has no task, and may try again.
        with transaction.atomic():
            task = _write(values, collaborator_ids)
    else:
        with claim.atomic():
            claim.take()
            task = _write(values, collaborator_ids)
            claim.done(task.task_id, task.team_id)
    increment_usage(permit.user_id, TASK_CREATE_KEY)
    # The save dropped the project's cached list; again now that the collaborators are on the task.
    invalidate_project_tasks_cache(project.team_id, project.project_id)
    if tell_mentioned:
        from origin.search_engine.agent.tools.body_mentions import notify_task_body_mentions

        notify_task_body_mentions(task, actor_id=permit.user_id)
    if not task.is_init_task:
        post_task_created_card(task, actor_id=permit.user_id, self_assign=self_assign)
    return task


def _write(values: dict[str, Any], collaborator_ids) -> TaskMaster:
    task = TaskMaster.objects.create(**values)
    # A many-to-many: it needs the row. None leaves the (empty) set alone.
    sync_task_collaborators(task, collaborator_ids)
    return task
