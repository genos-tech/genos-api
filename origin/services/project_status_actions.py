"""A project's quick status buttons: "before status -> after status -> title" (MIP-2603).

The rows hang off `ProjectStatus` rows, which a project only has once it set up its statuses
(`services/project_statuses`). The defaults are written together with the built-in statuses, so
a project nobody set up has no action rows either: `list_actions` computes the defaults for it,
and its `before_key` / `after_key` stand in for the status ids it does not have.

Nothing here changes a task. A button is a client-side shortcut for picking a status, so it goes
through the same writes, rules and notifications as the picker.
"""

from __future__ import annotations

from django.db import IntegrityError, transaction
from django.utils import timezone

from origin.models.project.prj_models import ProjectMaster, ProjectStatus, ProjectStatusAction
from origin.services.project_status_errors import StatusError

MAX_TITLE_LEN = 24
MAX_ACTIONS = 30

# The seeded actions, in the order they are written: `(before, after)` by built-in status key.
DEFAULT_PAIRS = (
    ("Open", "WIP"),
    ("In Review", "WIP"),
    ("Open", "In Review"),
    ("WIP", "Closed"),
    ("Blocked", "WIP"),
    ("Pending", "WIP"),
    ("Closed", "Open"),
    ("Rejected", "Open"),
)

# The pairs that have a default title, and the key the client translates it by.
DEFAULT_KEYS = {
    ("Open", "WIP"): "start",
    ("In Review", "WIP"): "start",
    ("Open", "In Review"): "mark_ready",
    ("WIP", "Closed"): "complete",
    ("Blocked", "WIP"): "resume",
    ("Pending", "WIP"): "resume",
    ("Closed", "Open"): "reopen",
    ("Rejected", "Open"): "reopen",
}


def default_key(before_key: str | None, after_key: str | None) -> str | None:
    return DEFAULT_KEYS.get((before_key, after_key))


def seed_default_actions(project: ProjectMaster, statuses) -> None:
    """Write the default actions for the built-in rows among `statuses`. A pair whose status the
    project does not have is left out."""
    by_key = {row.builtin_key: row for row in statuses if row.builtin_key}
    ProjectStatusAction.objects.bulk_create(
        [
            ProjectStatusAction(
                team_id=project.team_id,
                project=project,
                before_status=by_key[before],
                after_status=by_key[after],
                position=index,
                is_default=True,
            )
            for index, (before, after) in enumerate(DEFAULT_PAIRS)
            if before in by_key and after in by_key
        ],
        ignore_conflicts=True,
    )


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _rows(project: ProjectMaster):
    return ProjectStatusAction.objects.filter(project=project).order_by("position", "action_id")


def _serialize(row: ProjectStatusAction) -> dict:
    before_key = row.before_status.builtin_key
    after_key = row.after_status.builtin_key
    return {
        "actionId": row.action_id,
        "beforeStatusId": row.before_status_id,
        "afterStatusId": row.after_status_id,
        "beforeKey": before_key,
        "afterKey": after_key,
        "title": row.title,
        # What a null `title` is translated by; null for a pair that has no default.
        "defaultKey": default_key(before_key, after_key),
        "enabled": row.enabled,
    }


def _computed_defaults() -> list[dict]:
    """What a project that never set up its statuses has: the built-ins it reads as, so no
    "In Review" and nothing to or from it."""
    return [
        {
            "actionId": None,
            "beforeStatusId": None,
            "afterStatusId": None,
            "beforeKey": before,
            "afterKey": after,
            "title": None,
            "defaultKey": default_key(before, after),
            "enabled": True,
        }
        for before, after in DEFAULT_PAIRS
        if "In Review" not in (before, after)
    ]


def list_actions(project: ProjectMaster) -> list[dict]:
    if not ProjectStatus.objects.filter(project=project).exists():
        return _computed_defaults()
    return [_serialize(r) for r in _rows(project).select_related("before_status", "after_status")]


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _lock_project(project: ProjectMaster) -> None:
    ProjectMaster.objects.select_for_update().filter(project_id=project.project_id).first()


def _clean_title(raw) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise StatusError("title must be text or null.", code="bad_value")
    title = " ".join(raw.split())
    if len(title) > MAX_TITLE_LEN:
        raise StatusError(f"title cannot exceed {MAX_TITLE_LEN} characters.", code="title_too_long")
    return title or None


def _clean_enabled(raw) -> bool:
    if not isinstance(raw, bool):
        raise StatusError("enabled must be true or false.", code="bad_value")
    return raw


def _get(project: ProjectMaster, action_id) -> ProjectStatusAction:
    row = (
        _rows(project)
        .select_related("before_status", "after_status")
        .filter(action_id=action_id)
        .first()
    )
    if row is None:
        raise StatusError("Quick action not found.", code="not_found", status=404)
    return row


def _check(project: ProjectMaster, row: ProjectStatusAction) -> None:
    """The rules a row must meet, whatever changed it."""
    if row.before_status_id == row.after_status_id:
        raise StatusError("The two statuses must be different.", code="same_status")
    if row.title is None and not default_key(
        row.before_status.builtin_key, row.after_status.builtin_key
    ):
        raise StatusError("title is required for this pair.", code="title_required")
    twin = _rows(project).filter(before_status=row.before_status, after_status=row.after_status)
    if row.action_id is not None:
        twin = twin.exclude(action_id=row.action_id)
    if twin.exists():
        raise StatusError("There is already an action for these two statuses.", code="duplicate")


def _pick(project: ProjectMaster, raw, *, current_id=None) -> ProjectStatus:
    """A status of this project by id. One turned off can be kept but not newly picked."""
    from origin.services.project_statuses import resolve_custom_status

    return resolve_custom_status(project.project_id, raw, current_id=current_id)


def _save(row: ProjectStatusAction, **kwargs) -> None:
    try:
        with transaction.atomic():
            row.save(**kwargs)
    except IntegrityError:
        raise StatusError(
            "There is already an action for these two statuses.", code="duplicate"
        ) from None


def create_action(project: ProjectMaster, *, before_id, after_id, title=None, enabled=True):
    with transaction.atomic():
        _lock_project(project)
        last = _rows(project).values_list("position", flat=True).last()
        row = ProjectStatusAction(
            team_id=project.team_id,
            project=project,
            before_status=_pick(project, before_id),
            after_status=_pick(project, after_id),
            title=_clean_title(title),
            enabled=_clean_enabled(enabled),
            position=0 if last is None else last + 1,
        )
        _check(project, row)
        if _rows(project).count() >= MAX_ACTIONS:
            raise StatusError(
                f"A project can have at most {MAX_ACTIONS} quick actions.", code="too_many"
            )
        _save(row)


def update_action(project: ProjectMaster, action_id, changes: dict) -> None:
    """`changes` may hold `before_status_id`, `after_status_id`, `title` and `enabled`. A null
    or empty `title` goes back to the default one."""
    with transaction.atomic():
        _lock_project(project)
        row = _get(project, action_id)
        if "before_status_id" in changes:
            row.before_status = _pick(
                project, changes["before_status_id"], current_id=row.before_status_id
            )
        if "after_status_id" in changes:
            row.after_status = _pick(
                project, changes["after_status_id"], current_id=row.after_status_id
            )
        if "title" in changes:
            row.title = _clean_title(changes["title"])
        if "enabled" in changes:
            row.enabled = _clean_enabled(changes["enabled"])
        # Turning one off or on is allowed whatever else the row says.
        if set(changes) - {"enabled"}:
            _check(project, row)
        _save(row)


def delete_action(project: ProjectMaster, action_id) -> None:
    with transaction.atomic():
        _lock_project(project)
        _get(project, action_id).delete()


def reorder_actions(project: ProjectMaster, order) -> None:
    """Ids in `order` come first, in that order; the others keep theirs after them."""
    if not isinstance(order, list) or not all(
        isinstance(i, int) and not isinstance(i, bool) for i in order
    ):
        raise StatusError("'order' must be a list of action ids.", code="bad_value")
    with transaction.atomic():
        _lock_project(project)
        rank = {action_id: index for index, action_id in enumerate(order)}
        rows = list(_rows(project))
        rows.sort(key=lambda r: (rank.get(r.action_id, len(order)), r.position, r.action_id))
        now = timezone.now()
        for index, row in enumerate(rows):
            row.position = index
            row.ts_updated_at = now
        ProjectStatusAction.objects.bulk_update(rows, ["position", "ts_updated_at"])
