import re
from datetime import date, datetime, timedelta

from django.db import transaction
from rest_framework import status
from rest_framework.response import Response

from origin.models.project.prj_models import ProjectMaster
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.sprint_models import Sprint, SprintConfig
from origin.services.archive import archived_project_response
from origin.services.sprint_manage import (
    SprintRefused,
    create_sprint,
    delete_sprint,
    overlapping_sprints,
    refresh_sprint_cards,
    update_sprint,
)
from origin.services.sprint_status import (
    SPRINT_STATUS_ACTIVE,
    SPRINT_STATUS_UPCOMING,
    derive_status,
)
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import (
    validate_request_data,
)
from origin.views.utils.scope_guards import is_project_member

DEFAULT_SPRINT_DURATION_DAYS = 14
DEFAULT_SPRINT_UPCOMING_HORIZON = 6

# The name the roller writes. Only a name of this shape is ever rewritten: a sprint renamed
# before `update_sprint` cleared `is_auto_generated` still has it on.
_AUTO_NAME = re.compile(r"Sprint \d+ \(\d{4}\)")


def _deny_not_found(kind: str):
    """404 rather than 403 — milestone/sprint/project ids are sequential
    integers, so a 403 would turn this endpoint into an existence oracle
    for the whole install. Mirrors the `channel_views` convention."""
    return Response({"error": f"{kind} not found."}, status=status.HTTP_404_NOT_FOUND)


def _ensure_default_config(project: ProjectMaster) -> SprintConfig:
    """Return the project's `SprintConfig`, creating a sensible default
    (2-week sprints, anchor today, auto-roll, 6 upcoming) if none exists.

    This is the bootstrap path users hit the very first time they open
    the dashboard or try to assign a milestone to a sprint: rather than
    forcing them to configure cadence before doing anything, we provide
    a default they can tweak later via `SprintConfigDialog`.
    """

    # `get_or_create`, NOT filter-then-create: this bootstrap runs on a GET,
    # and a brand-new project draws several of them at once (dashboard,
    # sidebar, milestone picker…). Check-then-create let every one of them
    # see "no config" and INSERT, so all but the first 500'd with
    # `duplicate key ... origin_sprintconfig_project_id_key`.
    #
    # `get_or_create` closes that: it wraps the INSERT in its own atomic
    # block and re-runs the SELECT when the unique constraint on
    # `project` (OneToOneField) rejects it — so the losers return the
    # winner's row instead of raising. Safe here because ATOMIC_REQUESTS is
    # off; inside an outer atomic block the IntegrityError would poison it.
    config, _ = SprintConfig.objects.get_or_create(
        project=project,
        defaults={
            "team": project.team,
            "duration_days": DEFAULT_SPRINT_DURATION_DAYS,
            "anchor_date": date.today(),
            "auto_roll": True,
            "upcoming_horizon": DEFAULT_SPRINT_UPCOMING_HORIZON,
        },
    )
    return config


def _parse_iso_date(value):
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _year_sequence(sprint: Sprint, all_sprints) -> int:
    """Return the 1-based ordinal of `sprint` among same-year project sprints.

    The display number resets to 1 every January 1st: a sprint whose
    `start_date` falls in year Y is the Nth sprint of that year, where N
    is the count of project sprints (auto + ad-hoc) starting in year Y
    up to and including this one, ordered by `start_date`.
    """

    year = sprint.start_date.year
    same_year = sorted(
        (s for s in all_sprints if not s.is_deleted and s.start_date.year == year),
        key=lambda s: (s.start_date, s.sequence_number),
    )
    for idx, s in enumerate(same_year, start=1):
        if s.sprint_id == sprint.sprint_id:
            return idx
    # Fallback: this can happen for a freshly created sprint passed in
    # before the in-memory `all_sprints` list is rebuilt.
    return 1


def _ensure_upcoming_sprints(project: ProjectMaster, config: SprintConfig) -> None:
    """Materialize enough auto-rolled `Sprint` rows for the project, and keep
    the auto names true (`_stale_auto_names`).

    Idempotent: only creates rows that don't exist yet. The horizon
    (`config.upcoming_horizon`) is interpreted as "keep at least N
    upcoming sprints (including the active one) on hand at any moment".
    The cadence anchors on `config.anchor_date` and uses
    `config.duration_days`. No new sprint overlaps a live one, and of an
    existing sprint only an auto-generated name is ever rewritten.

    Sprint *display* numbers reset to 1 each calendar year (Jan 1st);
    the underlying `sequence_number` stays globally monotonic per
    project so the unique-together constraint keeps holding.
    """

    # Same concurrency problem as `_ensure_default_config`, but it can't be
    # solved with get_or_create: `sequence_number` is DERIVED from a prior
    # read (max + 1), so two GETs racing on a fresh project both compute the
    # same numbers and the loser 500s on `unique_project_sprint_sequence`.
    #
    # Serialise per project by locking the config row. Double-checked: the
    # cheap "is there anything to do?" test runs UNLOCKED first, so the
    # overwhelmingly common case (sprints already materialised) takes no lock
    # at all — only an actual bootstrap pays for one. The work is re-derived
    # inside the lock because the winner may have just created these rows.
    # Names are kept true even with auto-roll off; only creating needs it on.
    rolls = config.auto_roll and config.duration_days > 0
    if not (rolls and _needs_upcoming_sprints(project, config)) and not _stale_auto_names(project):
        return
    with transaction.atomic():
        locked = SprintConfig.objects.select_for_update().filter(pk=config.pk).first()
        if locked is None:
            return
        if locked.auto_roll and locked.duration_days > 0:
            _create_upcoming_sprints(project, locked)
        _rename_auto_sprints(project)


def _needs_upcoming_sprints(project: ProjectMaster, config: SprintConfig) -> bool:
    """Cheap, unlocked "is a bootstrap needed?" probe for the fast path."""
    today = date.today()
    cycle_start = _current_cycle_start(config, today)
    horizon = max(1, config.upcoming_horizon)
    sprints_in_window = Sprint.objects.filter(
        project=project, is_deleted=False, start_date__gte=cycle_start
    ).count()
    return sprints_in_window < horizon


def _stale_auto_names(project: ProjectMaster, *, lock: bool = False) -> list:
    """`(sprint, name it should have)` for the auto sprints whose name is out of date.

    The name is `Sprint {n} ({year})`, n being the sprint's place among the live sprints
    that start that year (what `_year_sequence` shows). A date shift, or a sprint added or
    deleted before it, moves that place. A number already used by a name somebody chose is
    skipped, so two live sprints never share one.
    """
    rows = Sprint.objects.filter(project=project, is_deleted=False)
    if lock:
        # A rename saved meanwhile is read, not overwritten.
        rows = rows.select_for_update()
    sprints = list(rows.order_by("start_date", "sequence_number"))
    ours = {s.pk for s in sprints if s.is_auto_generated and _AUTO_NAME.fullmatch(s.name)}
    reserved = {s.name for s in sprints if s.pk not in ours}
    place: dict = {}
    last_number: dict = {}
    stale = []
    for sprint in sprints:
        year = sprint.start_date.year
        place[year] = place.get(year, 0) + 1
        if sprint.pk not in ours:
            continue
        number = max(place[year], last_number.get(year, 0) + 1)
        while f"Sprint {number} ({year})" in reserved:
            number += 1
        last_number[year] = number
        name = f"Sprint {number} ({year})"
        if sprint.name != name:
            stale.append((sprint, name))
    return stale


def _rename_auto_sprints(project: ProjectMaster) -> None:
    """Write the names `_stale_auto_names` finds. Callers MUST hold the config row lock."""
    renamed = []
    for sprint, name in _stale_auto_names(project, lock=True):
        sprint.name = name
        # `.save()`, so the change reaches browsers that already hold the row.
        sprint.save(update_fields=["name", "ts_updated_at"])
        renamed.append(sprint.pk)
    if renamed:
        # Their chat cards name the sprint (MIP-2483).
        refresh_sprint_cards(MilestoneMaster.objects.filter(sprint_id__in=renamed))


def _current_cycle_start(config: SprintConfig, today: date) -> date:
    """Walk from `anchor_date` in `duration_days` strides until today is
    inside the window."""
    if today < config.anchor_date:
        return config.anchor_date
    steps = (today - config.anchor_date).days // config.duration_days
    return config.anchor_date + timedelta(days=steps * config.duration_days)


def _create_upcoming_sprints(project: ProjectMaster, config: SprintConfig) -> None:
    """The original materialiser. Callers MUST hold the config row lock —
    it derives `sequence_number` from a read, so concurrent runs collide."""
    today = date.today()
    duration = timedelta(days=config.duration_days)

    cycle_start = _current_cycle_start(config, today)

    # Determine the next sequence number to assign to any newly created
    # auto sprints. We use the maximum existing sequence_number for the
    # project (auto + ad-hoc) and bump from there to keep ordering.
    existing_sprints = list(
        Sprint.objects.filter(project=project, is_deleted=False).order_by("start_date")
    )
    # A deleted sprint still holds its `sequence_number` (the unique constraint
    # counts it) and its slot (so it stays deleted instead of being filled in
    # again under a new number). Both come from every row, deleted or not;
    # counting only the live ones is what made the list answer 500 once the
    # newest sprint was deleted (MIP-941).
    taken = list(
        Sprint.objects.filter(project=project).values_list("sequence_number", "start_date")
    )
    max_seq = max((seq for seq, _ in taken), default=0)
    occupied_starts = {start for _, start in taken}

    horizon = max(1, config.upcoming_horizon)
    cursor = cycle_start
    created = 0
    target_count = horizon
    sprints_in_window = sum(1 for s in existing_sprints if s.start_date >= cycle_start)
    if sprints_in_window >= target_count:
        return

    while created + sprints_in_window < target_count:
        # A sprint that ends near the last date there is leaves no room to go on.
        if date.max - cursor < duration * 2:
            return
        end = cursor + duration - timedelta(days=1)
        # The rule manual create has: no overlap with a live sprint (MIP-2782).
        blocker = overlapping_sprints(project.project_id, cursor, end).order_by("-end_date").first()
        if blocker is not None:
            # On to the first slot of the cadence after it.
            jump = duration * (max((blocker.end_date - cursor).days, 0) // duration.days + 1)
            if date.max - cursor < jump:
                return
            cursor += jump
            continue
        if cursor not in occupied_starts:
            max_seq += 1
            Sprint.objects.create(
                project=project,
                team=project.team,
                # `_rename_auto_sprints` gives it its number, under the same lock.
                name=f"Sprint {max_seq} ({cursor.year})",
                sequence_number=max_seq,
                start_date=cursor,
                end_date=end,
                status=SPRINT_STATUS_ACTIVE if cursor <= today <= end else SPRINT_STATUS_UPCOMING,
                is_auto_generated=True,
            )
            created += 1
        cursor = cursor + duration


def _serialize_sprint(sprint: Sprint, today: date, all_sprints=None) -> dict:
    return {
        "sprintId": sprint.sprint_id,
        "projectId": sprint.project_id,
        "teamId": sprint.team_id,
        "name": sprint.name,
        "sequenceNumber": sprint.sequence_number,
        "yearSequence": (_year_sequence(sprint, all_sprints) if all_sprints is not None else None),
        "startYear": sprint.start_date.year if sprint.start_date else None,
        "startDate": sprint.start_date.isoformat() if sprint.start_date else None,
        "endDate": sprint.end_date.isoformat() if sprint.end_date else None,
        "status": derive_status(sprint, today),
        "isAutoGenerated": sprint.is_auto_generated,
        "isDeleted": sprint.is_deleted,
        "tsCreatedAt": sprint.ts_created_at,
        "tsUpdatedAt": sprint.ts_updated_at,
    }


class SprintConfigView(AuthenticatedAPIView):
    """Read or upsert the sprint cadence config for a single project."""

    def get(self, request):
        project_id = request.GET.get("project_id")
        if res := validate_request_data({"project_id": project_id}):
            return res
        try:
            project = ProjectMaster.objects.get(project_id=project_id, is_deleted=False)
        except ProjectMaster.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        if not is_project_member(project.project_id, request.user.id):
            return _deny_not_found("Project")

        # Bootstrap a default config on first read so the config dialog
        # always lands on sane prefilled values (2-week cadence,
        # anchored today) instead of an empty form.
        config = _ensure_default_config(project)
        return Response(
            {
                "config": {
                    "projectId": config.project_id,
                    "teamId": config.team_id,
                    "durationDays": config.duration_days,
                    "anchorDate": config.anchor_date.isoformat(),
                    "autoRoll": config.auto_roll,
                    "upcomingHorizon": config.upcoming_horizon,
                }
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        data = {
            "project_id": request.data.get("project_id"),
            "duration_days": request.data.get("duration_days"),
            "anchor_date": request.data.get("anchor_date"),
        }
        if res := validate_request_data(data):
            return res

        anchor = _parse_iso_date(data["anchor_date"])
        if anchor is None:
            return Response(
                {"error": "anchor_date must be an ISO date (YYYY-MM-DD)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            project = ProjectMaster.objects.get(project_id=data["project_id"], is_deleted=False)
        except ProjectMaster.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        if not is_project_member(project.project_id, request.user.id):
            return _deny_not_found("Project")
        if res := archived_project_response(project.project_id, request.user.id):
            return res

        auto_roll = request.data.get("auto_roll", True)
        upcoming_horizon = request.data.get("upcoming_horizon", 6)

        config, _created = SprintConfig.objects.update_or_create(
            project=project,
            defaults={
                "team": project.team,
                "duration_days": int(data["duration_days"]),
                "anchor_date": anchor,
                "auto_roll": bool(auto_roll),
                "upcoming_horizon": int(upcoming_horizon),
            },
        )

        _ensure_upcoming_sprints(project, config)

        return Response(
            {
                "config": {
                    "projectId": config.project_id,
                    "teamId": config.team_id,
                    "durationDays": config.duration_days,
                    "anchorDate": config.anchor_date.isoformat(),
                    "autoRoll": config.auto_roll,
                    "upcomingHorizon": config.upcoming_horizon,
                }
            },
            status=status.HTTP_200_OK,
        )


class ProjectSprintsView(AuthenticatedAPIView):
    """List sprints for a project, auto-generating missing upcoming ones."""

    def get(self, request):
        project_id = request.GET.get("project_id")
        if res := validate_request_data({"project_id": project_id}):
            return res

        try:
            project = ProjectMaster.objects.get(project_id=project_id, is_deleted=False)
        except ProjectMaster.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        if not is_project_member(project.project_id, request.user.id):
            return _deny_not_found("Project")

        # Bootstrap a default 2-week cadence so a brand-new project
        # doesn't return an empty sprint list and trap the user into
        # opening the config dialog before anything is usable.
        config = _ensure_default_config(project)
        _ensure_upcoming_sprints(project, config)

        statuses_param = request.GET.get("statuses")
        include_past = request.GET.get("include_past", "true").lower() != "false"
        from_date = _parse_iso_date(request.GET.get("from"))

        qs = Sprint.objects.filter(project=project, is_deleted=False).order_by("start_date")
        today = date.today()

        if not include_past:
            qs = qs.filter(end_date__gte=today)
        if from_date is not None:
            qs = qs.filter(start_date__gte=from_date)

        all_sprints = list(qs)
        sprints = [_serialize_sprint(s, today, all_sprints) for s in all_sprints]
        if statuses_param:
            wanted = {s.strip() for s in statuses_param.split(",") if s.strip()}
            sprints = [s for s in sprints if s["status"] in wanted]

        return Response(
            {"sprints": sprints, "today": today.isoformat()},
            status=status.HTTP_200_OK,
        )


class SprintView(AuthenticatedAPIView):
    """Create / patch / soft-delete a single sprint."""

    def post(self, request):
        data = {
            "project_id": request.data.get("project_id"),
            "name": request.data.get("name"),
            "start_date": request.data.get("start_date"),
            "end_date": request.data.get("end_date"),
        }
        if res := validate_request_data(data):
            return res

        start = _parse_iso_date(data["start_date"])
        end = _parse_iso_date(data["end_date"])
        if start is None or end is None or end < start:
            return Response(
                {"error": "start_date / end_date must be valid ISO dates with end >= start."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            project = ProjectMaster.objects.get(project_id=data["project_id"], is_deleted=False)
        except ProjectMaster.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        if not is_project_member(project.project_id, request.user.id):
            return _deny_not_found("Project")

        try:
            sprint = create_sprint(project=project, name=data["name"], start=start, end=end)
        except SprintRefused as refused:
            return Response({"error": refused.message}, status=refused.status)

        return Response(
            {"sprint": _serialize_sprint(sprint, date.today())},
            status=status.HTTP_201_CREATED,
        )

    def patch(self, request, sprint_id: int):
        try:
            sprint = Sprint.objects.get(sprint_id=sprint_id, is_deleted=False)
        except Sprint.DoesNotExist:
            return Response({"error": "Sprint not found."}, status=status.HTTP_404_NOT_FOUND)
        if not is_project_member(sprint.project_id, request.user.id):
            return _deny_not_found("Sprint")

        new_name = request.data.get("name")
        new_start = _parse_iso_date(request.data.get("start_date"))
        new_end = _parse_iso_date(request.data.get("end_date"))
        new_status = request.data.get("status")

        try:
            sprint = update_sprint(
                sprint, name=new_name, start=new_start, end=new_end, status=new_status
            )
        except SprintRefused as refused:
            return Response({"error": refused.message}, status=refused.status)
        return Response(
            {"sprint": _serialize_sprint(sprint, date.today())},
            status=status.HTTP_200_OK,
        )

    def delete(self, request, sprint_id: int):
        try:
            sprint = Sprint.objects.get(sprint_id=sprint_id)
        except Sprint.DoesNotExist:
            return Response({"error": "Sprint not found."}, status=status.HTTP_404_NOT_FOUND)
        if not is_project_member(sprint.project_id, request.user.id):
            return _deny_not_found("Sprint")
        # Shared with the agent's sprint tool: soft-deletes, and detaches the
        # sprint's milestones and their tasks so other browsers see it (MIP-941).
        try:
            delete_sprint(sprint)
        except SprintRefused as refused:
            return Response({"error": refused.message}, status=refused.status)
        return Response(
            {"message": "Sprint soft-deleted."},
            status=status.HTTP_200_OK,
        )
