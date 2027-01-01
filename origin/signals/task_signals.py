"""Task / milestone audit-log signal handlers.

Fan out an immutable `TaskActivity` row whenever a watched field on
`TaskMaster` changes, a comment is created/edited/deleted, an
attachment is added/removed, or a milestone-assignee relation flips.

The signal layer reads the actor from the thread-local stashed by
`origin.middleware.current_user.CurrentUserMiddleware`. SocketIO
handlers (Flask) that bypass Django middleware and still want
attribution must call `set_current_user(user)` before the ORM write
and `clear_current_user()` afterwards (see the comment / attachment
handlers in `backend/socketio_events/`).

Adding a new field to track:
1. Add a `TaskActivityActionType` enum value.
2. Append the field name to `_TRACKED_TASK_FIELDS` (and add a
   normaliser to `_NORMALISERS` if it needs a value transform).
3. Map it in `_FIELD_TO_ACTION` so the diff can pick the right enum.

`custom_field_values` is the one tracked column outside that table: it is
a map of many fields, so it gets one CUSTOM_FIELD row per changed field
(`_custom_field_changes`) instead of one row holding the whole map.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Optional

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, QuerySet
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from origin.middleware.current_user import get_current_source, get_current_user
from origin.models.chat.unified_models import Message
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import (
    ProjectCustomField,
    ProjectMaster,
    ProjectStatus,
)
from origin.models.task.automation_models import AutomationTrigger
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.sprint_models import Sprint
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskAttachments, TaskComments, TaskMaster
from origin.services import after_save, automation_engine, task_progress, webhook_enqueue
from origin.services.activity_suppression import activity_suppressed
from origin.services.body_equivalence import same_readable_body
from origin.services.calendar_sync import (
    LINK_ONLY_FIELDS,
    delete_task_event,
    get_google_connected_account,
    sync_task_event,
)
from origin.services.member_removal import active_team_member_ids
from origin.services.task_cache import (
    clear_project_tasks_cache,
    invalidate_project_tasks_cache,
)
from origin.services.write_via import with_run_id

_calendar_logger = logging.getLogger("origin.calendar_sync")
_webhook_logger = logging.getLogger("origin.webhooks")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Fields on `TaskMaster` whose changes should generate audit rows.
# `is_deleted` is handled separately so we can emit DELETED / REOPENED
# (vs. STATUS) when the soft-delete flag flips.
_TRACKED_TASK_FIELDS = (
    "title",
    "status",
    "priority",
    "effort_level",
    "assignee_id",
    "reporter_id",
    "due_date",
    "parent_task_id",
    "milestone_id",
    "sprint_id",
    "start_date",
    "tags",
    "project_id",
)


# What a task's chat card shows (`task_card.task_card_body`). A change to any of these, made
# with no browser to rewrite the card, leaves the chat stale (MIP-1460). A milestone's backing
# task also carries its sprint, which its card names.
_CARD_FIELDS = frozenset(
    {"title", "status", "priority", "effort_level", "assignee_id", "reporter_id", "due_date"}
)


# What an open task list or task page shows and the card does not. A change to one of these sends
# the unchanged card again, which is what makes an open list read its rows again (MIP-3250).
# `custom_field_values` and `links` are compared beside the loop over the tracked fields.
_ROW_ONLY_FIELDS = frozenset({"parent_task_id", "sprint_id", "start_date", "tags"})


_FIELD_TO_ACTION = {
    "title": TaskActivityActionType.TITLE,
    "status": TaskActivityActionType.STATUS,
    "priority": TaskActivityActionType.PRIORITY,
    "effort_level": TaskActivityActionType.EFFORT,
    "assignee_id": TaskActivityActionType.ASSIGNEE,
    "reporter_id": TaskActivityActionType.REPORTER,
    "due_date": TaskActivityActionType.DUE_DATE,
    "parent_task_id": TaskActivityActionType.PARENT,
    "milestone_id": TaskActivityActionType.MILESTONE_LINK,
    "sprint_id": TaskActivityActionType.SPRINT_LINK,
    "start_date": TaskActivityActionType.START_DATE,
    "tags": TaskActivityActionType.TAGS,
    "project_id": TaskActivityActionType.PROJECT,
}


def _normalise_tags(value: Any) -> Any:
    """Tags are a JSON list (of `{"tagName": …}` objects) whose order the
    UI does not preserve, stored as None or [] interchangeably when
    empty. Compare — and record — a sorted list with None and []
    collapsed, so re-saving a task with the same tags writes no row."""
    if not value:
        return None
    if isinstance(value, list):
        return sorted(value, key=lambda tag: json.dumps(tag, sort_keys=True, default=str))
    return value


# A person is a UUID on the row but a string wherever an id arrives from a
# request or a tool (`ctx.user_id`), and `TaskMaster.objects.create(
# reporter_id="…")` leaves the instance holding that string. Compared as they
# came, the unchanged person differed from themselves and every later save of
# the instance wrote an `assignee_changed` / `reporter_changed` row from a
# person to the same person (MIP-916).
_PERSON_FIELDS = frozenset({"assignee_id", "reporter_id"})


# The same for dates: a tool passes `due_date` to `create()` as the text the caller sent, and the
# instance keeps that text. A later save of it wrote a "due date changed" row from a date to the
# same date, which Agent work counted as work on a task nobody had started (MIP-4271).
_DATE_FIELDS = frozenset({"due_date", "start_date"})


def _tracked_value(field: str, value: Any) -> Any:
    if field == "tags":
        return _normalise_tags(value)
    if field in _PERSON_FIELDS and value is not None:
        return str(value)
    if field in _DATE_FIELDS and value is not None:
        # As the column stores it. A value no save would accept is compared as it came.
        try:
            return TaskMaster._meta.get_field(field).to_python(value)
        except ValidationError:
            return value
    return value


def _to_jsonable(value: Any) -> Any:
    """Coerce `value` to something JSONField will accept.

    UUID → str. Date / datetime → ISO string. Dicts / lists / tuples
    are walked recursively so values nested inside `metadata` (e.g.
    a `senderId` that's actually a `uuid.UUID`) get the same
    treatment. Model instances unwrap to their primary key, which is
    re-fed through the helper so a UUID-typed pk is also stringified.

    Centralised so the diff and the individual emitters can share
    the conversion — and so adding a new "this type isn't JSON
    serializable" hotfix only needs to touch one place.
    """

    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _to_jsonable(val) for key, val in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(item) for item in value]
    if hasattr(value, "pk"):
        return _to_jsonable(value.pk)
    return value


def _resolve_relation_label(field: str, value: Any) -> Optional[str]:
    """Return a human-readable label for a relation-id value, or None.

    Backs the Activity feed: a row recording a `parent_task_id` /
    `milestone_id` / `sprint_id` flip stores the raw id in
    `old_value` / `new_value` (so the diff is faithful) and the
    corresponding title / name in `metadata.oldLabel` / `newLabel`
    so the frontend can render `Title (#id)` instead of a bare id —
    the latter is meaningless to humans skimming the feed.
    """
    if value in (None, ""):
        return None
    try:
        if field == "parent_task_id":
            row = TaskMaster.objects.only("title").filter(pk=value).first()
            return row.title if row else None
        if field == "milestone_id":
            row = MilestoneMaster.objects.only("title").filter(pk=value).first()
            return row.title if row else None
        if field == "sprint_id":
            row = Sprint.objects.only("name").filter(pk=value).first()
            return row.name if row else None
        if field == "project_id":
            row = ProjectMaster.objects.only("project_name").filter(pk=value).first()
            return row.project_name if row else None
    except (ValueError, TypeError):
        # `value` was not a valid pk shape — fall through to None so
        # the audit row still gets created with just the id.
        return None
    return None


def _resolve_task_display_id(value: Any) -> Optional[str]:
    """Return a parent task's human-readable display id ("PRF-123"), or
    None. Snapshotted into a `parent_task_id`-change row's metadata so
    the feed can show the ticket-style id instead of a raw "#<pk>" that
    means nothing to a human skimming the activity log. `select_related`
    keeps the `display_id` property's `project.code` lookup to one query.
    """
    if value in (None, ""):
        return None
    try:
        row = TaskMaster.objects.select_related("project").filter(pk=value).first()
    except (ValueError, TypeError):
        return None
    return row.display_id if row else None


def _metadata_for_change(field: str, old: Any, new: Any) -> Optional[dict]:
    """Build the optional metadata payload for a tracked-field diff.

    Relation-id fields participate so the feed can show
    `Old title (#oldId) → New title (#newId)`. Parent-task changes
    additionally carry the related task's display id ("PRF-123") so the
    feed renders the ticket-style id instead of the raw pk — milestones
    and sprints have no such id and keep the bare "#id". Returns None
    for fields that don't need extra context.
    """
    if field == "parent_task_id":
        return {
            "oldLabel": _resolve_relation_label(field, old),
            "newLabel": _resolve_relation_label(field, new),
            "oldDisplayId": _resolve_task_display_id(old),
            "newDisplayId": _resolve_task_display_id(new),
        }
    if field in ("milestone_id", "sprint_id", "project_id"):
        return {
            "oldLabel": _resolve_relation_label(field, old),
            "newLabel": _resolve_relation_label(field, new),
        }
    return None


def _custom_field_value(value: Any) -> Any:
    """One custom-field value, normalised for comparison: an absent key,
    None, "" and [] all mean "no value" (the sanitiser drops them, older
    writers kept them), and a tag selection is a set of option ids
    whose order the picker does not preserve."""
    if value in (None, "", []):
        return None
    if isinstance(value, list):
        return sorted({str(item) for item in value})
    return value


def _custom_field_label(field: ProjectCustomField, value: Any, usernames: dict) -> Any:
    """What a reader needs to see for a value: option labels for a tag
    field (an option deleted since keeps its id, so the row still says
    something), the username for a member field, else the value as is."""
    if value is None:
        return None
    if field.field_type == "tag":
        labels = {
            str(opt.get("id")): opt.get("label")
            for opt in (field.options or [])
            if isinstance(opt, dict)
        }
        option_ids = value if isinstance(value, list) else [value]
        return [labels.get(str(option_id)) or str(option_id) for option_id in option_ids]
    if field.field_type == "member":
        return usernames.get(str(value), value)
    return value


def _is_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return False
    return True


def _custom_field_changes(task: TaskMaster, old_map: Any, new_map: Any) -> list[dict]:
    """`_record` kwargs for each custom field whose value differs between
    two `custom_field_values` maps — one row per field, not one per map.

    Only fields defined on the task's own project are recorded. A key
    whose field was deleted (left on tasks on purpose) or belongs to
    another project is invisible to every reader, so a row for it would
    be noise, and naming it would mean reading another project's field.
    The field's name, type and the resolved values are snapshotted into
    metadata: a field can be renamed or deleted after the row is written.
    """
    old_map = old_map if isinstance(old_map, dict) else {}
    new_map = new_map if isinstance(new_map, dict) else {}
    changed = {
        key: (old, new)
        for key in set(old_map) | set(new_map)
        if (old := _custom_field_value(old_map.get(key)))
        != (new := _custom_field_value(new_map.get(key)))
    }
    if not changed or task.project_id is None:
        return []
    field_ids = [int(key) for key in changed if str(key).isdigit()]
    fields = {
        str(field.field_id): field
        for field in ProjectCustomField.objects.filter(
            project_id=task.project_id, field_id__in=field_ids
        )
    }
    # Only well-formed ids go to the lookup: an `id__in` with one malformed
    # string raises and 500s the whole save. Until the PUT judged what a value
    # means (MIP-913) it stored any string in a member field, so such a value
    # can already be on a row, and changing or clearing it must still work.
    member_ids = {
        str(value)
        for key, values in changed.items()
        if key in fields and fields[key].field_type == "member"
        for value in values
        if value is not None and _is_uuid(value)
    }
    usernames = (
        {
            str(uid): name
            for uid, name in CustomUser.objects.filter(id__in=member_ids).values_list(
                "id", "username"
            )
        }
        if member_ids
        else {}
    )
    rows = []
    for key in sorted(changed, key=lambda k: (fields[k].sort_order, k) if k in fields else (0, k)):
        field = fields.get(key)
        if field is None:
            continue
        old, new = changed[key]
        rows.append(
            {
                "action_type": TaskActivityActionType.CUSTOM_FIELD,
                "field_name": "custom_field",
                "old_value": old,
                "new_value": new,
                "metadata": {
                    "fieldId": field.field_id,
                    "fieldName": field.field_name,
                    "fieldType": field.field_type,
                    "oldLabel": _custom_field_label(field, old, usernames),
                    "newLabel": _custom_field_label(field, new, usernames),
                },
            }
        )
    return rows


def _custom_status_change(old_id: Optional[int], new_id: Optional[int]) -> Optional[dict]:
    """The names and colours of a custom status change, snapshotted so the feed still reads
    after a rename or delete; None when nothing changed."""
    if old_id == new_id:
        return None
    rows = {
        row["status_id"]: row
        for row in ProjectStatus.objects.filter(
            status_id__in=[i for i in (old_id, new_id) if i is not None]
        ).values("status_id", "name", "color", "category")
    }
    old, new = rows.get(old_id) or {}, rows.get(new_id) or {}
    return {
        "oldId": old_id,
        "newId": new_id,
        "oldLabel": old.get("name"),
        "newLabel": new.get("name"),
        "oldColor": old.get("color"),
        "newColor": new.get("color"),
        # The system status they count as, for the feed's icon (MIP-2493).
        "category": new.get("category") or old.get("category"),
    }


def _record_custom_status_row(
    task, change: dict, *, extra: Optional[dict] = None, into: Optional[list] = None
) -> None:
    """The row for a custom status that changed while `status` did not. Ids as the values, as
    the custom-field and relation rows do; the typed names stay in metadata."""
    _record(
        task=task,
        action_type=TaskActivityActionType.CUSTOM_STATUS,
        field_name="custom_status",
        old_value=change["oldId"],
        new_value=change["newId"],
        metadata={**change, **(extra or {})},
        into=into,
    )


def _resolve_actor() -> Optional[Any]:
    """Return the user FK suitable for `TaskActivity.actor` or None.

    Filters out `AnonymousUser` defensively; the FK target only
    accepts `CustomUser` rows.
    """

    user = get_current_user()
    if user is None:
        return None
    if not getattr(user, "is_authenticated", False):
        return None
    return user


# Surfaces whose body rewrite keeps the previous body. The editor's own autosave
# (`app`) does not, except over one of these (see below): it is a stream of small
# changes, not a replacement. A connected
# app (`oauth`, MCP) rewrites the whole body exactly as an API key does, by the
# same author and at the same risk, so it is kept too (MIP-1487). A credential kind
# added later keeps nothing until it is listed here on purpose.
_BODY_SNAPSHOT_KINDS = {"agent", "api_key", "oauth"}


def _body_was_written_unattended(task_id) -> bool:
    """Was the stored body last written by the agent, an API key or a connected app?

    Read from the newest row that says who wrote it: a description edit, or the creation.
    """
    metadata = (
        TaskActivity.objects.filter(
            task_id=task_id,
            action_type__in=[TaskActivityActionType.DESCRIPTION, TaskActivityActionType.CREATED],
        )
        .order_by("-ts_created_at", "-activity_id")
        .values_list("metadata", flat=True)
        .first()
    )
    return ((metadata or {}).get("via") or {}).get("kind") in _BODY_SNAPSHOT_KINDS


def _keeps_previous_body(instance=None, previous=None) -> bool:
    """Should the body being replaced be kept on the history row?

    True for an unattended whole-body rewrite (the agent, an API key, a connected app), for the
    app's save that replaces a body one of those wrote (the editor may show an outdated copy,
    MIP-2818; the saves after it replace the person's own text and keep nothing), and for a
    write that asks for it by setting `_keep_previous_body` on the instance. A
    restore from the history does, so a mistaken restore can be undone too
    although it arrives as the app, whose own autosave is deliberately not kept.
    """
    if instance is not None and getattr(instance, "_keep_previous_body", False):
        return True
    source = get_current_source()
    if not source:
        return False
    if source.get("kind") in _BODY_SNAPSHOT_KINDS:
        return True
    # An Undo click also says `app`, but replaces the agent's text on purpose.
    return (
        instance is not None
        and source.get("kind") == "app"
        and "undo_of" not in source
        # An empty body is nothing to restore, and restoring it would clear the person's text.
        and not same_readable_body(previous, [])
        and _body_was_written_unattended(instance.pk)
    )


def _record(
    *,
    task: TaskMaster,
    action_type: TaskActivityActionType,
    field_name: Optional[str] = None,
    old_value: Any = None,
    new_value: Any = None,
    metadata: Optional[dict] = None,
    actor: Optional[Any] = None,
    into: Optional[list] = None,
) -> Optional[TaskActivity]:
    """Single point for inserting an activity row.

    `into` collects the row, unsaved, for the caller to write with `_insert_collected`.

    `actor` overrides the request's user, for a caller that already
    knows who is acting (see `record_activity`).

    Tolerates missing tasks (None pk) so signals during fixture loads
    or partial saves don't blow up.
    """

    # Bulk teardown (demo cleanup) suppresses auditing: a delete-signal
    # inserting an activity row mid-cascade orphans it against the task
    # being deleted → deferred-FK IntegrityError at COMMIT. See
    # origin.services.activity_suppression.
    if activity_suppressed():
        return None
    if task is None or task.pk is None:
        return None
    metadata = dict(metadata or {})
    # How the write arrived (app / api_key + which key / agent), so a
    # task's history can tell an unattended API write from a UI edit by
    # the same person. Absent when unknown (webhooks, commands).
    if "via" not in metadata and (via := get_current_source()) is not None:
        metadata["via"] = with_run_id(via) if isinstance(via, dict) else via
    activity = TaskActivity(
        team=task.team,
        project=task.project,
        task=task,
        actor=actor if actor is not None else _resolve_actor(),
        action_type=action_type,
        field_name=field_name,
        old_value=_to_jsonable(old_value),
        new_value=_to_jsonable(new_value),
        metadata=_to_jsonable(metadata),
    )
    if into is not None:
        into.append((activity, task))
        return activity
    activity.save(force_insert=True)
    # Progress (MIP-1351): the task and every ancestor above it learn of the
    # change. Best effort; never raises.
    task_progress.offer(activity, task)
    return activity


def _insert_collected(rows: list) -> None:
    """Write what `_record(into=rows)` collected, in one INSERT, in the order collected."""
    if not rows:
        return
    TaskActivity.objects.bulk_create([activity for activity, _task in rows])
    for activity, task in rows:
        task_progress.offer(activity, task)


def record_activity(
    *,
    task: TaskMaster,
    action_type: TaskActivityActionType,
    field_name: Optional[str] = None,
    old_value: Any = None,
    new_value: Any = None,
    metadata: Optional[dict] = None,
    actor: Optional[Any] = None,
) -> None:
    """Write one history row from outside the signal handlers.

    For a change that is not a field diff of `TaskMaster` and so has no
    signal to ride on (a delivery link removed, MIP-834). It is `_record`
    on purpose: the same `via` stamping and the same suppression during
    bulk teardown, so such a row reads like every other one.
    """
    _record(
        task=task,
        action_type=action_type,
        field_name=field_name,
        old_value=old_value,
        new_value=new_value,
        metadata=metadata,
        actor=actor,
    )


def update_tasks_recorded(queryset, *, cascade: str, **fields) -> int:
    """`queryset.update(**fields)` that still leaves an audit trail.

    A queryset `.update()` fires no `post_save`, so the cascades that use
    one for speed — a milestone move carrying its subtree, a milestone
    delete detaching its tasks, a sprint push, a project move's riders —
    used to leave nothing in a task's history. This snapshots the tracked
    fields of exactly the rows the update will touch, runs it, and writes
    one row per changed field per task through `_record`, so each row
    carries the triggering request's actor and `via` like any other.

    Rows land on every affected task, not one summary on the root: a
    moved sub-task's own `get_task_history` is where someone asks "who
    moved this". `metadata.cascade` names the operation so the feed (and
    an agent) can tell a carried-along change from a direct edit.

    Returns the update's row count, as `.update()` does.
    """
    # A queryset `.update()` skips `auto_now`, so these rows would look
    # untouched to a browser that syncs "rows changed since my checkpoint"
    # (`getProjectTasks?since=`) and it would never learn of the move or the
    # detach (MIP-936). Stamped here so every cascade that uses this helper
    # reaches other browsers; a caller that passes its own value keeps it.
    fields = {"ts_updated_at": timezone.now(), **fields}
    # Every cascade that rewrites task rows without `post_save` comes through
    # here, so it is the one place the change feed hears about all of them
    # (MIP-970). Where the rows are is read BEFORE the write (the update may
    # change the very column the queryset filters on) and, when the write moves
    # them between projects, again after it: both ends changed.
    #
    # Not under `suppress_task_activity()`: that is the demo workspace teardown,
    # which deletes the rows through the ORM (their own receivers announce it)
    # and exists to be as cheap as one bare UPDATE.
    before = set() if activity_suppressed() else _task_locations(queryset)
    count = _update_tasks_recorded(queryset, cascade=cascade, fields=fields)
    pairs = {(team_id, project_id) for _, team_id, project_id in before}
    if before and fields.keys() & {"project", "project_id", "team", "team_id"}:
        pairs |= {
            (team_id, project_id)
            for _, team_id, project_id in _task_locations(
                TaskMaster.objects.filter(pk__in=[pk for pk, _, _ in before])
            )
        }
    for team_id, project_id in pairs:
        invalidate_project_tasks_cache(team_id, project_id)
    return count


def _task_locations(queryset) -> set[tuple]:
    """`(task pk, team, project)` for the rows of a queryset."""
    return set(queryset.values_list("pk", "team_id", "project_id"))


def _update_tasks_recorded(queryset, *, cascade: str, fields: dict) -> int:
    # `milestone=None` and `milestone_id=None` are the same write; the
    # tracked names are attnames, so map a relation's name onto its column.
    columns = {TaskMaster._meta.get_field(name).attname for name in fields}
    tracked = [f for f in _TRACKED_TASK_FIELDS if f in columns]
    # No cascade writes this column today (a project move leaves custom
    # values where they are), but one that did would otherwise be silent.
    track_custom = "custom_field_values" in columns
    # A cascade that writes `custom_status`, or changes what it has to match (the status or
    # the project), records it and clears the ones left behind, as `save()` does.
    track_status = bool(columns & {"status", "project_id", "custom_status_id"})
    # `_record` would drop the rows anyway under suppression; returning
    # here also skips the snapshot and re-read, which a bulk teardown
    # running this per milestone would otherwise pay for nothing.
    if not (tracked or track_custom or track_status) or activity_suppressed():
        return queryset.update(**fields)
    # Pin the id set first: the update may change the very column the
    # queryset filters on (`filter(milestone=m).update(milestone=None)`).
    ids = list(queryset.values_list("pk", flat=True))
    if not ids:
        return 0
    before = {
        row["pk"]: row
        for row in TaskMaster.objects.filter(pk__in=ids).values(
            "pk",
            "is_init_task",
            *tracked,
            *(["custom_field_values"] if track_custom else []),
            *(["custom_status_id"] if track_status else []),
        )
    }
    count = TaskMaster.objects.filter(pk__in=ids).update(**fields)
    if track_status:
        TaskMaster.objects.filter(pk__in=ids, custom_status__isnull=False).exclude(
            custom_status__category=F("status"), custom_status__project_id=F("project_id")
        ).update(custom_status=None)
    labels: dict[tuple[str, str], Optional[dict]] = {}
    rows: list = []
    for task in TaskMaster.objects.filter(pk__in=ids).select_related("team", "project"):
        old_row = before.get(task.pk)
        if old_row is None or old_row["is_init_task"]:
            continue
        status_label_change = None
        if track_status:
            key = ("custom_status_id", old_row["custom_status_id"], task.custom_status_id)
            if key not in labels:
                labels[key] = _custom_status_change(key[1], key[2])
            status_label_change = labels[key]
        for field in tracked:
            old = _tracked_value(field, old_row[field])
            new = _tracked_value(field, getattr(task, field))
            if old == new:
                continue
            key = (field, json.dumps(_to_jsonable([old, new]), sort_keys=True))
            if key not in labels:
                labels[key] = _metadata_for_change(field, old, new)
            extra = (
                {"customStatus": status_label_change}
                if field == "status" and status_label_change is not None
                else {}
            )
            _record(
                task=task,
                action_type=_FIELD_TO_ACTION[field],
                field_name=field,
                old_value=old,
                new_value=new,
                metadata={**(labels[key] or {}), **extra, "cascade": cascade},
                into=rows,
            )
        if status_label_change is not None and not (
            "status" in tracked and old_row["status"] != task.status
        ):
            _record_custom_status_row(
                task, status_label_change, extra={"cascade": cascade}, into=rows
            )
        if track_custom:
            for change in _custom_field_changes(
                task, old_row["custom_field_values"], task.custom_field_values
            ):
                _record(
                    task=task,
                    **{**change, "metadata": {**change["metadata"], "cascade": cascade}},
                    into=rows,
                )
    _insert_collected(rows)
    moved = columns.intersection(_MEMBERSHIP_FIELDS)
    if moved:
        _refresh_milestone_progress(
            (before[row["pk"]], row)
            for row in TaskMaster.objects.filter(pk__in=ids).values("pk", *_MEMBERSHIP_FIELDS)
            if row["pk"] in before and not before[row["pk"]]["is_init_task"]
        )
    # A queryset update fires no signal, so a cascade that wrote a field the chat card shows
    # (an import's undo marking tasks Deleted) refreshes those cards here (MIP-2483). So does
    # one that moved tasks to another custom status (a delete with a replacement, MIP-2493).
    shown = _CARD_FIELDS.intersection(tracked)
    if "custom_status_id" in columns:
        shown = shown | {"custom_status_id"}
    if shown:
        for pk in _changed_with_a_card(ids, before, shown):
            _schedule_card_refresh(task_id=pk)
    # What a card does not show (a sprint deleted, a milestone moved) still moves an open list.
    if row_only := _ROW_ONLY_FIELDS.intersection(tracked):
        _refresh_open_lists(ids, before, row_only)
    return count


def _refresh_open_lists(ids, before: dict, fields: frozenset) -> None:
    """One list signal per project whose tasks had one of `fields` changed (MIP-3250)."""
    changed: dict = {}
    for row in TaskMaster.objects.filter(pk__in=ids).values("pk", "project_id", *fields):
        old = before.get(row["pk"])
        if old is None or old["is_init_task"] or row["project_id"] is None:
            continue
        if any(row[f] != old[f] for f in fields):
            changed.setdefault(row["project_id"], []).append(row["pk"])
    if changed:
        from origin.services.task_card_post import schedule_list_refresh  # noqa: PLC0415

        for project_id, task_ids in changed.items():
            schedule_list_refresh(project_id, task_ids)


def _changed_with_a_card(ids, before: dict, shown: frozenset) -> list:
    """Of `ids`, the tasks that have a chat card and had one of the `shown` fields change: a bulk
    cascade must not cost a card lookup per row it merely touched."""
    changed = [
        row["pk"]
        for row in TaskMaster.objects.filter(pk__in=ids).values("pk", *shown)
        if row["pk"] in before
        and not before[row["pk"]]["is_init_task"]
        and any(row[f] != before[row["pk"]][f] for f in shown)
    ]
    if not changed:
        return []
    return list(
        Message.objects.filter(task_id__in=changed, is_thread_reply=False, deleted_at__isnull=True)
        .values_list("task_id", flat=True)
        .distinct()
    )


# ---------------------------------------------------------------------------
# TaskMaster — capture pre-save snapshot, diff on post_save
# ---------------------------------------------------------------------------


@receiver(pre_save, sender=TaskMaster)
def task_capture_original(sender, instance: TaskMaster, **kwargs):
    """Stash the row's previous values on the instance so post_save can
    diff. Skip when there's no PK yet (fresh insert) — `created` covers
    that path in post_save."""

    if not instance.pk:
        instance._activity_original = None
        return
    try:
        previous = TaskMaster.objects.get(pk=instance.pk)
    except TaskMaster.DoesNotExist:
        instance._activity_original = None
        return
    instance._activity_original = _snapshot_of(previous)


def _snapshot_of(previous: TaskMaster) -> dict:
    snapshot = {field: getattr(previous, field) for field in _TRACKED_TASK_FIELDS}
    snapshot["is_deleted"] = previous.is_deleted
    # Not audited, but the change feed needs the PREVIOUS team to tell the old
    # location a moved task left (MIP-970).
    snapshot["team_id"] = previous.team_id
    snapshot["content"] = previous.content
    snapshot["links"] = previous.links
    snapshot["custom_field_values"] = previous.custom_field_values
    snapshot["custom_status_id"] = previous.custom_status_id
    # Captured so post_save can recognise the init→real "finalize" save
    # (the moment CreateTaskForm's draft becomes a real task) and treat
    # it as a single creation event instead of a diff of every field.
    snapshot["is_init_task"] = previous.is_init_task
    return snapshot


def announce_unchanged_save(task: TaskMaster, *, update_fields) -> None:
    """Fire `post_save` for a row a bulk write already stored, as `task.save(update_fields=...)`
    would, when none of the values the receivers compare changed.

    `task` must be read after the write. The two `pre_save` receivers of `TaskMaster` each read
    the row again; their snapshots are taken from `task` itself here, which is the same row, so
    the cost does not grow by two queries per task (MIP-2539).
    """
    task._activity_original = _snapshot_of(task)
    task._blocking_prev = {"status": task.status, "is_deleted": task.is_deleted}
    post_save.send(
        sender=TaskMaster,
        instance=task,
        created=False,
        raw=False,
        using=task._state.db,
        update_fields=frozenset(update_fields),
    )


@receiver(post_save, sender=TaskMaster)
def task_record_changes(sender, instance: TaskMaster, created: bool, **kwargs):
    """Emit one CREATED row on insert, otherwise one row per changed
    watched field. `is_deleted` flipping records DELETED / REOPENED
    rather than a generic field diff so the feed reads naturally."""

    # Skip the placeholder rows that empty CreateTaskForm uses; the
    # real audit trail starts when the user actually saves the task.
    if instance.is_init_task:
        return

    if created:
        _record(
            task=instance,
            action_type=TaskActivityActionType.CREATED,
            new_value={
                "title": instance.title,
                "status": instance.status,
                "is_milestone": instance.is_milestone,
            },
        )
        _schedule_task_webhook(instance, created=True)
        automation_engine.offer(instance, AutomationTrigger.CREATED)
        return

    original = getattr(instance, "_activity_original", None)
    if original is None:
        return

    # Finalize transition: the draft row CreateTaskForm has been editing
    # (is_init_task=True) just became a real task. The submit PUT writes
    # every field at once, which would otherwise spam the feed with a
    # "changed X from None" row per field — none of which the user did
    # *after* creating the task. Treat the whole transition as a single
    # creation: emit one CREATED (the init insert was skipped by the
    # guard above, so the task has no CREATED row yet) and stop.
    #
    # The submit PUT also runs follow-up saves on this same instance
    # (the due-date clear, and `_bridge_milestone_to_parent` for
    # milestone/sub-task creation) AFTER is_init_task is already False,
    # so the snapshot check alone can't catch them. Flag the instance so
    # those trailing saves within this request are suppressed too.
    if original.get("is_init_task"):
        _record(
            task=instance,
            action_type=TaskActivityActionType.CREATED,
            new_value={
                "title": instance.title,
                "status": instance.status,
                "is_milestone": instance.is_milestone,
            },
        )
        instance._activity_finalized_creation = True
        # The draft was never announced, so this is the task's `task.created` (MIP-2586).
        _schedule_task_webhook(instance, created=True)
        automation_engine.offer(instance, AutomationTrigger.CREATED)
        return
    if getattr(instance, "_activity_finalized_creation", False):
        # No history for the rest of the finishing save, but the announced task takes it.
        _schedule_task_webhook(instance, created=False)
        return

    # Soft-delete / restore takes precedence over a plain status diff.
    if original.get("is_deleted") != instance.is_deleted:
        _record(
            task=instance,
            action_type=(
                TaskActivityActionType.DELETED
                if instance.is_deleted
                else TaskActivityActionType.REOPENED
            ),
            field_name="is_deleted",
            old_value=original.get("is_deleted"),
            new_value=instance.is_deleted,
        )

    # Description edits are tracked as a single "edited" event, with no diff:
    # comparing BlockNote documents is noisy, and the editor's own autosave
    # (surface `app`) is a stream of tiny changes the live Yjs doc already
    # holds the history of. Its first save over an unattended body is the exception.
    #
    # But an unattended rewrite (the in-app agent, an API key, which is also
    # MCP) replaces the WHOLE body in one write, and after it the row holds
    # only the new text. A mistaken or injected rewrite of a long spec was
    # unrecoverable (MIP-738). So for those surfaces the previous body is kept
    # on the row as `old_value`, and `TaskBodyRestoreView` can put it back.
    # Compared as read, not as stored: the editor writes a tool's body back with its own ids and
    # default props, and that is not an edit (MIP-2806).
    if not same_readable_body(original.get("content"), instance.content):
        keep = _keeps_previous_body(instance, original.get("content")) and isinstance(
            original.get("content"), list
        )
        body_metadata = {"previousBodyKept": True} if keep else {}
        # A restore from the history names the row it put back (MIP-2834), so it can be told
        # from an ordinary edit.
        if (restored_from := getattr(instance, "_restored_from", None)) is not None:
            body_metadata["restoredFrom"] = restored_from
        _record(
            task=instance,
            action_type=TaskActivityActionType.DESCRIPTION,
            field_name="content",
            old_value=original.get("content") if keep else None,
            metadata=body_metadata or None,
        )

    # Only when this save wrote the column: a partial save of an instance loaded before
    # someone else set a custom status must not report it as cleared.
    update_fields = kwargs.get("update_fields")
    status_label_change = (
        _custom_status_change(original.get("custom_status_id"), instance.custom_status_id)
        if update_fields is None or {"custom_status", "custom_status_id"} & set(update_fields)
        else None
    )

    card_changed = False
    row_changed = original.get("links") != instance.links
    for field in _TRACKED_TASK_FIELDS:
        old = _tracked_value(field, original.get(field))
        new = _tracked_value(field, getattr(instance, field))
        if old == new:
            continue
        action = _FIELD_TO_ACTION.get(field)
        if action is None:
            continue
        if field in _CARD_FIELDS or (field == "sprint_id" and instance.is_milestone):
            card_changed = True
        elif field in _ROW_ONLY_FIELDS:
            row_changed = True
        metadata = _metadata_for_change(field, old, new)
        # PR-merge auto-close: the GitHub webhook stashes `_pr_merge_close`
        # on the instance before flipping status to Closed. Tag the status
        # row so the feed attributes it to the merged PR rather than the
        # null actor the unauthenticated webhook produces.
        if field == "status":
            pr_close = getattr(instance, "_pr_merge_close", None)
            if pr_close is not None:
                metadata = {
                    **(metadata or {}),
                    "closedByPrMerge": True,
                    "prUrl": pr_close.get("prUrl"),
                }
            # Dependency-derived Open↔Blocked flip (`sync_blocked_status`):
            # recorded under whoever's request triggered it, so mark it or
            # it reads as that person setting the status by hand.
            if getattr(instance, "_derived_blocked_sync", False):
                metadata = {**(metadata or {}), "derivedFromDependencies": True}
            if status_label_change is not None:
                metadata = {**(metadata or {}), "customStatus": status_label_change}
        row = _record(
            task=instance,
            action_type=action,
            field_name=field,
            old_value=old,
            new_value=new,
            metadata=metadata,
        )
        if field == "status" and new == "Closed" and row is not None:
            # The thread the task was made from hears the close (MIP-1283).
            from origin.services.task_close_notice import post_close_notice

            post_close_notice(instance, row.pk)
        if field == "status" and row is not None:
            # The assignee and the reporter hear a close too, never the person who closed it
            # (MIP-3057). A PR-merge close has no actor. Which statuses tell them is one set.
            from origin.services.task_close_alert import CLOSE_TOLD, notify_task_closed

            if new in CLOSE_TOLD:
                notify_task_closed(
                    instance,
                    closing_activity_id=row.pk,
                    actor_id=row.actor_id,
                    by_pr_merge=getattr(instance, "_pr_merge_close", None) is not None,
                )

    # The card names the project's status (MIP-2493), which can change on its own.
    if status_label_change is not None:
        card_changed = True

    for change in _custom_field_changes(
        instance, original.get("custom_field_values"), instance.custom_field_values
    ):
        row_changed = True
        _record(task=instance, **change)
    if status_label_change is not None and original.get("status") == instance.status:
        _record_custom_status_row(instance, status_label_change)

    # ONE webhook per save, after the whole diff — a subscriber wants
    # "this task changed", not one delivery per column. Emitted here
    # rather than off `Activity` because Activity is recipient-scoped
    # and would fan one event out per person notified.
    new_status = instance.status if original.get("status") != instance.status else None
    _schedule_task_webhook(instance, created=False, status_changed_to=new_status)

    # A bulk write sends one signal for all its rows (`schedule_list_refresh`).
    row_changed = row_changed and not getattr(instance, "_quiet_row_change", False)
    if card_changed or row_changed:
        _schedule_card_refresh(task_id=instance.task_id, push_unchanged=row_changed)
    _refresh_milestone_progress(
        [(original, {f: getattr(instance, f) for f in (*_MEMBERSHIP_FIELDS, "is_deleted")})]
    )

    _offer_automation(instance, original, status_label_change, update_fields)


def _offer_automation(instance, original, status_label_change, update_fields) -> None:
    """The changes of this save an automation rule may react to (MIP-2498). A column the save
    did not write is not a change, however stale the instance."""

    def wrote(*columns) -> bool:
        return update_fields is None or bool(set(columns) & set(update_fields))

    # The automatic Open/Blocked flip is nobody's change.
    if (
        wrote("status", "custom_status", "custom_status_id")
        and not getattr(instance, "_derived_blocked_sync", False)
        and (original.get("status") != instance.status or status_label_change is not None)
    ):
        automation_engine.offer(
            instance,
            AutomationTrigger.STATUS_CHANGED,
            {
                "status_to": instance.status,
                "custom_status_to": instance.custom_status_id,
            },
        )
    if wrote("tags"):
        added = _tag_names(instance.tags) - _tag_names(original.get("tags"))
        if added:
            automation_engine.offer(
                instance, AutomationTrigger.TAG_ADDED, {"tags_added": sorted(added)}
            )
    if wrote("assignee", "assignee_id") and _tracked_value(
        "assignee_id", original.get("assignee_id")
    ) != _tracked_value("assignee_id", instance.assignee_id):
        automation_engine.offer(
            instance,
            AutomationTrigger.ASSIGNEE_CHANGED,
            {"assignee_to": str(instance.assignee_id) if instance.assignee_id else None},
        )


@receiver(pre_save, sender=MilestoneMaster)
def milestone_stash_for_automation(sender, instance: MilestoneMaster, **kwargs):
    """The stored values a milestone automation rule compares with (MIP-2521). Read only when
    the project has a milestone rule."""
    instance._automation_original = None
    if instance.pk is None:
        return
    try:
        # A savepoint, so a failure here cannot poison the writer's transaction.
        with transaction.atomic():
            if not automation_engine.has_milestone_rules(instance.project_id):
                return
            instance._automation_original = (
                MilestoneMaster.objects.filter(pk=instance.pk)
                .values("status", "custom_status_id", "tags", "project_id", "is_deleted")
                .first()
            )
    except Exception:  # noqa: BLE001 - an observer must not fail the milestone write
        _webhook_logger.warning(
            "milestone automation snapshot failed milestone=%s", instance.pk, exc_info=True
        )


@receiver(post_save, sender=MilestoneMaster)
def milestone_offer_automation(sender, instance: MilestoneMaster, created: bool, **kwargs):
    """The changes of this save a milestone rule may react to (MIP-2521). Creation is offered
    by `create_milestone`, assignees by `sync_milestone_assignees`."""
    original = getattr(instance, "_automation_original", None)
    if created or original is None or original["is_deleted"] or instance.is_deleted:
        return
    # The automatic Open/Blocked flip is nobody's change.
    if getattr(instance, "_derived_blocked_sync", False):
        return
    update_fields = kwargs.get("update_fields")

    def wrote(*columns) -> bool:
        return update_fields is None or bool(set(columns) & set(update_fields))

    if wrote("status", "custom_status", "custom_status_id") and (
        original["status"] != instance.status
        # A move drops the old project's label: that is not a status change.
        or (
            original["project_id"] == instance.project_id
            and original["custom_status_id"] != instance.custom_status_id
        )
    ):
        automation_engine.offer_milestone(
            instance,
            AutomationTrigger.STATUS_CHANGED,
            {"status_to": instance.status, "custom_status_to": instance.custom_status_id},
        )
    if wrote("tags"):
        added = _tag_names(instance.tags) - _tag_names(original["tags"])
        if added:
            automation_engine.offer_milestone(
                instance, AutomationTrigger.TAG_ADDED, {"tags_added": sorted(added)}
            )


def _tag_names(tags) -> set:
    if not isinstance(tags, list):
        return set()
    return {str(t["tagName"]) for t in tags if isinstance(t, dict) and t.get("tagName")}


# The columns that say which milestone's progress a task counts in, and whether it counts.
_MEMBERSHIP_FIELDS = ("milestone_id", "parent_task_id", "status")


def _refresh_milestone_progress(changes) -> None:
    """For each `(before, after)` row of a changed task: when it moved into or out of a milestone,
    or was deleted or brought back, refresh that milestone's card (MIP-2570). Rows are dicts of
    `_MEMBERSHIP_FIELDS` (and `is_deleted` where the write can change it); a column a row does
    not carry did not change. No query here: a bulk cascade passes many rows."""
    milestone_ids: set = set()
    parent_task_ids: set = set()
    for before, after in changes:

        def changed(field) -> bool:
            return field in before and field in after and before[field] != after[field]

        # Other status changes rewrite the task's own card, which the open chat already hears.
        gone = changed("is_deleted") or (
            changed("status") and "Deleted" in (before["status"], after["status"])
        )
        for field, ids in (("milestone_id", milestone_ids), ("parent_task_id", parent_task_ids)):
            if gone or changed(field):
                ids.update(row[field] for row in (before, after) if field in row)
    if milestone_ids or parent_task_ids:
        from origin.services.task_card_post import schedule_membership_refresh  # noqa: PLC0415

        schedule_membership_refresh(milestone_ids=milestone_ids, parent_task_ids=parent_task_ids)


def _schedule_card_refresh(*, task_id=None, milestone_id=None, push_unchanged=False) -> None:
    """Bring the chat card up to date once the write commits (MIP-1460); see
    `task_card_post.schedule_refresh`."""
    from origin.services.task_card_post import schedule_refresh  # noqa: PLC0415

    schedule_refresh(task_id=task_id, milestone_id=milestone_id, push_unchanged=push_unchanged)


def _schedule_task_webhook(instance, *, created: bool, status_changed_to=None) -> None:
    """Best-effort: an integration is an observer, and an observer must
    never be able to fail the action it observes."""
    try:
        webhook_enqueue.schedule_task_event(
            instance, created=created, status_changed_to=status_changed_to
        )
    except Exception:  # noqa: BLE001 — never break a task write
        _webhook_logger.warning(
            "task webhook scheduling failed for task=%s", instance.pk, exc_info=True
        )


@receiver(post_delete, sender=TaskMaster)
def task_delete_refreshes_milestone(sender, instance: TaskMaster, **kwargs):
    """A hard delete takes the task out of its milestone's progress (MIP-2570)."""
    if instance.is_init_task:
        return
    from origin.services.task_card_post import schedule_membership_refresh  # noqa: PLC0415

    schedule_membership_refresh(
        milestone_ids=[instance.milestone_id], parent_task_ids=[instance.parent_task_id]
    )


# ---------------------------------------------------------------------------
# TaskComments
# ---------------------------------------------------------------------------


@receiver(post_save, sender=TaskComments)
def comment_record(sender, instance: TaskComments, created: bool, **kwargs):
    """Comment add / edit / soft-delete. Soft-deletes flip `is_deleted`
    on an existing row, which we surface as COMMENT_DELETED so the
    feed mirrors the user's intent."""

    task = instance.task
    if task is None:
        return
    if created:
        action = TaskActivityActionType.COMMENT_ADDED
    else:
        action = (
            TaskActivityActionType.COMMENT_DELETED
            if instance.is_deleted
            else TaskActivityActionType.COMMENT_EDITED
        )
    _record(
        task=task,
        action_type=action,
        field_name="comment",
        metadata={
            "commentId": instance.comment_id,
            "senderId": getattr(instance.sender, "id", None),
        },
    )


def _task_or_none(instance) -> Optional[TaskMaster]:
    """The instance's task, or None if it has already been deleted.

    `instance.task` does NOT return None when the row is gone — it raises
    DoesNotExist, because `task_id` is still set and the descriptor goes
    looking for it. That happens whenever the task is deleted in the same
    cascade as its children, which is exactly what a project delete does now
    that the task subtree CASCADEs.

    Returning None is right rather than merely safe: the audit row we'd write
    is about to be deleted anyway (`TaskActivity.task` is CASCADE), so there is
    nothing to record against a task that no longer exists.

    Mirrors `_milestone_backing_task`, which already guards the same way.
    """
    if getattr(instance, "task_id", None) is None:
        return None
    try:
        return instance.task
    except TaskMaster.DoesNotExist:
        return None


def _going_with_its_task(kwargs) -> bool:
    """Is this row being deleted because its TASK (or project, or team) is?

    Django tells a `post_delete` receiver what started the deletion (`origin`: the
    instance, or the queryset, that `.delete()` was called on). A comment or
    attachment removed by a task, project or team delete has no history worth
    writing: the audit row would be about to cascade away with the task, and
    writing it can leave an orphan the foreign key rejects at COMMIT.

    `_task_or_none` used to be the only guard, and it works by the task row
    already being gone. Whether it is depends on the order Django deletes models
    in, which shifts when ANY model gains a foreign key into the task graph
    (MIP-1351's `TaskProgressFact` did): the comment was then deleted while its
    task and project still existed, and the audit row broke the project delete.
    This does not depend on the order.
    """
    origin = kwargs.get("origin")
    model = origin.model if isinstance(origin, QuerySet) else type(origin)
    return model in (TaskMaster, ProjectMaster, TeamMaster)


@receiver(post_delete, sender=TaskComments)
def comment_record_delete(sender, instance: TaskComments, **kwargs):
    if _going_with_its_task(kwargs):
        return
    task = _task_or_none(instance)
    if task is None:
        return
    _record(
        task=task,
        action_type=TaskActivityActionType.COMMENT_DELETED,
        field_name="comment",
        metadata={
            "commentId": instance.comment_id,
            "senderId": getattr(instance.sender, "id", None),
        },
    )


# ---------------------------------------------------------------------------
# TaskAttachments
# ---------------------------------------------------------------------------


@receiver(post_save, sender=TaskAttachments)
def attachment_record_add(sender, instance: TaskAttachments, created: bool, **kwargs):
    if not created:
        return
    task = instance.task
    if task is None:
        return
    _record(
        task=task,
        action_type=TaskActivityActionType.ATTACHMENT_ADDED,
        field_name="attachment",
        new_value=instance.original_filename or str(instance.attached_file),
        metadata={"attachmentId": instance.attachment_id},
    )


@receiver(post_delete, sender=TaskAttachments)
def attachment_record_remove(sender, instance: TaskAttachments, **kwargs):
    if _going_with_its_task(kwargs):
        return
    task = _task_or_none(instance)
    if task is None:
        return
    _record(
        task=task,
        action_type=TaskActivityActionType.ATTACHMENT_REMOVED,
        field_name="attachment",
        old_value=instance.original_filename or str(instance.attached_file),
        metadata={"attachmentId": instance.attachment_id},
    )


# ---------------------------------------------------------------------------
# MilestoneAssignees — record against the milestone's backing task so
# the milestone preview's Activity tab picks them up alongside everything
# else that targets the backing TaskMaster row.
# ---------------------------------------------------------------------------


def _milestone_backing_task(milestone) -> Optional[TaskMaster]:
    if milestone is None:
        return None
    if getattr(milestone, "task_id", None) is None:
        return None
    try:
        return TaskMaster.objects.get(pk=milestone.task_id)
    except TaskMaster.DoesNotExist:
        return None


@receiver(post_save, sender=MilestoneAssignees)
def milestone_assignee_record_add(sender, instance: MilestoneAssignees, created: bool, **kwargs):
    if not created:
        return
    task = _milestone_backing_task(instance.milestone)
    if task is None:
        return
    _record(
        task=task,
        action_type=TaskActivityActionType.MILESTONE_ASSIGNEE_ADDED,
        field_name="milestone_assignee",
        new_value=getattr(instance.user, "id", None),
        metadata={
            "milestoneId": instance.milestone_id,
            "userName": getattr(instance.user, "username", None),
        },
    )
    _schedule_card_refresh(milestone_id=instance.milestone_id)


@receiver(post_delete, sender=MilestoneAssignees)
def milestone_assignee_record_remove(sender, instance: MilestoneAssignees, **kwargs):
    if _going_with_its_task(kwargs):
        return
    task = _milestone_backing_task(instance.milestone)
    if task is None:
        return
    _record(
        task=task,
        action_type=TaskActivityActionType.MILESTONE_ASSIGNEE_REMOVED,
        field_name="milestone_assignee",
        old_value=getattr(instance.user, "id", None),
        metadata={
            "milestoneId": instance.milestone_id,
            "userName": getattr(instance.user, "username", None),
        },
    )
    _schedule_card_refresh(milestone_id=instance.milestone_id)


# ---------------------------------------------------------------------------
# Task → Google Calendar auto-sync (opt-in per user)
# ---------------------------------------------------------------------------
#
# One-way sync: changes flow App → Google only. Deletions or edits on
# Google never propagate back. Per the v1 product decision, if a user
# deletes the linked event on Google we clear the link on the next 404
# and never re-create.
#
# Calendar API calls are queued from `transaction.on_commit` onto the
# after-save pool (MIP-2731): a rolled-back save syncs nothing, and the
# request does not wait for Google.


def _sync_save(task: TaskMaster) -> None:
    """Persist any link-column mutations made by the sync helpers,
    using `update_fields=LINK_ONLY_FIELDS` so the post_save recursion
    guard short-circuits the re-fire."""
    task.save(update_fields=list(LINK_ONLY_FIELDS))


def _run_upsert(task_pk: int) -> None:
    """on_commit callback — re-fetch the task fresh (the instance in
    the signal closure may be stale by the time the txn commits), do
    the upsert, save link columns if changed."""
    try:
        task = TaskMaster.objects.filter(pk=task_pk).first()
        if task is None or task.due_date is None or task.is_deleted:
            return
        if task.assignee_id is None:
            return
        user = task.assignee
        if not getattr(user, "auto_sync_tasks_to_calendar", False):
            return
        # A removed member still assigned to the task (the remover chose not to unassign it)
        # gets no more updates on their calendar (MIP-1371).
        if task.team_id and not active_team_member_ids(task.team_id, [task.assignee_id]):
            return
        account = get_google_connected_account(user)
        if account is None:
            return
        # Save the model row only when link columns actually changed
        # (a new event was created, or Google returned 404 and we
        # cleared the stale link). A clean "patched" outcome means
        # the columns are already accurate; no save needed.
        if sync_task_event(account, task) in ("created", "cleared"):
            _sync_save(task)
    except Exception as exc:  # pragma: no cover - defensive
        _calendar_logger.warning("auto-sync upsert failed task=%s err=%s", task_pk, exc)


def _run_delete(task_pk: int) -> None:
    """on_commit callback for deletion paths (soft-delete or due_date
    cleared while a link exists). Always tries to clear the link
    columns even if the upstream DELETE fails."""
    try:
        task = TaskMaster.objects.filter(pk=task_pk).first()
        if task is None or not task.linked_calendar_event_id:
            return
        if task.assignee_id is None:
            return
        account = get_google_connected_account(task.assignee)
        if account is None:
            # No account → just clear our pointer; nothing to delete
            # upstream we could touch.
            task.linked_calendar_event_id = None
            task.linked_calendar_id = None
            _sync_save(task)
            return
        if delete_task_event(account, task):
            _sync_save(task)
    except Exception as exc:  # pragma: no cover - defensive
        _calendar_logger.warning("auto-sync delete failed task=%s err=%s", task_pk, exc)


def _queue_calendar(run, task_pk: int) -> None:
    """Run a sync step after commit, off the request thread (MIP-2731). The calendar lane has
    one thread, so within a process two saves of a task do not both create an event."""
    submit = after_save.submit_removal if run is _run_delete else after_save.submit
    transaction.on_commit(lambda: submit(after_save.CALENDAR, f"task:{task_pk}", run, task_pk))


@receiver(post_save, sender=TaskMaster)
def task_auto_sync_to_calendar(sender, instance: TaskMaster, created: bool, **kwargs):
    """Opt-in auto-sync of task changes to the assignee's Google
    Calendar. Toggled per-user via `auto_sync_tasks_to_calendar`.

    Decisions:
      - Recursion guard: when the sync helpers save link columns with
        `update_fields=LINK_ONLY_FIELDS`, the re-fired post_save
        early-returns here so we don't loop.
      - Queue the API call from `on_commit` (see `_queue_calendar`), so
        a rolled-back request doesn't trigger a phantom Google write and
        the request doesn't wait for the Google round-trip.
      - Init-task placeholders never sync — they're empty rows the
        Create Task form uses pre-save.
      - Past-due tasks DO sync on edit (only the backfill endpoint
        filters out past dates).
    """
    update_fields = kwargs.get("update_fields")
    if update_fields and set(update_fields).issubset(set(LINK_ONLY_FIELDS)):
        return
    if instance.is_init_task:
        return
    if instance.assignee_id is None:
        return

    # Soft-delete: drop the upstream event if one exists.
    if instance.is_deleted:
        if instance.linked_calendar_event_id:
            _queue_calendar(_run_delete, instance.pk)
        return

    # No due_date: if a link exists, clear it; otherwise nothing to do.
    if instance.due_date is None:
        if instance.linked_calendar_event_id:
            _queue_calendar(_run_delete, instance.pk)
        return

    # Assignee opt-in check is repeated in `_run_upsert` since the user
    # could toggle off between now and the on_commit callback firing.
    # The short-circuit here is just a cheap defense against queueing
    # an unnecessary callback.
    if not getattr(instance.assignee, "auto_sync_tasks_to_calendar", False):
        return

    _queue_calendar(_run_upsert, instance.pk)


# ---------------------------------------------------------------------------
# Project-tasks response cache invalidation
# ---------------------------------------------------------------------------
#
# Catches every `TaskMaster.save()` / `.delete()` regardless of caller —
# view, agent tool, webhook, or signal-driven sync (e.g. PR-merge
# auto-close, calendar reconciliation). Queryset-level
# `.update(...)` / `.delete()` bypass post_save, so the milestone +
# sprint views that bulk-update task rows still invalidate explicitly.


@receiver(post_save, sender=TaskMaster)
def task_invalidate_project_cache_on_save(
    sender, instance: TaskMaster, created: bool = False, **kwargs
):
    original = getattr(instance, "_activity_original", None)
    if instance.is_init_task and (created or original is None or original.get("is_init_task")):
        # A draft the create form is still editing: no list shows it, so it is
        # no change to announce (the form autosaves it repeatedly). Cleared as
        # before, but not bumped.
        clear_project_tasks_cache(instance.team_id, instance.project_id)
        return
    invalidate_project_tasks_cache(instance.team_id, instance.project_id)
    # A task that MOVED left its old project too. The in-process snapshot
    # `task_capture_original` took before the save knows where it was.
    if original is not None and (
        original.get("project_id") != instance.project_id
        or original.get("team_id") != instance.team_id
    ):
        invalidate_project_tasks_cache(original.get("team_id"), original.get("project_id"))


@receiver(post_delete, sender=TaskMaster)
def task_invalidate_project_cache_on_delete(sender, instance: TaskMaster, **kwargs):
    if instance.is_init_task:
        clear_project_tasks_cache(instance.team_id, instance.project_id)
        return
    invalidate_project_tasks_cache(instance.team_id, instance.project_id)
