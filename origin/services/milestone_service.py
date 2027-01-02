"""Milestone domain helpers shared by the REST views and agent tools.

Extracted from `origin/views/task/milestone_views.py` so the agent's
composite write tools (`create_task_plan`) can create milestones with
the exact same backing-task invariants the UI path enforces, without
importing a DRF view. The view keeps thin aliases to these functions,
so its behavior (and the PATCH/mention paths that call the sync
helpers) is unchanged.

The invariant these helpers guard: **a milestone is a task.** Every
`MilestoneMaster` owns a backing `TaskMaster` row (`is_milestone=True`);
the project task table renders that row, sub-tasks nest under it via
`parent_task_id`, and its assignee is mirrored onto the row's
`assignee` column. Creating or mutating a milestone outside
these helpers risks drifting the two representations apart.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime

from origin.models.common.user_models import CustomUser
from origin.models.task.automation_models import AutomationTrigger
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.services.task_collaborators import collaborator_ids, sync_task_collaborators
from origin.views.utils.scope_guards import is_project_member, is_team_member, task_reader_ids


def parse_iso_date(value):
    """Coerce ISO-string / date / datetime / None into `date` or `None`.

    Django's `DateField` normally accepts ISO strings on save, but the
    in-memory instance returned from `objects.create(...)` keeps whatever
    Python value was passed in. That's fine for the database round-trip
    but trips serializers that call `.isoformat()`. Parse on the way in
    so the in-memory value is always a `date`.
    """

    if value in (None, "", "null"):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)).date()
    except ValueError:
        return None


def ensure_backing_task(milestone: MilestoneMaster) -> TaskMaster:
    """Return the milestone's backing TaskMaster row, creating it if needed.

    A milestone is conceptually a task with `is_milestone=True`. We keep
    metadata (sprint linkage, assignee, etc.) on `MilestoneMaster`
    but reuse all task plumbing (comments, notes, attachments, body,
    sub-tasks via `parent_task_id`) by giving each milestone a backing
    TaskMaster row. Legacy milestones get one created on first access.
    """

    if milestone.task_id is not None:
        # Defensive: keep is_milestone in sync if a backing task exists
        # but somehow lost the flag (data drift / hand edits).
        if not milestone.task.is_milestone:
            milestone.task.is_milestone = True
            milestone.task.save(update_fields=["is_milestone", "ts_updated_at"])
        return milestone.task

    backing = TaskMaster.objects.create(
        team=milestone.team,
        project=milestone.project,
        sprint=milestone.sprint,
        milestone=milestone,
        title=milestone.title or "Untitled milestone",
        content=milestone.description,
        status=milestone.status or "Open",
        custom_status_id=milestone.custom_status_id,
        status_code=milestone.status_code,
        priority=milestone.priority,
        priority_code=milestone.priority_code,
        effort_level=milestone.effort_level,
        effort_level_code=milestone.effort_level_code,
        start_date=milestone.start_date,
        due_date=milestone.due_date,
        tags=milestone.tags,
        links=milestone.links,
        reporter_id=milestone.reporter_id,
        assignee_id=milestone.reporter_id,
        is_milestone=True,
        is_init_task=False,
    )
    milestone.task = backing
    milestone.save(update_fields=["task", "ts_updated_at"])
    return backing


def sync_backing_task(milestone: MilestoneMaster) -> None:
    """Mirror milestone fields onto the backing task so the table view
    (which renders the backing task row) stays in sync with the
    milestone's authoritative values."""

    backing = ensure_backing_task(milestone)
    backing.title = milestone.title or backing.title
    backing.content = milestone.description
    backing.status = milestone.status or backing.status
    backing.custom_status_id = milestone.custom_status_id
    backing.status_code = milestone.status_code
    backing.priority = milestone.priority
    backing.priority_code = milestone.priority_code
    backing.effort_level = milestone.effort_level
    backing.effort_level_code = milestone.effort_level_code
    backing.start_date = milestone.start_date
    backing.due_date = milestone.due_date
    backing.tags = milestone.tags
    # Mirror the milestone's external links onto the backing task so
    # callers that read the task row directly (table view, sprint
    # board, dashboards) stay consistent with the milestone preview.
    backing.links = milestone.links
    backing.sprint = milestone.sprint
    backing.milestone = milestone
    backing.is_milestone = True
    backing.is_deleted = milestone.is_deleted
    # Reporter mirrors the milestone's reporter so the table row's
    # reporter chip stays consistent with the milestone preview.
    if milestone.reporter_id is not None:
        backing.reporter_id = milestone.reporter_id
    # The row shows the milestone's assignee (a milestone has at most one), and
    # its reporter when nobody is assigned.
    assignee_id = (
        MilestoneAssignees.objects.filter(milestone=milestone)
        .values_list("user_id", flat=True)
        .first()
    )
    backing.assignee_id = assignee_id or milestone.reporter_id
    backing.save()


# --------------------------------------------------------------------------
# One assignee (MIP-4385)
#
# A milestone has at most one assignee; more people are its Collaborators, who
# live on its backing task row. A caller that still sends several (an older app,
# an AI app) is not refused: the FIRST is the assignee, the others become
# Collaborators, and whoever may not be one is left off and named. Every write
# of `MilestoneAssignees` goes through `sync_milestone_assignees`, and the
# database allows one row per milestone.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AssigneeSplit:
    """What became of the people a caller named as a milestone's assignees."""

    assignee_id: str | None = None
    #: The others who are now (or already were) Collaborators, in the order sent.
    collaborator_ids: list[str] = field(default_factory=list)
    #: The others who may not be Collaborators, as sent: nothing was done with them.
    left_off_ids: list[str] = field(default_factory=list)

    @property
    def had_extras(self) -> bool:
        return bool(self.collaborator_ids or self.left_off_ids)


def _user_id(raw) -> str | None:
    """`raw` as a canonical user id, or None when it isn't one."""
    try:
        return str(uuid.UUID(str(raw).strip()))
    except (ValueError, AttributeError, TypeError):
        return None


def ordered_people(raw_ids) -> list[str]:
    """The people named, in the caller's order, without blanks or repeats: canonical ids,
    and anything that is not an id as it was sent."""
    people: list[str] = []
    for raw in raw_ids or ():
        if raw in (None, ""):
            continue
        person = _user_id(raw) or str(raw)
        if person not in people:
            people.append(person)
    return people


def split_assignees(project, raw_ids, *, reporter_id, already=()) -> AssigneeSplit:
    """Who of `raw_ids` is the assignee, who becomes a Collaborator and who is left off.

    The first is the assignee (the caller has checked they may be one); a second person is
    never moved into that place, as they have not been checked for it. The others become Collaborators only if they could be added as one by hand: they can open
    the task (a member of `project`, or its reporter while on the team), and their account
    is not deleted. `already` is who collaborates now: they stay, whoever they are.
    """
    people = ordered_people(raw_ids)
    known = dict(
        CustomUser.objects.filter(id__in=[p for p in people if _user_id(p)]).values_list(
            "id", "is_deleted"
        )
    )
    known = {str(pk): deleted for pk, deleted in known.items()}
    assignee = people[0] if people and people[0] in known else None
    others = [p for p in people if p != assignee]
    if not others:
        return AssigneeSplit(assignee_id=assignee)
    already = {str(pk) for pk in already}
    candidates = [p for p in others if known.get(p) is False]
    # The rule a conversion from milestone to task has always applied (MIP-1567): a
    # Collaborator who cannot open the task is told about it for nothing.
    readers = task_reader_ids(
        project.project_id, assignee, reporter_id, candidates, team_id=project.team_id
    )
    allowed = (set(candidates) & readers) | already
    return AssigneeSplit(
        assignee_id=assignee,
        collaborator_ids=[p for p in others if p in allowed],
        left_off_ids=[p for p in others if p not in allowed],
    )


def sync_milestone_assignees(
    milestone: MilestoneMaster,
    assignee_ids,
    *,
    capture: bool = True,
    before_collaborators: Callable[[], None] | None = None,
    report: dict | None = None,
    moving: bool = False,
) -> list[str]:
    """Make the first of `assignee_ids` the milestone's assignee (`[]` clears it), and the
    others its Collaborators (`split_assignees`). The assignee is never also a Collaborator.

    Returns the ids of the people it ADDED as assignee (as strings; none or one), so a caller
    that is changing an existing milestone can tell them
    (`task_assignment_notice.notify_milestone_assigned`, MIP-1464). The creating caller
    ignores it: the milestone's card already `@`-mentions its assignee.

    `before_collaborators` runs once the assignee is written, before the others are added: a
    save that also REPLACES the Collaborator list writes it there, so the others are added on
    top of it and the new assignee is kept off it. `report["assignees"]` is set to the
    `AssigneeSplit`, for the reply to say what became of several people.

    `moving`: the same save takes the milestone to another project (`milestone.project` is
    already it), so someone who collaborates now is judged again: the move drops whoever cannot
    open the task there, and the reply must not call them a Collaborator.

    `capture=False` (creation) says this is no change an automation rule reacts to."""
    current = [
        str(pk)
        for pk in MilestoneAssignees.objects.filter(milestone=milestone).values_list(
            "user_id", flat=True
        )
    ]
    people = ordered_people(assignee_ids)
    split = split_assignees(
        milestone.project,
        people,
        reporter_id=milestone.reporter_id,
        already=collaborator_ids(milestone.task_id) if len(people) > 1 and not moving else (),
    )
    wanted = split.assignee_id
    removed = [uid for uid in current if uid != wanted]
    added = [wanted] if wanted and wanted not in current else []

    # Taken off first: the database allows one row per milestone.
    if removed:
        MilestoneAssignees.objects.filter(milestone=milestone, user_id__in=removed).delete()
    if added:
        MilestoneAssignees.objects.bulk_create(
            [MilestoneAssignees(milestone=milestone, team=milestone.team, user_id=wanted)]
        )

    if before_collaborators is not None:
        before_collaborators()

    if wanted or split.collaborator_ids:
        backing = ensure_backing_task(milestone)
        held = collaborator_ids(backing.task_id)
        target = (held | set(split.collaborator_ids)) - {wanted}
        if target != held:
            sync_task_collaborators(backing, sorted(target))
    if report is not None:
        report["assignees"] = split

    if added or removed:
        # `bulk_create` fires no `post_save`, so the signal that keeps the chat card current
        # never sees an added assignee (MIP-1460): say so here.
        from origin.services.task_card_post import schedule_refresh  # noqa: PLC0415

        schedule_refresh(milestone_id=milestone.milestone_id)
        if capture:
            offer_assignee_change(milestone, added)
    return added


def assignee_split_message(split: AssigneeSplit, *, names: dict | None = None) -> str:
    """One sentence for the reply when several people were sent. `names` maps ids to the
    names the caller may see; anyone not in it is named by id."""

    def listed(ids):
        return ", ".join((names or {}).get(i) or i for i in ids)

    parts = ["A milestone has one assignee: the first person sent."]
    if split.collaborator_ids:
        parts.append(f"The others are Collaborators: {listed(split.collaborator_ids)}.")
    if split.left_off_ids:
        parts.append(
            f"Left off: {listed(split.left_off_ids)} (only a member of the project can be a "
            "Collaborator; add them to the project first)."
        )
    return " ".join(parts)


def assignee_split_names(project, split: AssigneeSplit, *, viewer_id) -> dict[str, str]:
    """Usernames for the people `assignee_split_message` lists, only for those the caller may
    see by name: the project's members, and its team's for a caller who is on the team (not a
    guest). Anyone else stays an id, so a reply never turns a guessed id into a name."""
    ids = [i for i in [*split.collaborator_ids, *split.left_off_ids] if _user_id(i)]
    on_team = is_team_member(project.team_id, viewer_id)
    visible = [
        i
        for i in ids
        if is_project_member(project.project_id, i)
        or (on_team and is_team_member(project.team_id, i))
    ]
    return {
        str(pk): username
        for pk, username in CustomUser.objects.filter(id__in=visible).values_list("id", "username")
        if username
    }


def assignee_note(project, split: AssigneeSplit | None, *, viewer_id) -> dict | None:
    """What a REST reply and a tool reply say about extra people, or None when at most one
    person was sent."""
    if split is None or not split.had_extras:
        return None
    return {
        "assigneeId": split.assignee_id,
        "asCollaboratorIds": split.collaborator_ids,
        "leftOffIds": split.left_off_ids,
        "message": assignee_split_message(
            split, names=assignee_split_names(project, split, viewer_id=viewer_id)
        ),
    }


def offer_assignee_change(milestone: MilestoneMaster, added: list[str]) -> None:
    """Tell the automation rules (MIP-2521) that a milestone's people changed."""
    from origin.services import automation_engine  # noqa: PLC0415 - cycle

    automation_engine.offer_milestone(
        milestone,
        AutomationTrigger.ASSIGNEE_CHANGED,
        {"assignees_added": sorted(str(u) for u in added)},
    )


def create_milestone(
    project,
    *,
    reporter_id,
    title: str,
    description_blocks=None,
    status: str = "Open",
    status_code=None,
    priority=None,
    priority_code=None,
    effort_level=None,
    effort_level_code=None,
    start_date=None,
    due_date=None,
    sprint=None,
    tags=None,
    links=None,
    assignee_ids=(),
    collaborators=None,
    folder=None,
    custom_status=None,
    report: dict | None = None,
) -> MilestoneMaster:
    """Create a milestone with its backing task, assignee and Collaborators.

    `assignee_ids` and `report` are `sync_milestone_assignees`'; `collaborators` is the
    create form's Collaborator list (`None` when it sends none).

    The create-half of `MilestoneView.post`, minus request parsing.
    The caller owns the surrounding transaction and the
    `invalidate_project_tasks_cache` call (the backing task is a new
    row in the project task table, so any cached listing is stale
    after this commits).
    """
    milestone = MilestoneMaster.objects.create(
        team=project.team,
        project=project,
        sprint=sprint,
        folder=folder,
        reporter_id=reporter_id,
        title=title,
        description=description_blocks,
        status=status or "Open",
        custom_status=custom_status,
        status_code=status_code,
        priority=priority,
        priority_code=priority_code,
        effort_level=effort_level,
        effort_level_code=effort_level_code,
        start_date=parse_iso_date(start_date),
        due_date=parse_iso_date(due_date),
        tags=tags,
        links=links,
    )
    backing = ensure_backing_task(milestone)

    def write_collaborators():
        if collaborators is not None:
            sync_task_collaborators(backing, collaborators)

    if assignee_ids:
        sync_milestone_assignees(
            milestone,
            assignee_ids,
            capture=False,
            before_collaborators=write_collaborators,
            report=report,
        )
        # The backing task was created above with the reporter as its
        # assignee; now the milestone has one, mirror it (MIP-916).
        sync_backing_task(milestone)
    else:
        write_collaborators()
    from origin.services import automation_engine  # noqa: PLC0415 - cycle

    # Looked at when the writer finishes, so the tasks filed with it are in it by then.
    automation_engine.offer_milestone(milestone, AutomationTrigger.CREATED)
    return milestone
