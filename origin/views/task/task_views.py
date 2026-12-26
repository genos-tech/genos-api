import base64
import binascii
import json
import logging
import os
from collections import defaultdict
from datetime import datetime, timedelta
from functools import partial

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError

logger = logging.getLogger(__name__)
from django.db import transaction
from django.db.models import (
    Case,
    Count,
    F,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from origin.models.chat.unified_models import Channel, Message
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import *
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import *
from origin.search_engine.purge import purge_task
from origin.search_engine.quota import TASK_CREATE_KEY, increment_usage
from origin.serializers.task.task_serializers import *
from origin.services import (
    automation_engine,
    block_effects,
    message_mention_view,
    realtime_push,
    task_ancestry,
    task_comment_reactions,
    task_presence,
    unified_writer,
)
from origin.services.activity_minimal_card import (
    activities_wire as activities_wire_for_recipients,
)
from origin.services.archive import archived_project_response, archived_task_response
from origin.services.channel_scope import chat_member_q
from origin.services.content_filter import REFUSED_STATUS, check_text
from origin.services.create_correlation import (
    KIND_ATTACHMENT,
    KIND_COMMENT,
    KIND_TASK,
    create_once,
)
from origin.services.custom_fields import refuse_changed_values, sanitize_custom_field_values
from origin.services.live_projects import not_in_gone_project
from origin.services.mention_extractor import (
    extract_mention_group_ids,
    extract_mentioned_user_ids,
)
from origin.services.milestone_manage import (
    lock_live_milestone,
    row_save_changes,
    update_milestone,
)
from origin.services.project_statuses import (
    StatusError,
    is_same_status_id,
    pick_custom_status,
)
from origin.services.task_assignment_notice import (
    notify_milestone_assigned,
    notify_task_assigned,
)
from origin.services.task_attachment_manage import (
    add_attachment,
    delete_attachment,
    next_attachment_id,
)
from origin.services.task_cache import (
    get_cached_project_tasks,
    invalidate_for_task,
    invalidate_project_tasks_cache,
    project_tasks_version,
    set_cached_project_tasks,
)
from origin.services.task_card_post import post_task_created_card
from origin.services.task_collaborators import (
    collaborators_prefetch,
    refuse_new_people,
    sync_task_collaborators,
)
from origin.services.task_collaborators import may_name_person as _may_name_person
from origin.services.task_collaborators import people_allowed_on as _people_allowed_on
from origin.services.task_comment_fanout import fan_out_task_comment, task_team_id
from origin.services.task_comment_ids import next_task_comment_id
from origin.services.task_comment_manage import lock_live_comment, soft_delete_comment
from origin.services.task_dependency_loops import path_along_blocks
from origin.services.task_milestone_move import (
    bridge_milestone_to_parent as _bridge_milestone_to_parent,
)
from origin.services.task_milestone_move import (
    cascade_tree_position_to_subtasks as _cascade_tree_position_to_subtasks,
)
from origin.services.task_number_alias import remember_numbers
from origin.services.task_progress import progress_at
from origin.services.task_project_move import (
    collect_descendant_task_ids as _collect_descendant_task_ids,
)
from origin.services.task_project_move import (
    relocate_task_satellites,
    relocate_tasks,
    reporters_outside_destination,
    task_move_assignee_problem,
)
from origin.services.task_reparent import is_nested_task as _is_nested_task
from origin.services.task_reparent import normalize_task_id as _normalize_task_id
from origin.services.task_reparent import parent_implied_milestone as _parent_implied_milestone
from origin.services.task_reparent import payload_contradicts_tree as _payload_contradicts_tree
from origin.services.task_reparent import reparent_task as _reparent_task
from origin.services.task_status_scope import (
    BadStatuses,
    count_statuses,
    parse_statuses,
    scope_rows,
)
from origin.services.task_status_values import FINISHED_STATUSES, status_value_error
from origin.services.thread_link import (
    THREAD_NOT_FOUND,
    find_thread_link_conflict,
    thread_link_is_unreadable,
)
from origin.services.throttles import BatchReadThrottle, with_defaults
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.public.mcp.via_privacy import via_for_viewer
from origin.views.utils.batch_limits import MAX_MENTIONS_PER_COMMENT, check_batch_size
from origin.views.utils.forged_fields import refuse_forged_fields, stored_values
from origin.views.utils.incremental import (
    build_delta_response,
    capture_server_time,
    check_since,
)
from origin.views.utils.mention_handler import (
    author_mention_ids,
    extractMentionedUsers,
    mention_delta_for_viewer,
    mention_ids_filter,
    mention_reader,
    mentions_in_tables,
    resolve_group_members,
    resolve_mentions,
)
from origin.views.utils.mention_membership import non_member_mentions
from origin.views.utils.quota_guards import check_monthly_creation_quota
from origin.views.utils.request_validators import (
    as_int,
    as_uuid,
    body_object,
    missing_fields,
    refuse_unsafe_link_urls,
    require_fields,
    validate_request_data,
    validate_request_user,
)
from origin.views.utils.scope_guards import (
    can_access_task,
    is_guest,
    is_project_member,
    is_team_member,
    reachable_project_ids,
    require_team_member_or_response,
)
from origin.views.utils.upload_validation import check_attachment_upload

from .common_color import EFFORT_LEVEL_COLOR_MAP, PRIORITY_COLOR_MAP, status_color

# Columns of a task that `PUT /task/` never takes from the body (MIP-1018).
# The app's full save and the partial callers (diagram, board) send none of
# them: the server soft-deletes through DELETE, numbers tasks itself, derives
# the mention list from `content`, and the calendar sync owns the link ids.
TASK_SERVER_OWNED_FIELDS = (
    "is_deleted",
    "is_milestone",
    "project_task_number",
    "mentioned_user_ids",
    "linked_calendar_event_id",
    "linked_calendar_id",
)


def _cascade_project_to_subtasks(root_task_id, project_id, team_id) -> int:
    """Move a task's descendants into `project_id` alongside it. Returns how many task notes lost
    their author's Owner row to it (`relocate_tasks`).

    A task's identity is project-scoped — its `<CODE>-<n>` display id,
    the per-project task list, milestone rollups — so children left
    behind keep the old project's ids and keep showing in the old
    project's table under a parent that is no longer there.

    `team_id` rides along because the destination project may be owned by
    ANOTHER team (an externally shared project), and the task list is read
    with both columns. See `origin/services/task_project_move.py` for the
    rest of what a move has to carry.

    Only descendants are touched. If the moved task itself has a parent,
    that parent stays behind and the cross-project edge survives — see
    the caller.
    """
    return relocate_tasks(
        _collect_descendant_task_ids(root_task_id),
        project_id=project_id,
        team_id=team_id,
    )


def _status_refusal(exc: StatusError) -> Response:
    return Response({"error": exc.message, "code": exc.code, **exc.extra}, status=exc.status)


def _no_task():
    """The answer for a task the caller cannot reach.

    Identical to a missing task's, so walking the id space (a
    `BigAutoField`) tells nobody which tasks exist.
    """
    return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)


def _no_comment():
    """The answer for a comment that is missing, deleted or another task's."""
    return Response({"error": "Comment not found."}, status=status.HTTP_404_NOT_FOUND)


def _thread_not_found():
    """One answer for a thread that is missing, someone else's, in another team or a message
    of a different chat: the refusal cannot tell a caller which of them it was."""
    return Response({"error": THREAD_NOT_FOUND}, status=status.HTTP_404_NOT_FOUND)


def _refuse_read_only_link_targets(body, user_id, task=None):
    """The refusal when a save files the task under a milestone or parent of a project that is
    archived or that the caller may only view (MIP-2571), else None. The task's own project is
    checked by the caller; a value the task already has is no change. Only a project the caller is
    on is asked about, so the answer says nothing about anyone else's."""
    from origin.models.task.milestone_models import MilestoneMaster

    for key, model, pk in (
        ("milestone", MilestoneMaster, "milestone_id"),
        ("parent_task_id", TaskMaster, "task_id"),
        ("root_task_id", TaskMaster, "task_id"),
    ):
        raw = body.get(key)
        current = f"{key}_id" if key == "milestone" else key
        if raw in (None, "", "null") or (task and str(raw) == str(getattr(task, current, None))):
            continue
        try:
            project_id = model.objects.filter(**{pk: raw}).values_list("project_id", flat=True)[:1]
            project_id = next(iter(project_id), None)
        except (DjangoValidationError, TypeError, ValueError):
            continue
        if task and project_id == task.project_id:
            continue
        if is_project_member(project_id, user_id) and (
            res := archived_project_response(project_id)
        ):
            return res
    return None


def _refuse_unreachable_task_links(request, project):
    """A 400 if the create payload names anything the caller cannot use.

    The people on the task have to be people who could be put on it, the
    milestone and sprint have to be the project's own, and the parent and
    root it hangs from have to be tasks the caller can open. Otherwise a
    create could graft a task onto another tenant's milestone or tree, or
    name a stranger as the reporter, which is the person the task says
    wrote it.

    The parent is held to reach, not to the project: a parent edge that
    crosses projects is legitimate (a move leaves one behind, and the
    diagram files a sub-task under its own project whatever the node's).
    """
    if res := refuse_unsafe_link_urls(request.data.get("links")):
        return res

    for key in ("assignee", "reporter"):
        person = request.data.get(key)
        if person in (None, "") or str(person) == str(request.user.id):
            continue
        if not _may_name_person(project, person):
            return Response(
                {"error": f"`{key}` is not a member of this project or its team."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    from origin.models.task.milestone_models import MilestoneMaster
    from origin.models.task.sprint_models import Sprint

    for key, model, pk in (
        ("milestone", MilestoneMaster, "milestone_id"),
        ("sprint", Sprint, "sprint_id"),
    ):
        raw = request.data.get(key)
        if raw in (None, "", "null"):
            continue
        try:
            found = model.objects.filter(**{pk: raw, "project_id": project.project_id}).exists()
        except (DjangoValidationError, TypeError, ValueError):
            found = False
        if not found:
            return Response(
                {"error": f"`{key}` is not in this project."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    for key in ("parent_task_id", "root_task_id"):
        raw = request.data.get(key)
        if raw in (None, "", "null"):
            continue
        if not can_access_task(_normalize_task_id(raw), request.user.id):
            return Response(
                {"error": f"`{key}` is not a task you can open."},
                status=status.HTTP_400_BAD_REQUEST,
            )
    return None


# The body fields a task create must carry (the key, not a value: `due_date` may be null).
TASK_CREATE_REQUIRED = (
    "assignee",
    "reporter",
    "title",
    "priority",
    "effort_level",
    "status",
    "content",
    "due_date",
    "links",
    "tags",
    "is_init_task",
)


# Everything of a full save that belongs to the project it was read in: a stale one drops these
# (MIP-2524). The move already cleared the milestone, sprint, parent and tags, and pruned the
# collaborators.
_PROJECT_SCOPED_SAVE_FIELDS = frozenset(
    {
        "project",
        "team",
        "milestone",
        "sprint",
        "parent_task_id",
        "root_task_id",
        "tags",
        "custom_field_values",
        "custom_status",
        "collaborators",
    }
)


def _is_stale_project_echo(task, data) -> bool:
    """True when this save re-sends the project its copy was loaded in (`base_project`) and
    the task has since moved elsewhere (MIP-2524): the person did not pick that project, so it
    is not a move. A client that sends no `base_project` is taken at its word, as before."""
    base, requested = data.get("base_project"), data.get("project")
    if base in (None, "") or requested in (None, "") or task.is_init_task:
        return False
    return str(requested) == str(base) and str(requested) != str(task.project_id)


def _refuse_milestone_row_move(milestone, project_changed, milestone_id, new_parent_id):
    """Why a task save may not move a milestone's row (MIP-3193), or None."""
    if project_changed:
        return "Move a milestone to another project from the milestone itself."
    if milestone_id not in (None, "", "null") and str(milestone_id) != str(milestone.milestone_id):
        return "A milestone can't be put into another milestone."
    if new_parent_id is not None:
        return "A milestone can't be moved under a task."
    return None


def _created_task_response(request, task, row, *, team_id, newly_mentioned):
    """The answer of a task create, from the stored task and its serialized `row`."""
    # A guest is told only of the people mentioned directly (MIP-2798).
    shown = mention_ids_filter(team_id=team_id, viewer_id=request.user.id, body=task.content)
    newly_mentioned = shown(newly_mentioned)
    task_row = dict(row)
    task_row["mentioned_user_ids"] = shown(task_row["mentioned_user_ids"])
    return Response(
        {
            # Mirror the PUT handler and surface the computed
            # `display_id` ("<code>-<n>") alongside the serialized
            # fields. TaskMasterSerializer uses `fields="__all__"`
            # on a ModelSerializer so it only emits DB columns, not
            # @property values. Without this, a single-POST create
            # (createQuickTask / the table's inline quick-add row)
            # has no displayId to show, so the new row flashes the
            # raw "#<id>" until the next REST refetch overwrites it.
            # `task` carries the project_task_number the post-save
            # signal assigned during `.save()`.
            "task": {**task_row, "displayId": task.display_id},
            "newly_mentioned_user_ids": newly_mentioned,
            # On create there's no prior set; `all` equals `newly`
            # and `removed` is empty. Returning the keys keeps the
            # frontend response shape identical to PUT.
            "all_mentioned_user_ids": newly_mentioned,
            "removed_user_ids": [],
        },
        status=status.HTTP_201_CREATED,
    )


def _replay_task(request, task_id):
    """The task an earlier create with this id made, if the caller can still open it."""
    if not can_access_task(task_id, request.user.id):
        return None
    task = TaskMaster.objects.select_related("project").get(task_id=task_id)
    row = TaskMasterSerializer(task).data
    # The app tells mentioned people from this answer, and it sends a create again only when the
    # first answer did not arrive: so the answer names them, as the first one did.
    return _created_task_response(
        request,
        task,
        row,
        team_id=task.project.team_id if task.project else task.team_id,
        newly_mentioned=row["mentioned_user_ids"],
    )


class TaskMasterView(AuthenticatedAPIView):
    def post(self, request):
        """Create a task. With `correlation_id` (a UUID) the same request can be sent again: the
        answer is the task the first one made (`services/create_correlation`)."""
        return create_once(request, KIND_TASK, replay=_replay_task, create=self._create)

    def _create(self, request, correlation):
        # Tier quota: monthly task-creation cap. Charged to the
        # authenticated creator (not the `reporter` field). Note the
        # create-form bootstrap row (`is_init_task`) is a real create
        # and charges a unit — deleting it later doesn't refund.
        # The project decides who can open the task, so the caller has to
        # be on it. `align_team_to_object` already moves `team` onto the
        # project's own team, but only for a caller who reaches the
        # project; anyone else kept the team they named, and the row was
        # filed into a stranger's project all the same.
        body = body_object(request)
        project_id = body.get("project")
        project = None
        if is_project_member(project_id, request.user.id, live_only=True):
            project = ProjectMaster.objects.filter(project_id=project_id).first()
        if project is None:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        # An archived project takes no new tasks (MIP-1693). After the membership check (MIP-1884:
        # a stranger must not learn the archive state) and before the quota, so nothing is charged.
        if res := archived_project_response(project.project_id):
            return res
        if res := check_monthly_creation_quota(request.user.id, TASK_CREATE_KEY, "task_create"):
            return res

        if res := _refuse_unreachable_task_links(request, project):
            return res
        if res := _refuse_read_only_link_targets(body, request.user.id):
            return res

        # Two-way bridge between `milestone` and `parent_task_id`:
        #   1. If the client passes a `milestone` id and no
        #      `parent_task_id`, promote the milestone's backing task
        #      to be the parent (so the table nests the new task
        #      beneath the milestone row).
        #   2. If the client passes a `parent_task_id` that points at a
        #      milestone's backing task, derive `milestone` from that
        #      parent so the new task carries its own milestone link
        #      (used by aggregations / sprint analytics that key off
        #      `milestone_id`). This is the path the milestone preview
        #      "+ Task" button takes.
        from origin.models.task.milestone_models import MilestoneMaster

        milestone_id = request.data.get("milestone")
        parent_task_id = request.data.get("parent_task_id", None)
        if milestone_id and parent_task_id in (None, "", "null"):
            try:
                m = MilestoneMaster.objects.select_related("task").get(
                    milestone_id=milestone_id, is_deleted=False
                )
                if m.task_id is not None:
                    parent_task_id = m.task_id
            except Exception:
                pass
        elif parent_task_id not in (None, "", "null") and not milestone_id:
            try:
                parent = MilestoneMaster.objects.filter(
                    task_id=parent_task_id, is_deleted=False
                ).first()
                if parent is not None:
                    milestone_id = parent.milestone_id
                else:
                    # Deeper inference: the parent task isn't a
                    # milestone backing task, but it might itself live
                    # inside a milestone (e.g. Milestone -> Task A ->
                    # Sub-task B). Inherit the milestone link so the
                    # new sub-task still belongs to the milestone for
                    # filtering / aggregates.
                    from origin.models.task.task_models import TaskMaster

                    parent_task = (
                        TaskMaster.objects.filter(task_id=parent_task_id)
                        .only("milestone_id")
                        .first()
                    )
                    if parent_task is not None and parent_task.milestone_id is not None:
                        milestone_id = parent_task.milestone_id
            except Exception:
                pass

        milestone_overridden = False
        # A new task cannot be filed in a milestone its parent is not in
        # (MIP-1168): where it hangs decides, as in the PUT. The form sends the
        # parent's own milestone, so this only changes a payload that
        # contradicts itself.
        if milestone_id and parent_task_id not in (None, "", "null"):
            parent_found, implied_milestone_id = _parent_implied_milestone(
                _normalize_task_id(parent_task_id)
            )
            if parent_found and implied_milestone_id != _normalize_task_id(milestone_id):
                milestone_id = implied_milestone_id
                milestone_overridden = True

        # Derive the sprint from the (possibly inferred) milestone so a
        # newly created task always lands in the same sprint bucket as
        # its milestone. The frontend doesn't expose a direct sprint
        # picker on tasks today; sprint is purely a milestone roll-up
        # in the current UX, so we ignore any explicit `sprint` in the
        # payload when a milestone is in scope. When no milestone is
        # in scope we fall back to whatever the client sent (kept for
        # any legacy callers), defaulting to None.
        sprint_id = request.data.get("sprint")
        if milestone_id:
            try:
                m_for_sprint = MilestoneMaster.objects.only("sprint_id").get(
                    milestone_id=milestone_id, is_deleted=False
                )
                sprint_id = m_for_sprint.sprint_id
            except MilestoneMaster.DoesNotExist:
                sprint_id = None
        elif milestone_overridden:
            # The parent is in no milestone, so the task is in none and has no sprint.
            sprint_id = None

        # Build the create payload. A missing required field is a client
        # error: a 400 naming the first one missing, not a KeyError 500. Presence,
        # not value: `due_date` is sent as `null` for "no date".
        if absent := missing_fields(body, *TASK_CREATE_REQUIRED):
            return Response(
                {"error": f"Missing required field: {absent[0]}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if message := status_value_error(body["status"]):
            return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)
        data = {
            # The project's team, whatever the payload said: a task
            # filed under one team's project and another team's id is
            # invisible to the project's own task list.
            "team": project.team_id,
            "project": project.project_id,
            "chat_type": request.data.get("chat_type", None),
            "chat_id": request.data.get("chat_id", None),
            "thread_id": request.data.get("thread_id", None),
            "milestone": milestone_id,
            "sprint": sprint_id,
            "parent_task_id": parent_task_id,
            # Never taken from the client: a task's root is a consequence of
            # where it hangs, and `set_root_task_id` derives it from the
            # parent once the row exists (it skips a row that already has
            # one). A browser holding a stale tree used to store its stale
            # root for good (MIP-1026).
            "root_task_id": None,
            "assignee": body["assignee"],
            "reporter": body["reporter"],
            "title": body["title"],
            "priority": body["priority"],
            "priority_code": 0,
            "effort_level": body["effort_level"],
            "effort_level_code": 0,
            "status": body["status"],
            "status_code": 0,
            "content": body["content"],
            "due_date": body["due_date"],
            "start_date": request.data.get("start_date"),
            "links": body["links"],
            "tags": body["tags"],
            "is_init_task": body["is_init_task"] == True,
        }

        # Per-project custom field values. Optional — quick-add and the
        # bootstrap `is_init_task` POST never send the key; those rows
        # store NULL (read back as {}).
        raw_custom_values = request.data.get("custom_field_values")
        cleaned_values = None
        if raw_custom_values is not None:
            cleaned_values = sanitize_custom_field_values(raw_custom_values)
            if cleaned_values is None:
                return Response(
                    {"error": "custom_field_values must be an object."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        if message := refuse_changed_values(raw_custom_values, cleaned_values, {}, project):
            return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)
        data["custom_field_values"] = cleaned_values

        # The project's own label for the status (MIP-2492). Picking one picks its category,
        # which then wins over an "Open" the form filled in; any other status contradicts it.
        if request.data.get("custom_status") not in (None, ""):
            try:
                row, implied = pick_custom_status(
                    project.project_id,
                    request.data.get("custom_status"),
                    current_id=None,
                    current_status="Open",
                    requested_status=data["status"],
                )
            except StatusError as exc:
                return _status_refusal(exc)
            data["custom_status"] = row.status_id
            data["status"] = implied or data["status"]

        # The thread has to be one the writer can read, judged before the
        # one-task-per-thread answer below so that answer (which names the other
        # task) is never given to someone outside the chat (MIP-1314).
        if thread_link_is_unreadable(
            request.user.id, data["team"], data.get("chat_id"), data.get("thread_id")
        ):
            return _thread_not_found()

        # One task per chat thread. The frontend hides its "Create task"
        # action once a thread has a task, but that gate is client state —
        # stale menus / concurrent members can still submit a second one.
        conflict_task_id = find_thread_link_conflict(
            data["team"], data.get("chat_id"), data.get("thread_id")
        )
        if conflict_task_id is not None:
            return Response(
                {
                    "error": "This thread is already linked to a task.",
                    "code": "thread_already_has_task",
                    "existing_task_id": conflict_task_id,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # A body is text, a list of blocks or an object. A number or `true` was a TypeError
        # (500) in the mention walk below.
        if body["content"] is not None and not isinstance(body["content"], (str, list, dict)):
            return Response(
                {"error": "content must be a list of blocks."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        newly_mentioned_user_ids = []
        if body["content"] is not None:
            extract_user_handler = extractMentionedUsers()
            extract_user_handler.extract(body["content"])
            # Merge direct user mentions with members of any mentioned
            # groups. Dedupe via set so a user reachable both ways gets
            # one entry; downstream notification fan-out then sends
            # exactly one notification.
            user_set = resolve_mentions(
                extract_user_handler.mentioned_user_ids,
                extract_user_handler.mentioned_group_ids,
                team_id=project.team_id,
            )
            newly_mentioned_user_ids = list(user_set)
            data["mentioned_user_ids"] = newly_mentioned_user_ids

        # `project_task_number` is auto-assigned by the post-save signal
        # on TaskMaster, but the DRF serializer's `__all__` still requires
        # it in the input dict — pass None and let the signal claim a
        # number atomically once the row exists.
        data["project_task_number"] = None

        serializer = TaskMasterSerializer(data=data)
        if serializer.is_valid():
            with correlation.atomic():
                correlation.take()
                serializer.save()
                # Collaborators ride outside the serializer (M2M) — set them
                # once the row exists. Absent key => no collaborators. Anyone who could not open
                # the task is left out (MIP-1567): its assignee and reporter can, a teammate who
                # is not on the project cannot.
                sync_task_collaborators(
                    serializer.instance,
                    _people_allowed_on(
                        project,
                        request.data.get("collaborators"),
                        (request.data.get("assignee"), request.data.get("reporter")),
                    ),
                )
                correlation.done(serializer.instance.task_id, serializer.instance.team_id)
            increment_usage(str(request.user.id), TASK_CREATE_KEY)
            # Drop the project-tasks cache so the next sidebar fetch
            # sees the new row. `data["team"]` / `data["project"]` are
            # the FK target values (team_id / project_id, given the
            # `to_field` settings on TaskMaster).
            invalidate_project_tasks_cache(data.get("team"), data.get("project"))
            # A one-request create (quick add, diagram sub-task, to-do to task) is the whole
            # create, so its project-chat card is posted here (MIP-2483). The create form's
            # scaffold row gets its card when the form's PUT finalizes it.
            if not serializer.instance.is_init_task:
                post_task_created_card(serializer.instance, actor_id=request.user.id)
            return _created_task_response(
                request,
                serializer.instance,
                serializer.data,
                team_id=project.team_id,
                newly_mentioned=newly_mentioned_user_ids,
            )

        error = serializer.errors
        return Response(error, status=status.HTTP_400_BAD_REQUEST)

    def put(self, request):
        from origin.models.task.milestone_models import MilestoneMaster

        try:
            task_id = request.data.get("task_id")
            if task_id is None:
                return Response(
                    {"error": "task_id is required."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # A soft-deleted task is not there for a save: it answers as a missing one does
            # (MIP-1572), `can_access_task` below refuses it the same way for anyone else.
            # A task of a soft-deleted project reads the same way (MIP-1621).
            task = TaskMaster.objects.filter(not_in_gone_project()).get(
                task_id=task_id, is_deleted=False
            )
        except TaskMaster.DoesNotExist:
            return Response(
                {"error": "Task not found to delete."}, status=status.HTTP_404_NOT_FOUND
            )

        # `task_id` is a sequential integer straight off the request body
        # and, until this check, the ONLY thing that resolved the target.
        # Any authenticated user could walk the id space and rewrite any
        # task in any project of any team. 404 rather than 403 so the id
        # space isn't a task-existence oracle.
        if not can_access_task(task_id, request.user.id):
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
        # An archived project is read-only until its owner restores it (MIP-1693).
        if res := archived_task_response(task_id):
            return res

        # After the access check, so a stranger learns nothing about the task;
        # before anything is read or written, so a refused link changes nothing.
        if res := refuse_unsafe_link_urls(request.data.get("links")):
            return res

        # A copy older than a move must not move the task back (MIP-2524): drop what it holds of
        # the project it was read in, keep the rest of the edit, and tell the app to reload.
        data = request.data
        stale_project = _is_stale_project_echo(task, data)
        if stale_project:
            logger.info("task PUT %s: stale project in a save, not moving", task_id)
            data = {k: v for k, v in data.items() if k not in _PROJECT_SCOPED_SAVE_FIELDS}
        if res := _refuse_read_only_link_targets(data, request.user.id, task):
            return res

        # MIP-2391: a status this save sets must be one of the six; restating the stored one passes.
        if data.get("status") is not None and (
            message := status_value_error(data.get("status"), task.status)
        ):
            return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)

        update_data = data.copy()

        # A save may only restate these as they are. `is_deleted: true` used to
        # soft-delete the task without the delete endpoint's checks and cleanup,
        # and `project_task_number` could be set to collide or skip. Refused when
        # different, and dropped either way so the serializer never sees them.
        # `is_init_task` is the create form's scaffold flag: the finalize PUT
        # clears it (False is always fine), but nothing turns a real task into a
        # scaffold, which hides it from every list.
        server_owned = stored_values(task, TASK_SERVER_OWNED_FIELDS)
        if not task.is_init_task:
            server_owned["is_init_task"] = False
        if res := refuse_forged_fields(data, server_owned):
            return res
        for field in TASK_SERVER_OWNED_FIELDS:
            update_data.pop(field, None)

        # Capture the milestone change intent BEFORE the None-strip
        # below: an explicit `milestone: null` in the payload means
        # "clear the link", which we must distinguish from "key
        # absent" (no change). The bridge below runs after
        # serializer.save() and writes parent_task_id / root_task_id /
        # milestone_id directly so the None-strip can keep its current
        # behavior for every other field.
        milestone_in_request = "milestone" in data
        requested_milestone_id = data.get("milestone") if milestone_in_request else None

        # Get parent task id from request data.
        #
        # A parent change is a MOVE within the hierarchy — it decides
        # which milestone the task belongs to and which chain it roots
        # at — so the old value is captured here, before
        # `serializer.save()` overwrites it and makes the comparison
        # impossible. Normalized because callers send the id as both a
        # number and a string, and `"12" != 12` would read as a move.
        parent_in_request = "parent_task_id" in data
        parent_task_id = _normalize_task_id(data.get("parent_task_id"))
        parent_changed = parent_in_request and parent_task_id != task.parent_task_id

        # A task can't hang under itself or under one of its own
        # descendants. The payload names an arbitrary task id, and a
        # cycle would strand that whole sub-tree outside every tree walk
        # in the product — milestone rollups, the diagram's BFS, the
        # cascade below — leaving no surface able to reach it and undo
        # the move.
        if parent_changed and parent_task_id is not None:
            if parent_task_id == task.task_id or parent_task_id in _collect_descendant_task_ids(
                task.task_id
            ):
                return Response(
                    {"error": "A task cannot be moved under itself or one of its own sub-tasks."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Same "key absent vs explicit null" trap for `due_date`: the
        # frontend sends `due_date: null` when the user picks TBD, but
        # the None-strip below would silently drop the key and the
        # serializer would never clear the column. Capture the intent
        # here, then re-write the field directly after `serializer.save()`
        # so the rest of the request can keep flowing through the
        # existing strip-then-save path. We treat the empty string the
        # same as null because some legacy callers ship `""` instead.
        clear_due_date = "due_date" in data and data.get("due_date") in (None, "")

        # `start_date` is the same trap with the same answer (MIP-912): the
        # strip below dropped `start_date: null`, so the app's Clear button
        # never persisted. Key absent still means "leave it". The caller
        # must therefore send null only for a real clear: the app's full
        # save used to send `start_date: null` for any object that did not
        # carry the field, which is why its fix ships first.
        clear_start_date = "start_date" in data and data.get("start_date") in (
            None,
            "",
        )

        # `custom_status` (MIP-2492): a value other than the stored one is a pick, an explicit
        # null a clear; a full save restating the stored one says nothing (`TaskMaster.save`
        # drops it when the status has moved on).
        custom_status_picked = "custom_status" in data and not is_same_status_id(
            data.get("custom_status"), task.custom_status_id
        )

        # Remove None values from the update_data
        for key, val in data.items():
            if val is None:
                update_data.pop(key, None)

        # The strip leaves `""` in place and the serializer's DateField
        # rejects it as a malformed date, so a clear never reaches it.
        if clear_start_date:
            update_data.pop("start_date", None)

        # Collaborators are a M2M synced explicitly after serializer.save()
        # (see below) — pop them AFTER the None-strip so the fields="__all__"
        # serializer doesn't also try to own the relation. Ordering matters:
        # `collaborators: null` is removed by the strip loop above (which
        # pop()s with no default), so popping here first would double-pop
        # that key and KeyError. `pop(..., None)` also no-ops when the strip
        # already removed it. The original value is still read from
        # `data` below, so "absent vs [] vs list" intent survives.
        update_data.pop("collaborators", None)

        # Shape-validate custom field values before they reach the
        # serializer (JSONField accepts anything). Key-absent = leave
        # the stored map untouched; a dict (incl. {}) REPLACES it —
        # the client always sends the complete map, mirroring tags.
        if "custom_field_values" in update_data:
            cleaned_values = sanitize_custom_field_values(update_data["custom_field_values"])
            if cleaned_values is None:
                return Response(
                    {"error": "custom_field_values must be an object."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # What the values MEAN, for the ones that changed: judged against
            # the project the task ends up in (MIP-913).
            values_project = task.project
            if update_data.get("project") not in (None, "") and str(update_data["project"]) != str(
                task.project_id
            ):
                values_project = (
                    ProjectMaster.objects.filter(
                        project_id=update_data["project"], is_deleted=False
                    ).first()
                    or values_project
                )
            if message := refuse_changed_values(
                data.get("custom_field_values"),
                cleaned_values,
                task.custom_field_values,
                values_project,
            ):
                return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)
            update_data["custom_field_values"] = cleaned_values

        # A link this PUT changes has to name a chat the writer can read (MIP-1314), and
        # is judged before the one-task-per-thread answer for the same reason as in the POST.
        # A link that is already there and sent back unchanged is not judged again: a writer
        # who has since left the chat still saves the task.
        if any(
            update_data.get(key) and str(update_data[key]) != str(getattr(task, key) or "")
            for key in ("chat_id", "thread_id")
        ) and thread_link_is_unreadable(
            request.user.id,
            task.team_id,
            update_data.get("chat_id") or task.chat_id,
            update_data.get("thread_id") or task.thread_id,
        ):
            return _thread_not_found()

        # One task per chat thread. Enforced only when this PUT *claims*
        # a (new) thread linkage — the create-form finalize path — so
        # ordinary edits that re-send their existing linkage (or legacy
        # rows that share a thread from the pre-guard era) keep saving.
        if update_data.get("thread_id") and str(update_data.get("thread_id")) != str(
            task.thread_id or ""
        ):
            conflict_task_id = find_thread_link_conflict(
                task.team_id,
                update_data.get("chat_id") or task.chat_id,
                update_data.get("thread_id"),
                exclude_task_id=task.task_id,
            )
            if conflict_task_id is not None:
                return Response(
                    {
                        "error": "This thread is already linked to a task.",
                        "code": "thread_already_has_task",
                        "existing_task_id": conflict_task_id,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        newly_mentioned_user_ids = []
        all_mentioned_user_ids = []
        removed_user_ids = []
        if "content" in update_data:
            extract_user_handler = extractMentionedUsers()
            extract_user_handler.extract(update_data["content"])
            # Same dedupe-merge as the POST path: direct user mentions
            # plus expanded group members.
            full_mentioned = resolve_mentions(
                extract_user_handler.mentioned_user_ids,
                extract_user_handler.mentioned_group_ids,
                team_id=task.team_id,
            )
            update_data["mentioned_user_ids"] = list(full_mentioned)

            current_mentioned_user_ids = task.mentioned_user_ids if task.mentioned_user_ids else []
            prev_set = set(current_mentioned_user_ids)
            # Only for what is new: a retraction goes by the stored set alone.
            in_tables = mentions_in_tables(task.content, team_id=task.team_id)
            # `newly` drives the per-user broadcast loop (real-time toasts);
            # `all` is what gets written to the ActivityFact row so prior
            # recipients keep their feed entry on next reload; `removed`
            # lets the handler delete the row when the body has zero
            # mentions left. Keeping all three explicit avoids the bug
            # where the activity row was overwritten with just the delta.
            newly_mentioned_user_ids = list(full_mentioned - prev_set - in_tables)
            removed_user_ids = list(prev_set - full_mentioned)
            all_mentioned_user_ids = list(full_mentioned)

        mention_team_id = task.team_id
        # Kept for the response to a guest, which names only direct mentions (MIP-2798).
        previous_content = task.content

        # A task can MOVE between projects (the create form's project
        # picker, and the same picker in the task preview). Capture that
        # here — `serializer.save()` below mutates `task` in place, so the
        # old project id is unrecoverable afterwards.
        old_project_id = task.project_id
        # The SOURCE project's team, which is not necessarily the moved
        # row's team once the move lands: the destination may be an
        # externally shared project owned by another team. Captured for the
        # source-side cache invalidation at the end.
        old_team_id = task.team_id
        project_changed = (
            "project" in update_data
            and update_data["project"] is not None
            and str(update_data["project"]) != str(old_project_id)
        )

        # The people this save names have to be people who could be put on the
        # task (MIP-911), judged against the project it ends up in. Before the
        # destination is validated below, so a refused person changes nothing;
        # an unknown destination is that block's 404, not this check's.
        people_project = task.project
        if project_changed:
            people_project = (
                ProjectMaster.objects.filter(
                    project_id=update_data["project"], is_deleted=False
                ).first()
                or people_project
            )
        if message := refuse_new_people(task, people_project, data):
            return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)

        if project_changed:
            try:
                dest_project = ProjectMaster.objects.get(
                    project_id=update_data["project"], is_deleted=False
                )
            except (ProjectMaster.DoesNotExist, ValueError, TypeError):
                return Response(
                    {"error": "Destination project not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            # `can_access_task` above authorizes the SOURCE only. Without
            # this, naming any project id in the payload filed the task
            # into a project — in any team — the caller has no membership
            # of. 404 rather than 403: project ids are sequential.
            if not is_project_member(dest_project.project_id, request.user.id):
                return Response(
                    {"error": "Destination project not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            # An archived project is read-only: nothing may be filed into it (MIP-1885). After the
            # membership check, so a stranger learns nothing about the archive state (MIP-1884).
            if res := archived_project_response(dest_project.project_id):
                return res
            # Only a milestone, a root task or a task directly in a milestone
            # may change project; anything filed under an ordinary task
            # follows what it sits in. Moving one on its
            # own left it nested under a `parent_task_id` in the project it
            # came from, so the destination's table — which nests rows
            # under their parent — had nowhere to draw it and the row was
            # invisible in both projects.
            #
            # The create form's scaffold row is exempt: it is POSTed under
            # whatever project the page was showing, so finalizing it in a
            # different project is a "move" of a task that does not exist
            # to the user yet. `is_init_task` is still True at this point —
            # the finalize PUT is what clears it.
            if not task.is_init_task and _is_nested_task(task):
                return Response(
                    {
                        "error": (
                            "A task follows the project of the task or milestone it is filed under."
                        ),
                        # Kept from when this rule covered sub-tasks only:
                        # the project table nests a milestone's tasks under
                        # its row too, so the name still reads true from
                        # the UI, and the client already maps it.
                        "code": "subtask_project_move_forbidden",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # Who is already assigned is judged against the destination too (MIP-1597), as the
            # milestone PATCH does (MIP-1583): an assignee reads the task they hold, so one who is
            # on neither the destination nor its team would keep opening a task that is no longer
            # theirs to see. Refused, not cleared, before anything is written. After the 404s
            # above, so a stranger learns nothing; the assignee this save sets is the one judged
            # (a null is dropped from the save, so the stored one stays).
            if message := task_move_assignee_problem(
                task, dest_project, assignee=data.get("assignee")
            ):
                return Response(
                    {"error": message, "code": "assignee_not_on_destination"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # The row's team follows its project. An externally shared
            # project is owned by the HOST team, and `GetProjectTasksView`
            # filters on `team` AND `project` — a moved row that kept its
            # old team matched neither project's list, which is what made
            # a move into (or out of) a shared project look like it did
            # nothing at all.
            update_data["team"] = dest_project.team_id

        # After the destination's own answers, so a refusal here says nothing about a project
        # the writer is not on.
        update_data.pop("custom_status", None)
        # On a milestone's row a null is a full save echoing a row it holds no label for: dropped.
        if custom_status_picked and not (
            task.is_milestone and data.get("custom_status") in (None, "")
        ):
            try:
                row, implied = pick_custom_status(
                    people_project.project_id if people_project else None,
                    data.get("custom_status"),
                    current_id=task.custom_status_id,
                    current_status=task.status,
                    requested_status=data.get("status"),
                )
            except StatusError as exc:
                return _status_refusal(exc)
            update_data["custom_status"] = row.status_id if row else None
            if implied:
                update_data["status"] = implied

        # `project_task_number` is only unique WITHIN a project, so it can't
        # ride along on a move: re-sending the source project's number with
        # the destination project collides with whatever task already holds
        # that number there, and the serializer's constraint-derived
        # UniqueTogetherValidator 400s ("The fields project,
        # project_task_number must make a unique set"). Null it out instead
        # — NULL is exempt from both the validator and the constraint's
        # `condition` — and re-claim a free number in the destination right
        # after the save.
        #
        # Otherwise preserve it: fields="__all__" would demand a value the
        # frontend never sends (the user can't see or edit it), and an
        # in-place update must not renumber.
        if project_changed:
            update_data["project_task_number"] = None
        elif "project_task_number" not in update_data:
            update_data["project_task_number"] = task.project_task_number

        if project_changed:
            # Milestone and sprint are project-scoped, and two callers hit
            # this path with a milestone id alongside a project change —
            # with OPPOSITE intent:
            #
            #   * The task preview's picker (a genuine MOVE): the client
            #     re-sends the task's existing — now stale — milestone id
            #     with the NEW project (`ACTeamProjects` resets `tags` on a
            #     project change but not milestone/sprint). Honoring it via
            #     the bridge below would set `parent_task_id` /
            #     `root_task_id` to its backing task, i.e. re-parent the
            #     task we just moved back into the project it came from.
            #     It must be CLEARED; the user re-picks in the destination.
            #
            #   * The create form: the scaffold row was POSTed under the
            #     page's current project, so picking a different project in
            #     the form makes the finalize PUT a "move" — and the
            #     milestone the user picked belongs to the DESTINATION.
            #     Unconditionally clearing (the old behavior) silently
            #     un-linked the task the user just filed under it: the
            #     serializer still saved `parent_task_id` (never popped),
            #     so the task NESTED under the milestone while
            #     `milestone_id` / `sprint_id` / `root_task_id` stayed
            #     NULL.
            #
            # Ownership disambiguates the two: keep the milestone iff it
            # belongs to the destination project; otherwise force the
            # bridge's CLEAR branch, which also detaches a task whose only
            # parent was the stale milestone's backing task.
            keep_requested_milestone = (
                requested_milestone_id is not None
                and MilestoneMaster.objects.filter(
                    milestone_id=requested_milestone_id,
                    project_id=update_data["project"],
                    is_deleted=False,
                ).exists()
            )
            # Either way the bridge owns every linkage write on a move —
            # `sprint` is always derived from the task's milestone (see
            # `_bridge_milestone_to_parent`) — so the raw keys never go
            # through the serializer here.
            update_data.pop("milestone", None)
            update_data.pop("sprint", None)
            if not keep_requested_milestone:
                milestone_in_request = True
                requested_milestone_id = None

        # A milestone's row is the milestone: where it sits is not something a task save sets
        # (MIP-3193). `milestone` naming itself, or null, is a full save's echo.
        milestone = (
            MilestoneMaster.objects.filter(task_id=task.task_id, is_deleted=False).first()
            if task.is_milestone
            else None
        )
        if milestone is not None:
            if message := _refuse_milestone_row_move(
                milestone,
                project_changed,
                requested_milestone_id,
                parent_task_id if parent_changed else None,
            ):
                return Response(
                    {"error": message, "code": "milestone_place"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            milestone_in_request = False
            requested_milestone_id = None
            update_data.pop("milestone", None)

        # The tree wins over a milestone that contradicts it (MIP-1168).
        #
        # A task's milestone, sprint and root are consequences of where it
        # hangs. The app's full save re-sends `milestone` AND `parent_task_id`
        # from its working copy on every edit, and a copy older than a move
        # carries the OLD milestone next to the CURRENT parent. Believing the
        # pair wrote a milestone the parent chain does not have and carried
        # the whole sub-tree there: MIP-598, edited by its description,
        # slipped from "Genos secretary" back to "Improve Genos capability"
        # while its parents stayed put, and vanished from both milestones'
        # tables. The picker never sends such a pair (it moves the parent
        # with the milestone), so a payload that disagrees with its own
        # parent is a stale echo: drop its milestone and settle the task
        # from the parent, which also heals a row an earlier save broke.
        settle_from_tree = False
        #
        # Only a payload that names BOTH is judged: a milestone with no parent
        # key is a request to move the task there, and the bridge hangs it
        # under that milestone's row.
        if milestone_in_request and parent_in_request and not project_changed:
            if not task.is_milestone and _payload_contradicts_tree(
                _normalize_task_id(requested_milestone_id), parent_task_id
            ):
                logger.warning(
                    "task PUT %s: milestone %r contradicts parent %s; the tree wins",
                    task_id,
                    requested_milestone_id,
                    parent_task_id,
                )
                milestone_in_request = False
                requested_milestone_id = None
                update_data.pop("milestone", None)
                update_data.pop("sprint", None)
                settle_from_tree = True

        # Who the task is assigned to BEFORE `serializer.save()` overwrites it, and whether this
        # PUT is the create form finalising its scaffold row. Handing someone an EXISTING task
        # tells them (MIP-1461); the scaffold's PUT is the CREATE, which the browser announces
        # with its own card, so telling them here too would ping them twice and post a second card.
        previous_assignee_id = task.assignee_id
        was_scaffold = bool(task.is_init_task)

        # Partial=True so callers (e.g. the task-graph diagram) can PUT
        # a subset of fields like `{task_id, start_date}` without being
        # forced to round-trip the full TaskProps object. The full-PUT
        # callers (sendUpdatedSpecificTask) still work — they just send
        # every field. Combined with the None-strip above, this lets
        # the same endpoint serve both "rewrite everything" and "patch
        # one field" usage patterns.
        serializer = TaskMasterSerializer(task, data=update_data, partial=True)
        if serializer.is_valid():
            # A milestone's values live on the milestone and its row only mirrors them, so
            # what this save changes is written to both (MIP-3187, MIP-3193). Judged against
            # the row before `serializer.save()` rewrites it.
            milestone_changes = {}
            if milestone is not None:
                sent = dict(serializer.validated_data)
                if clear_due_date:
                    sent["due_date"] = None
                if clear_start_date:
                    sent["start_date"] = None
                milestone_changes = row_save_changes(task, sent)
            if milestone_changes:
                # The bar `MilestoneView.patch` sets: the row's access check is wider.
                if not is_project_member(milestone.project_id, request.user.id):
                    return Response(
                        {
                            "error": "Only members of the project can change a milestone.",
                            "code": "milestone_members_only",
                        },
                        status=status.HTTP_403_FORBIDDEN,
                    )
                sprint = milestone_changes.get("sprint")
                if sprint and (sprint.project_id != milestone.project_id or sprint.is_deleted):
                    return Response(
                        {"error": "Target sprint not found in this project."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            added_assignee_ids: list[str] = []
            # `task` still holds the project and number it is leaving; the save
            # below nulls the number, so the old display id is kept first, in
            # one transaction with it (MIP-2497).
            with transaction.atomic():
                # Locked before the row is written, the order the milestone PATCH takes them.
                # Deleted, converted or moved since the checks above read it: nothing is
                # written, as the PATCH answers.
                if (
                    milestone_changes
                    and lock_live_milestone(milestone, project_id=milestone.project_id) is None
                ):
                    return Response(
                        {"error": "Milestone not found."}, status=status.HTTP_404_NOT_FOUND
                    )
                if project_changed and not was_scaffold:
                    remember_numbers(
                        TaskMaster.objects.filter(task_id=task.task_id).values_list(
                            "project_id", "project_task_number", "task_id"
                        )
                    )
                serializer.save()
                if milestone_changes:
                    # The PATCH's own write, which also mirrors the milestone onto the row.
                    added_assignee_ids = update_milestone(milestone, **milestone_changes)
                    task.refresh_from_db()

            # Collaborators M2M: absent key => leave untouched, a list
            # (incl. []) => wholesale replace. Read from data (not
            # the popped/stripped update_data) so an explicit clear ([])
            # still lands.
            sync_task_collaborators(task, data.get("collaborators"))

            # Re-claim a number in the destination project (see the null-out
            # above). Runs before the blocks below so their
            # `refresh_from_db()` calls — and `serializer.data` in the
            # response — carry the new number and the new `display_id`.
            if project_changed:
                claim_project_task_number(task)

            # Apply the explicit-clear intent captured above. The
            # serializer never saw `due_date` / `start_date` (the
            # None-strip removed them), so we have to write them
            # ourselves; otherwise the column would still hold the
            # previous value and a refresh would resurrect the old date
            # that the user thought they cleared. One save for both, so
            # the signals diff (history rows, webhook) runs once; and a
            # column that is already null is not saved, so it writes
            # no history row.
            if clear_due_date or clear_start_date:
                task.refresh_from_db()
                cleared_fields = []
                if clear_due_date and task.due_date is not None:
                    task.due_date = None
                    cleared_fields.append("due_date")
                if clear_start_date and task.start_date is not None:
                    task.start_date = None
                    cleared_fields.append("start_date")
                if cleared_fields:
                    task.save(update_fields=[*cleared_fields, "ts_updated_at"])

            # Settle the task's own place in the hierarchy, then carry
            # its sub-tree along. Mirrors `TaskMasterView.post`'s bridge.
            #
            # Exactly one of the two branches runs. A payload carrying
            # `milestone` is authoritative about where the task belongs
            # (the picker sends it, and so does every full save), while a
            # payload that changes only `parent_task_id` — the diagram's
            # structure edges, which patch that field alone — leaves the
            # milestone to be DERIVED from the new parent. Before, the
            # second kind ran neither bridge nor cascade, so dragging a
            # task under a row in another milestone left it, and
            # everything beneath it, filed under the old one.
            if milestone_in_request or parent_changed or settle_from_tree:
                task.refresh_from_db()
                before = (task.milestone_id, task.sprint_id, task.root_task_id)
                if milestone_in_request:
                    _bridge_milestone_to_parent(task, requested_milestone_id, parent_task_id)
                else:
                    _reparent_task(task, parent_task_id)
                task.refresh_from_db()
                # Only cascade when the task's own position actually
                # moved. Every full save re-sends `milestone` unchanged,
                # so cascading unconditionally would rewrite the entire
                # sub-tree on an ordinary title edit — bumping
                # `ts_updated_at` on rows that didn't move and churning
                # every incremental client sync.
                if (task.milestone_id, task.sprint_id, task.root_task_id) != before:
                    _cascade_tree_position_to_subtasks(task)

            # Take the sub-tasks along. Runs AFTER the milestone block so the
            # root's own links are already settled — that block has cleared
            # the descendants' milestone/sprint too, leaving only the project
            # and their per-project numbers to move.
            if project_changed:
                task.refresh_from_db()
                # A task filed under a milestone's backing row by `parent_task_id`
                # alone (no milestone FK) is not reached by the bridge's CLEAR
                # branch, which keys off the FK. If it is still under a
                # milestone of the project it just left, detach it here, or it
                # keeps a parent it cannot be drawn under (MIP-786).
                if task.parent_task_id is not None:
                    parent = (
                        TaskMaster.objects.filter(task_id=task.parent_task_id, is_milestone=True)
                        .only("task_id", "project_id")
                        .first()
                    )
                    if parent is not None and parent.project_id != task.project_id:
                        task.parent_task_id = None
                        task.root_task_id = task.task_id
                        task.save(update_fields=["parent_task_id", "root_task_id", "ts_updated_at"])
                        _cascade_tree_position_to_subtasks(task)
                notes_narrowed = _cascade_project_to_subtasks(
                    task.task_id, task.project_id, task.team_id
                )
                # The moved row's own columns were written by the serializer
                # above; this carries the rows keyed to it (its notes, its
                # dependency edges) across the same boundary.
                notes_narrowed += relocate_task_satellites(
                    {task.task_id}, project_id=task.project_id, team_id=task.team_id
                )
                moved_ids = {task.task_id} | _collect_descendant_task_ids(task.task_id)
                reporters_outside = reporters_outside_destination(moved_ids, dest_project)

            # Drop the project-tasks cache so the next sidebar fetch
            # reflects the update. `task` carries the post-save project, so
            # this clears the destination; a move must also clear the SOURCE
            # project, or the moved task lingers in its cached list for the
            # full TTL. The source is keyed by the team that owned it BEFORE
            # the move — a cross-team move otherwise invalidates a key
            # nothing ever wrote.
            invalidate_for_task(task)
            if project_changed:
                invalidate_project_tasks_cache(old_team_id, old_project_id)

            if added_assignee_ids:
                notify_milestone_assigned(
                    milestone, actor_id=request.user.id, added_user_ids=added_assignee_ids
                )

            if not was_scaffold:
                notify_task_assigned(
                    task, actor_id=request.user.id, previous_assignee_id=previous_assignee_id
                )
            else:
                # The create form's finalizing save IS the create: post its card here, so it
                # does not depend on the browser staying open to send one (MIP-2483). Read after
                # every write above, so the card shows the row as it ended up.
                task.refresh_from_db()
                if not task.is_init_task:
                    post_task_created_card(task, actor_id=request.user.id, self_assign=True)

            # What a move did that the person who made it is told (MIP-1583, MIP-1597), on a move
            # only: the task notes whose author lost their Owner role because they are not on the
            # destination (a move back writes it again), and how many people who filed a task that
            # moved are not on the destination or its team (they keep reading what they filed).
            # Automation rules run now, after every write of this save, so a later step of
            # it cannot write over what a rule did and the answer shows the task as it is
            # (MIP-2498). The other writers are covered at the end of their request.
            before_rules = task.project_id
            ruled = automation_engine.flush().get(task.task_id)
            task_data, moved_from = serializer.data, old_project_id if project_changed else None
            automation = {}
            if ruled is not None:
                automation = {"automation": {"ruleId": ruled.rule_id, "outcome": ruled.state}}
                if ruled.destination_project_id and moved_from is None:
                    moved_from = before_rules
                # A rule may move the task somewhere the person saving cannot read: they
                # keep what they saw, and `movedFromProjectId` makes the client re-pull.
                if can_access_task(task.task_id, request.user.id):
                    task.refresh_from_db()
                    task_data = TaskMasterSerializer(task).data

            move_report = (
                {
                    "notesNarrowed": notes_narrowed,
                    "reportersOutsideDestination": reporters_outside,
                }
                if project_changed
                else {}
            )
            # `mention_team_id`, not `task.team_id`: the team the mentions were resolved for,
            # even when this save moved the task into another team's project.
            shown = mention_ids_filter(
                team_id=mention_team_id, viewer_id=request.user.id, body=task.content
            )
            task_data = dict(task_data)
            task_data["mentioned_user_ids"] = shown(task_data["mentioned_user_ids"])
            # A save that did not touch the body has three empty lists already.
            newly_mentioned_user_ids, all_mentioned_user_ids, removed_user_ids = (
                mention_delta_for_viewer(
                    team_id=mention_team_id,
                    viewer_id=request.user.id,
                    previous_body=previous_content,
                    body=task.content,
                    newly=newly_mentioned_user_ids,
                    current=all_mentioned_user_ids,
                    removed=removed_user_ids,
                )
            )
            return Response(
                {
                    **move_report,
                    **({"staleProject": True} if stale_project else {}),
                    **automation,
                    # Surface the computed `display_id` ("<code>-<n>")
                    # alongside the serialized fields. TaskMasterSerializer
                    # uses `fields="__all__"` on a ModelSerializer so it
                    # only emits DB columns, not @property values — the
                    # frontend needs displayId to stamp it onto outgoing
                    # socket payloads (message / task_body_mention / etc.)
                    # so the live activity chip can render the friendly id
                    # without waiting for the next REST refetch.
                    "task": {**task_data, "displayId": task.display_id},
                    # Set when this PUT MOVED the task between projects. Both
                    # projects' task lists changed by more than the one row
                    # the client sent — the whole sub-tree came along and
                    # every moved row was renumbered — and by the time the
                    # response is read, only the server still knows where the
                    # task came from. Clients use it to re-pull both.
                    "movedFromProjectId": moved_from,
                    "newly_mentioned_user_ids": newly_mentioned_user_ids,
                    "all_mentioned_user_ids": all_mentioned_user_ids,
                    "removed_user_ids": removed_user_ids,
                },
                status=status.HTTP_200_OK,
            )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request):
        data = {
            "team": request.GET.get("team_id"),
            "task_id": request.GET.get("task_id"),
            "is_init_task_boolean": request.GET.get("is_init_task_boolean"),
        }

        if res := validate_request_data(data):
            return res

        # THIS DELETE IS A HARD DELETE (`task.delete()` below), so an
        # unauthorized call is unrecoverable data loss, not just a
        # disclosure. The only scoping was `team=data["team"]` — a value
        # the caller supplies — so naming the right team alongside a
        # walkable integer task id destroyed another tenant's task.
        if not can_access_task(data["task_id"], request.user.id):
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
        if res := archived_task_response(data["task_id"]):
            return res

        try:
            task = TaskMaster.objects.get(
                team=data["team"],
                task_id=data["task_id"],
                is_init_task=int(data["is_init_task_boolean"]) == 1,
            )
            # Snapshot before delete — the row is gone after `.delete()`
            # so we can't read team_id/project_id off it for the cache
            # invalidation otherwise.
            cache_team_id = task.team_id
            cache_project_id = task.project_id
            # Its notes cascade with it: so do the traces of them other people hold (MIP-1514).

            from origin.models.note.task_note_models import TaskNoteMaster
            from origin.services import collab_push
            from origin.services.note_delete import forget_deleted_notes, forget_note_attachments
            from origin.services.task_files import remove_after_commit, stored_files_of_tasks
            from origin.views.utils.note_role import NOTE_TYPE_TASK

            note_ids = list(
                TaskNoteMaster.objects.filter(task=task.task_id).values_list("note_id", flat=True)
            )
            with transaction.atomic():
                forget_note_attachments(NOTE_TYPE_TASK, note_ids)  # before the notes cascade
                # The task's own attachment and body-image files (MIP-1824): named by its rows
                # only until the delete, so read now, removed from storage after the commit.
                task_files, _kept = stored_files_of_tasks([task.task_id])
                deleted_task_id = task.task_id  # `.delete()` clears it on the instance
                task.delete()
                forget_deleted_notes(NOTE_TYPE_TASK, note_ids)
                collab_push.forget_task_bodies_after_commit([deleted_task_id])  # MIP-1937
                remove_after_commit(task_files, family="task")
            invalidate_project_tasks_cache(cache_team_id, cache_project_id)
            # Best-effort: drop the task's chunks from OpenSearch now
            # (chunkers never revisit deleted rows). The orphan sweep in
            # the reindex cron retries if this fails.
            purge_task(data["task_id"])
            return Response(
                {"message": "Task deleted successfully."}, status=status.HTTP_204_NO_CONTENT
            )
        except TaskMaster.DoesNotExist:
            return Response(
                {"error": "Task not found."},
                status=status.HTTP_404_NOT_FOUND,
            )


class TaskMetaView(AuthenticatedAPIView):
    def get(self, request):
        request_user_id = request.user.id

        data = {"team_id": request.GET.get("team_id"), "user_id": request.GET.get("user_id")}

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["user_id"])):
            return res

        # Includes the projects another team shared with this one. Filed
        # under the HOST team, so pairing this with `team=` would drop
        # them — the tree is how the client knows a task exists at all.
        project_ids = reachable_project_ids(request_user_id, data["team_id"])

        raw_personal_notes = (
            TaskMaster.objects.filter(project__in=project_ids, is_init_task=False)
            .filter(~Q(status="Deleted"))
            .annotate(
                taskId=F("task_id"),
                parentTaskId=F("parent_task_id"),
                rootTaskId=F("root_task_id"),
                tsUpdated=F("ts_updated_at"),
            )
            .order_by("taskId")
            .reverse()
            .values(
                "taskId",
                "rootTaskId",
                "parentTaskId",
                "project__project_id",
                "project__project_name",
                "project__project_system_user",
                "title",
                "status",
                "tsUpdated",
            )
        )

        finished_task_ids = set(
            TaskMaster.objects.filter(project__in=project_ids, is_init_task=False)
            .filter(status__in=FINISHED_STATUSES)
            .values_list("task_id", flat=True)
        )

        personal_notes = []
        for raw_personal_note in raw_personal_notes:
            # If the root task is finished (closed, rejected or deleted), skip the task
            if raw_personal_note["rootTaskId"] in finished_task_ids:
                continue

            personal_notes.append(
                {
                    "taskId": raw_personal_note["taskId"],
                    "parentTaskId": raw_personal_note["parentTaskId"],
                    "project": {
                        "projectId": raw_personal_note["project__project_id"],
                        "projectName": raw_personal_note["project__project_name"],
                        "systemUserId": raw_personal_note["project__project_system_user"],
                    },
                    "title": raw_personal_note["title"],
                    "status": {
                        "code": 0,
                        "status": raw_personal_note["status"],
                        "color": status_color(raw_personal_note["status"])["chipColor"],
                        "textColor": status_color(raw_personal_note["status"])["textColor"],
                    },
                    "tsUpdated": raw_personal_note["tsUpdated"],
                }
            )

        return Response(personal_notes, status=status.HTTP_200_OK)


def _team_task_scope(user_id, team_id, *, known_member: bool = False) -> Q:
    """Which tasks in `team_id` this member may see in a team-wide list.

    Their projects, plus tasks whose `project` is NULL. That second
    clause is not laziness: `ProjectMaster` deletion is SET_NULL, so an
    orphaned task legitimately belongs to no project and would otherwise
    vanish from the team list the moment a project was removed — a
    regression `test_get_team_tasks_handles_null_fks` already guards.

    Orphans are safe to include here ONLY because the caller has already
    been confirmed a team member. A guest gets no orphan clause: they
    reach the product through specific projects, and a task with no
    project is by definition not one of them.

    Projects are `reachable_project_ids`, which includes the ones another
    team shared with this one — so callers must NOT add `team=team_id`
    beside this scope. A shared project's tasks are filed under the HOST
    team, and that extra clause is what left the dashboard, the table and
    the board empty in a project a guest could otherwise open. The scope
    is already per-person, so the team clause added nothing but that bug.

    `known_member=True` is for a caller that has JUST checked, in this same
    request, that `user_id` is a member of `team_id` (`require_team_member_or_response`).
    Membership is then not read again here, which used to cost three more
    queries per request: `is_team_member`, and `is_guest`, which asks
    `is_team_member` itself. Nothing is lost by that: a member is by
    definition not a guest, so the two conditions below reduce to the first.
    Pass it ONLY where that check was made; the default still checks.
    """
    scope = Q(project_id__in=reachable_project_ids(user_id, team_id))
    if known_member or (is_team_member(team_id, user_id) and not is_guest(team_id, user_id)):
        scope |= Q(project__isnull=True, team=team_id)
    return scope


def _team_task_row(t) -> dict:
    """One task as `getTeamTasks` serialises it. Shared by the unpaged view and
    the paged one so the two can never describe a task differently (MIP-807)."""
    return {
        "id": str(t.task_id),
        "displayId": t.display_id,
        "title": t.title,
        "priority": t.priority,
        "effortLevel": t.effort_level,
        "createdDate": str(t.ts_created_at.date()),
        "updatedAt": str(t.ts_updated_at),
        "lastProgressAt": progress_at(t),
        "dueDate": str(t.due_date) if t.due_date else None,
        "startDate": str(t.start_date) if t.start_date else None,
        "daysLeft": (max(-1, (t.due_date - datetime.now().date()).days) if t.due_date else None),
        "status": t.status,
        # The project's own label within `status` (MIP-2492): resolve it in
        # `projects/<id>/statuses/`, and ignore one of another category.
        "customStatusId": t.custom_status_id,
        # This is a TEAM-WIDE list, so it hits rows whose nullable
        # FKs are actually null — an unassigned task (assignee),
        # and a task with no project. Guard EVERY FK attribute
        # access; an unguarded `t.assignee.id` / `t.project.project_id`
        # raised AttributeError and 500'd the whole list. (`team`
        # is the query filter so it's always set, but guarded too
        # for symmetry.) Mirrors the null-safe pattern the
        # project-tasks views already use.
        "assigneeId": t.assignee.id if t.assignee else None,
        "assigneeEmail": t.assignee.email if t.assignee else None,
        "assigneeName": t.assignee.username if t.assignee else None,
        "assigneeImgPath": (t.assignee.profile_image_file_name if t.assignee else None),
        "parentTaskId": t.parent_task_id,
        "rootTaskId": t.root_task_id,
        "threadId": t.thread_id,
        "tags": t.tags or [],
        "concatTags": (
            ("/" + "/".join([tag["tagName"] for tag in t.tags]) + "/") if t.tags else None
        ),
        # `team_id` holds the team's `team_id` (the FK's `to_field`): the same value
        # without joining the team row and decrypting its email for every task.
        "teamId": str(t.team_id) if t.team_id is not None else None,
        "projectId": t.project.project_id if t.project else None,
        "isMilestone": t.is_milestone,
        "milestoneId": t.milestone_id,
        "sprintId": t.sprint_id,
        # `links` powers the table's PR column. Most callers
        # don't need it but the cost is one JSON field per
        # row and the table is the only place this view's
        # output lands.
        "links": t.links or [],
        "customFieldValues": t.custom_field_values or {},
    }


def _with_row_relations(tasks):
    """The assignee and the project of a task list's rows: each DISTINCT one read once and shared
    by its rows (MIP-2758). A join builds a user and a project object per row, and decrypts the
    same assignee's email once for every task they hold.

    `_base_manager`, as a join does: no default-manager filter may hide an assignee."""
    return tasks.prefetch_related(
        Prefetch(
            "assignee",
            queryset=CustomUser._base_manager.only(
                "id", "email", "username", "profile_image_file_name"
            ),
        ),
        Prefetch("project", queryset=ProjectMaster._base_manager.only("project_id", "code")),
    )


# What `_team_task_row` reads, and nothing else (MIP-966). A task row also carries its
# whole body (`content`, a JSON document), and reading the assignee whole brings in the
# user's encrypted personal fields, which are decrypted as the row is loaded: for a
# page of 500 that was most of the time the request took, for fields the response does
# not use. The assignee's `email` is the one encrypted field the response needs.
#
# ADDING A FIELD TO `_team_task_row`? Add it here too. A field read that is not listed
# is not a bug in the response, it is one extra query per row; the query-count test in
# `test_team_tasks_page_cost` fails when that happens.
_TEAM_TASK_ROW_FIELDS = (
    "task_id",
    "project_task_number",
    "title",
    "priority",
    "effort_level",
    "ts_created_at",
    "ts_updated_at",
    "last_progress_at",
    "due_date",
    "start_date",
    "status",
    "custom_status",
    "assignee",
    "parent_task_id",
    "root_task_id",
    "thread_id",
    "tags",
    "team",
    "project",
    "is_milestone",
    "milestone",
    "sprint",
    "links",
    "custom_field_values",
)


def _team_task_rows(scope):
    """The tasks of a team-wide list as a queryset, with exactly the columns and
    the two relations (assignee, and project for `displayId`) that `_team_task_row` uses.

    Soft-deleted tasks are left out (MIP-984): a row carries nothing to tell a
    deleted task from a live one, and the client replaces its local list from
    this response, so a deleted task used to come back as a live one."""
    return _with_row_relations(
        TaskMaster.objects.filter(scope, is_init_task=False, is_deleted=False).only(
            *_TEAM_TASK_ROW_FIELDS
        )
    )


# A page of the team's tasks. The paged route always answers with an envelope;
# the bare-array route above is untouched, so an old client cannot break
# (MIP-807).
_TEAM_TASKS_PAGE_DEFAULT = 500
_TEAM_TASKS_PAGE_MAX = 1000


def _decode_task_cursor(raw):
    """The task id a cursor names, or `None` for absent OR unreadable input.

    An unreadable cursor is the first page: never a 500, and never a page that
    silently starts somewhere else. `task_id` is the primary key, so ordering
    by it is already a total order and needs no tiebreak."""
    if not raw:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(str(raw).encode()))
        return int(data["t"])
    except (ValueError, KeyError, TypeError, binascii.Error, json.JSONDecodeError):
        return None


def _encode_task_cursor(task_id) -> str:
    raw = json.dumps({"t": int(task_id)})
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _team_tasks_page_size(request) -> int:
    try:
        wanted = int(request.GET.get("limit", _TEAM_TASKS_PAGE_DEFAULT))
    except (TypeError, ValueError):
        return _TEAM_TASKS_PAGE_DEFAULT
    return max(1, min(wanted, _TEAM_TASKS_PAGE_MAX))


class GetTeamTasksPageView(AuthenticatedAPIView):
    """GET /api/v2/task/getTeamTasksPage/?team_id=&limit=&cursor=

    The paged twin of `GetTeamTasksView`: the same rows, in `task_id` order,
    as `{"tasks": [...], "has_more": bool, "next_cursor": str | None}`.

    It is a separate route because `getTeamTasks` answers with a bare JSON
    array, which has nowhere to put `has_more` / `next_cursor`, and changing
    its shape would break every client already in the field.

    Access is NOT re-implemented here: the same member check and the same
    `_team_task_scope` as the unpaged view, so there is one rule for who sees
    which task and the two routes cannot drift apart.
    """

    def get(self, request):
        team_id = request.GET.get("team_id")
        if not team_id:
            return Response(
                {"error": "team_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if res := require_team_member_or_response(request.user, team_id):
            return res
        scope = _team_task_scope(request.user.id, team_id, known_member=True)

        qs = _team_task_rows(scope).order_by("task_id")
        after = _decode_task_cursor(request.GET.get("cursor"))
        if after is not None:
            qs = qs.filter(task_id__gt=after)
        page_size = _team_tasks_page_size(request)
        # One past the page, to know whether there is another without a COUNT.
        rows = list(qs[: page_size + 1])
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        return Response(
            {
                "tasks": [_team_task_row(t) for t in rows],
                "has_more": has_more,
                "next_cursor": _encode_task_cursor(rows[-1].task_id) if has_more else None,
            },
            status=status.HTTP_200_OK,
        )


class GetTeamTasksView(AuthenticatedAPIView):
    def get(self, request):
        team_id = request.GET.get("team_id")

        if not team_id:
            return Response(
                {"error": "team_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Scope to the caller's PROJECTS, not the team. `team_id` is a
        # client-supplied string and was the only filter, so this
        # returned every task in a named team with assignee emails
        # attached. `TaskMetaView` already derives exactly this list; the
        # shared helper is the same derivation.
        if res := require_team_member_or_response(request.user, team_id):
            return res
        scope = _team_task_scope(request.user.id, team_id, known_member=True)

        response_data = [_team_task_row(t) for t in _team_task_rows(scope)]

        return Response(response_data, status=status.HTTP_200_OK)


class ChildTaskView(AuthenticatedAPIView):
    # Status precedence used by the sub-task list, pushed into SQL so we
    # don't have to materialize/order rows in memory. Mirrors the
    # canonical `STATUS_RANK` in the frontend's `utils/sortTask.ts`, so a
    # sub-task list reads in the same status order as the task table.
    #
    # "Blocked" must stay listed: it postdates this tuple, and anything
    # missing here falls to `default` below — i.e. blocked sub-tasks sank
    # underneath Deleted ones.
    _STATUS_ORDER = (
        ("Open", 0),
        ("WIP", 1),
        ("Blocked", 2),
        ("Pending", 3),
        ("Closed", 4),
        ("Rejected", 5),
        ("Deleted", 6),
    )

    def get(self, request):
        team_id = request.GET.get("team_id")
        raw_project_id = request.GET.get("project_id")
        raw_current_task_id = request.GET.get("current_task_id")

        if not team_id or not raw_project_id or not raw_current_task_id:
            return Response(
                {"error": "Wrong parameters."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not is_project_member(raw_project_id, request.user.id, live_only=True):
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            project_id = int(raw_project_id)
            current_task_id = int(raw_current_task_id)
        except (TypeError, ValueError):
            return Response(
                {"error": "Wrong parameters."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The only consumer (`TaskSubTasksBlock`) renders just id, title,
        # status, assignee.userId, project (id/name/systemUserId) and
        # tags (tagName/tagColor). The previous implementation:
        #   1. Ran an N+1 query per child task.
        #   2. Read every attachment file from disk and base64-encoded it
        #      inline, ballooning responses to ~9 MB even though
        #      attachments/body/reporter/dates/etc. are never read.
        #   3. Sorted the result twice in Python.
        # All three are collapsed into a single annotated query that
        # selects the FK rows we touch and orders rows in SQL.
        status_order_expr = Case(
            *[When(status=label, then=Value(rank)) for label, rank in self._STATUS_ORDER],
            default=Value(len(self._STATUS_ORDER)),
            output_field=IntegerField(),
        )

        try:
            wanted = parse_statuses(request.GET.get("statuses"))
        except BadStatuses as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        all_children = TaskMaster.objects.filter(
            is_init_task=False,
            team=team_id,
            project_id=project_id,
            parent_task_id=current_task_id,
        )
        child_tasks = (
            (all_children if wanted is None else all_children.filter(status__in=wanted))
            .annotate(
                _status_rank=status_order_expr,
                # Within a category, the project's own order (MIP-2492). A task with no
                # custom status stands where the category's default does.
                _label_rank=Coalesce(
                    Case(
                        When(
                            custom_status__category=F("status"),
                            then="custom_status__sort_order",
                        )
                    ),
                    Subquery(
                        ProjectStatus.objects.filter(
                            project_id=project_id,
                            category=OuterRef("status"),
                            is_default=True,
                            archived_at__isnull=True,
                        ).values("sort_order")[:1]
                    ),
                    Value(0),
                ),
            )
            .order_by("_status_rank", "_label_rank", "-ts_updated_at")
            .values(
                "task_id",
                "title",
                "status",
                "custom_status_id",
                "priority",
                "due_date",
                "is_milestone",
                "tags",
                "root_task_id",
                "parent_task_id",
                "thread_id",
                "project_task_number",
                "assignee__id",
                "assignee__username",
                "assignee__email",
                "assignee__profile_image_file_name",
                "team__team_id",
                "project__project_id",
                "project__project_name",
                "project__code",
                "project__project_system_user__id",
            )
        )

        response_data = []
        for t in child_tasks:
            status_label = t["status"] or ""
            status_colors = status_color(status_label)

            # Compute display id from the flat dict — no model instance
            # here. Mirrors `TaskMaster.display_id` semantics.
            _code = t.get("project__code")
            _num = t.get("project_task_number")
            display_id = f"{_code}-{_num}" if _code and _num is not None else f"#{t['task_id']}"
            response_data.append(
                {
                    "id": t["task_id"],
                    "displayId": display_id,
                    "project": {
                        "projectId": t["project__project_id"],
                        "projectName": t["project__project_name"],
                        "projectCode": t.get("project__code"),
                        "systemUserId": t["project__project_system_user__id"],
                    },
                    "title": t["title"],
                    "assignee": {
                        "teamId": t["team__team_id"],
                        "userId": t["assignee__id"],
                        "userName": t["assignee__username"],
                        "userEmail": t["assignee__email"],
                        "avatarImgPath": t["assignee__profile_image_file_name"],
                        "tsLastSeen": "",
                        "tsJoined": "",
                        "customStatus": "",
                    },
                    "status": {
                        "code": 0,
                        "status": status_label,
                        "color": status_colors["chipColor"],
                        "textColor": status_colors["textColor"],
                    },
                    "customStatusId": t["custom_status_id"],
                    "priority": t["priority"],
                    "dueDate": t["due_date"],
                    "isMilestone": bool(t["is_milestone"]),
                    "tags": t["tags"] or [],
                    "parentTaskId": t["parent_task_id"],
                    "rootTaskId": t["root_task_id"],
                    "threadId": t["thread_id"],
                },
            )

        if wanted is None:
            return Response(response_data, status=status.HTTP_200_OK)
        # MIP-1994: only the asked-for statuses are rows; the counts say what is left out.
        return Response(
            {
                "tasks": response_data,
                "statusCounts": count_statuses(all_children.values_list("status", flat=True)),
            },
            status=status.HTTP_200_OK,
        )


def _serialize_task_attachments(task, *, meta_only: bool, include_ids: bool) -> list[dict]:
    """Serialize a task's attachments for the getTask / thread detail
    responses.

    Default mode inlines every file from disk as base64 — the shape the
    deployed frontend expects. That is a synchronous read + 1.33×
    encode of the task's total attachment bytes inside the request
    (the same anti-pattern already evicted from ChildTaskView), so
    callers can opt out with `?attachments=meta` (`meta_only=True`):
    no disk I/O, and each entry carries `file_url` (MEDIA_URL-prefixed)
    for the client to lazy-load instead of `file_base64`.
    """
    attached_files: list[dict] = []
    # Iterate the related objects rather than `.values_list()`: a
    # values_list on the related manager always issues a fresh query,
    # silently bypassing the caller's prefetch_related.
    for attachment in task.task_attachments.all():
        attachment_id = attachment.attachment_id
        file_path = attachment.attached_file.name
        file_type = attachment.attached_type
        orig_name = attachment.original_filename
        entry: dict = {
            "file": file_path,
            "name": orig_name or os.path.basename(file_path),
            "type": file_type,
        }
        if include_ids:
            entry["attachment_id"] = attachment_id
        if meta_only:
            entry["file_url"] = settings.MEDIA_URL + file_path
        else:
            try:
                with open("./uploads/" + file_path, "rb") as f:
                    entry["file_base64"] = base64.b64encode(f.read()).decode("utf-8")
            except FileNotFoundError:
                # The id, not the path: the path holds the uploaded file's name.
                logger.warning("attachment file not found: attachment_id=%s", attachment_id)
                continue
        attached_files.append(entry)
    return attached_files


class GetTaskByThreadIdView(AuthenticatedAPIView):
    def get(self, request):
        team_id = request.GET.get("team_id")
        chat_type = request.GET.get("chat_type")
        raw_chat_id = request.GET.get("chat_id")
        raw_thread_id = request.GET.get("thread_id")

        if not team_id or not chat_type or not raw_chat_id or not raw_thread_id:
            return Response(
                {"error": "Wrong parameters."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # `chat_id` / `thread_id` are CharField post-v3 cutover and
        # carry the v3 UUIDs; pass them through unchanged. Filters by
        # exact string match. Soft-deleted tasks are excluded so a
        # deleted task frees its thread (the header stops offering
        # "Open task" for a task that 404s).
        target_task = list(
            TaskMaster.objects.filter(
                is_init_task=False,
                is_deleted=False,
                team=team_id,
                chat_type=chat_type,
                chat_id=raw_chat_id,
                thread_id=raw_thread_id,
            )
            .order_by("task_id")
            .values_list("project", "task_id")
        )

        if len(target_task) > 1:
            # Legacy data from before the one-task-per-thread create
            # guard can hold several tasks claiming the same thread.
            # Serving the oldest keeps the thread usable; a 400 here
            # made the thread header treat the thread as task-less,
            # which then allowed creating yet another duplicate.
            logger.warning(
                "getTaskByThreadId: %d tasks linked to thread %s/%s; serving oldest",
                len(target_task),
                raw_chat_id,
                raw_thread_id,
            )

        if len(target_task) == 0:
            return Response({}, status=status.HTTP_200_OK)

        # Guard the RESULT, not the input: the lookup is by thread, so
        # there is no task id to check until now. An empty body — the
        # same answer as "no task on this thread" — rather than a 404,
        # because the caller may legitimately be in the chat while the
        # linked task lives in a project they are not in.
        if not can_access_task(target_task[0][1], request.user.id):
            return Response({}, status=status.HTTP_200_OK)

        # select_related collapses the five FK walks the serialization
        # below does per row (project, its system user, team, assignee,
        # reporter) into the base query — without it each request paid
        # five extra queries.
        task_attachments = (
            TaskMaster.objects.select_related(
                "project",
                "project__project_system_user",
                "team",
                "assignee",
                "reporter",
            )
            .prefetch_related("task_attachments", collaborators_prefetch("collaborators"))
            .filter(
                team=team_id,
                project_id=target_task[0][0],
                task_id=target_task[0][1],
                is_init_task=False,
            )
        )

        # Same opt-in as GetTaskView: `?attachments=meta` skips the
        # base64 disk inlining in favour of `file_url` entries.
        attachments_meta_only = request.GET.get("attachments") == "meta"

        response_data = []
        for t in task_attachments:
            attached_files = _serialize_task_attachments(
                t, meta_only=attachments_meta_only, include_ids=False
            )

            response_data.append(
                {
                    "id": t.task_id,
                    "displayId": t.display_id,
                    "project": {
                        "projectId": t.project.project_id,
                        "projectName": t.project.project_name,
                        "projectCode": t.project.code,
                        "systemUserId": t.project.project_system_user_id,
                    },
                    "title": t.title,
                    "body": t.content,
                    "assignee": (
                        {
                            "teamId": t.team.team_id,
                            "userId": t.assignee.id,
                            "userName": t.assignee.username,
                            "userEmail": t.assignee.email,
                            "avatarImgPath": t.assignee.profile_image_file_name,
                            "tsLastSeen": "",
                            "tsJoined": "",
                            "customStatus": "",
                        }
                        if t.assignee
                        else None
                    ),
                    "reporter": (
                        {
                            "teamId": t.team.team_id,
                            "userId": t.reporter.id,
                            "userName": t.reporter.username,
                            "userEmail": t.reporter.email,
                            "avatarImgPath": t.reporter.profile_image_file_name,
                            "tsLastSeen": "",
                            "tsJoined": "",
                            "customStatus": "",
                        }
                        if t.reporter
                        else None
                    ),
                    # Additional members working on the task (empty for
                    # tasks with none). Same UserProps shape the frontend
                    # picker consumes; prefetched above to avoid an N+1.
                    "collaborators": [
                        {
                            "teamId": t.team.team_id,
                            "userId": c.id,
                            "userName": c.username,
                            "userEmail": c.email,
                            "avatarImgPath": c.profile_image_file_name,
                            "tsLastSeen": "",
                            "tsJoined": "",
                            "customStatus": "",
                        }
                        for c in t.collaborators.all()
                    ],
                    "createdDate": str(t.ts_created_at.date()),
                    "updatedAt": str(t.ts_updated_at),
                    "lastProgressAt": progress_at(t),
                    "dueDate": str(t.due_date) if t.due_date else None,
                    "startDate": str(t.start_date) if t.start_date else None,
                    "daysLeft": (
                        max(-1, (t.due_date - datetime.now().date()).days) if t.due_date else None
                    ),
                    "status": {
                        "code": 0,
                        "status": t.status,
                        "color": status_color(t.status)["chipColor"],
                        "textColor": status_color(t.status)["textColor"],
                    },
                    "customStatusId": t.custom_status_id,
                    "priority": {
                        "code": 0,
                        "priority": t.priority,
                        "color": (
                            PRIORITY_COLOR_MAP[t.priority.lower()]["chipColor"]
                            if t.priority
                            else None
                        ),
                        "textColor": (
                            PRIORITY_COLOR_MAP[t.priority.lower()]["textColor"]
                            if t.priority
                            else None
                        ),
                    },
                    "effortLevel": {
                        "code": 0,
                        "level": t.effort_level,
                        "color": (
                            EFFORT_LEVEL_COLOR_MAP[t.effort_level.lower()]["chipColor"]
                            if t.effort_level
                            else None
                        ),
                        "textColor": (
                            EFFORT_LEVEL_COLOR_MAP[t.effort_level.lower()]["textColor"]
                            if t.effort_level
                            else None
                        ),
                    },
                    "tags": t.tags or [],
                    "links": t.links or [],
                    "attachments": attached_files,
                    "parentTaskId": t.parent_task_id,
                    "rootTaskId": t.root_task_id,
                    # Same normalization as GetTaskView: legacy rows
                    # stored `-1` for "no linkage".
                    "chatType": t.chat_type if t.chat_type and t.chat_type != -1 else None,
                    "chatId": t.chat_id if t.chat_id and t.chat_id != -1 else None,
                    "threadId": t.thread_id,
                    # Milestone hooks: TaskPreview's reroute branch
                    # relies on `currentPreviewTask.isMilestone` to
                    # detect milestone backing rows and route to
                    # MilestonePreview. When this endpoint feeds the
                    # preview (e.g. opening a thread that's tied to a
                    # milestone-backing task), omitting these would
                    # leave the user staring at a regular TaskPreview
                    # for what is actually a milestone.
                    "isMilestone": t.is_milestone,
                    "milestoneId": t.milestone_id,
                    "sprintId": t.sprint_id,
                    "customFieldValues": t.custom_field_values or {},
                },
            )

        if len(response_data) == 1:
            return Response(response_data, status=status.HTTP_200_OK)
        else:
            return Response(
                {"error": "Failed to fetch expected task data"}, status=status.HTTP_400_BAD_REQUEST
            )


class GetTaskView(AuthenticatedAPIView):
    def get(self, request):
        team_id = request.GET.get("team_id")
        raw_project_id = request.GET.get("project_id")
        raw_task_id = request.GET.get("task_id")

        if not team_id or not raw_project_id or not raw_task_id:
            return Response(
                {"error": "team_id/project_id/task_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        project_id = as_int(raw_project_id)
        task_id = as_int(raw_task_id)
        if project_id is None or task_id is None:
            return Response(
                {"error": "project_id and task_id must be integers."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # team_id and project_id were both caller-supplied, so the task
        # id alone decided what came back — attachments, collaborators
        # and all. Same rule as the task write paths.
        if not can_access_task(task_id, request.user.id):
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)

        # Get the specific task with its attachments. select_related
        # collapses the five FK walks the serialization below does per
        # row (project, its system user, team, assignee, reporter) into
        # the base query — this endpoint is the most frequent task call
        # (fired on every preview open / parent lookup / post-save
        # cache refresh), so the extra queries were paid constantly.
        task = (
            TaskMaster.objects.select_related(
                "project",
                "project__project_system_user",
                "team",
                "assignee",
                "reporter",
            )
            .prefetch_related("task_attachments", collaborators_prefetch("collaborators"))
            .filter(team=team_id, project_id=project_id, task_id=task_id, is_init_task=False)
        )

        # `?attachments=meta` skips the base64 disk inlining and returns
        # `file_url` entries instead — see _serialize_task_attachments.
        attachments_meta_only = request.GET.get("attachments") == "meta"

        response_data = []
        for t in task:
            attached_files = _serialize_task_attachments(
                t, meta_only=attachments_meta_only, include_ids=True
            )

            response_data.append(
                {
                    "id": t.task_id,
                    "displayId": t.display_id,
                    "project": {
                        "projectId": t.project.project_id,
                        "projectName": t.project.project_name,
                        "projectCode": t.project.code,
                        "systemUserId": t.project.project_system_user_id,
                    },
                    "title": t.title,
                    "body": t.content,
                    "assignee": (
                        {
                            "teamId": t.team.team_id,
                            "userId": t.assignee.id,
                            "userName": t.assignee.username,
                            "userEmail": t.assignee.email,
                            "avatarImgPath": t.assignee.profile_image_file_name,
                            "tsLastSeen": "",
                            "tsJoined": "",
                            "customStatus": "",
                        }
                        if t.assignee
                        else None
                    ),
                    "reporter": (
                        {
                            "teamId": t.team.team_id,
                            "userId": t.reporter.id,
                            "userName": t.reporter.username,
                            "userEmail": t.reporter.email,
                            "avatarImgPath": t.reporter.profile_image_file_name,
                            "tsLastSeen": "",
                            "tsJoined": "",
                            "customStatus": "",
                        }
                        if t.reporter
                        else None
                    ),
                    # Additional members working on the task (empty for
                    # tasks with none). Same UserProps shape the frontend
                    # picker consumes; prefetched above to avoid an N+1.
                    "collaborators": [
                        {
                            "teamId": t.team.team_id,
                            "userId": c.id,
                            "userName": c.username,
                            "userEmail": c.email,
                            "avatarImgPath": c.profile_image_file_name,
                            "tsLastSeen": "",
                            "tsJoined": "",
                            "customStatus": "",
                        }
                        for c in t.collaborators.all()
                    ],
                    "createdDate": str(t.ts_created_at.date()),
                    "updatedAt": str(t.ts_updated_at),
                    "lastProgressAt": progress_at(t),
                    "dueDate": str(t.due_date) if t.due_date else None,
                    "startDate": str(t.start_date) if t.start_date else None,
                    "daysLeft": (
                        max(-1, (t.due_date - datetime.now().date()).days) if t.due_date else None
                    ),
                    "status": {
                        "code": 0,
                        "status": t.status,
                        "color": status_color(t.status)["chipColor"],
                        "textColor": status_color(t.status)["textColor"],
                    },
                    "customStatusId": t.custom_status_id,
                    "priority": {
                        "code": 0,
                        "priority": t.priority,
                        "color": (
                            PRIORITY_COLOR_MAP[t.priority.lower()]["chipColor"]
                            if t.priority
                            else None
                        ),
                        "textColor": (
                            PRIORITY_COLOR_MAP[t.priority.lower()]["textColor"]
                            if t.priority
                            else None
                        ),
                    },
                    "effortLevel": {
                        "code": 0,
                        "level": t.effort_level,
                        "color": (
                            EFFORT_LEVEL_COLOR_MAP[t.effort_level.lower()]["chipColor"]
                            if t.effort_level
                            else None
                        ),
                        "textColor": (
                            EFFORT_LEVEL_COLOR_MAP[t.effort_level.lower()]["textColor"]
                            if t.effort_level
                            else None
                        ),
                    },
                    "tags": t.tags or [],
                    "links": t.links or [],
                    "attachments": attached_files,
                    "parentTaskId": t.parent_task_id,
                    "rootTaskId": t.root_task_id,
                    "chatType": t.chat_type if t.chat_type and t.chat_type != -1 else None,
                    "chatId": t.chat_id if t.chat_id and t.chat_id != -1 else None,
                    "threadId": t.thread_id if t.thread_id and t.thread_id != -1 else None,
                    # Milestone hooks: callers (e.g. the note->open-task
                    # routing in TaskPreview) need to know whether this
                    # task is the backing row of a milestone so they can
                    # route to MilestonePreview instead of TaskPreview.
                    "isMilestone": t.is_milestone,
                    "milestoneId": t.milestone_id,
                    "sprintId": t.sprint_id,
                    "customFieldValues": t.custom_field_values or {},
                    # MIP-3283: AI sessions on this task in the last 30 minutes (a hint).
                    "agentsRecentlyOnIt": task_presence.rest_rows(
                        task_presence.presence_for_task(
                            t.task_id, request.user.id, t.team_id, already_readable=True
                        )
                    ),
                },
            )

        if len(response_data) == 1:
            return Response(response_data, status=status.HTTP_200_OK)
        else:
            return Response(
                {"error": "Failed to fetch expected task data"}, status=status.HTTP_400_BAD_REQUEST
            )


def _scoped_project_payload(rows, wanted):
    """The full-list payload: every row (no `statuses`), or the wanted ones plus their ancestors
    and the milestone rows, with `statusCounts` over the whole list (MIP-1994)."""
    if wanted is None:
        return {"tasks": rows}
    return {
        "tasks": scope_rows(rows, wanted),
        "statusCounts": count_statuses(r["status"] for r in rows),
    }


# What `GetProjectTasksView` reads from each task, and nothing else (MIP-2728).
#
# ADDING A FIELD TO ITS ROW? Add it here too. A field read that is not listed is not a bug in the
# response, it is one extra query per row; `test_project_tasks_query_count` fails when that happens.
_PROJECT_TASK_ROW_FIELDS = (
    "task_id",
    "project_task_number",
    "title",
    "priority",
    "effort_level",
    "ts_created_at",
    "ts_updated_at",
    "last_progress_at",
    "due_date",
    "start_date",
    "status",
    "custom_status",
    "assignee",
    "parent_task_id",
    "root_task_id",
    "thread_id",
    "tags",
    "team",
    "project",
    "is_milestone",
    "milestone",
    "sprint",
    "custom_field_values",
    "is_deleted",
)


class GetProjectTasksView(AuthenticatedAPIView):
    """One project's whole task list — the rows the table, board and
    dashboard are drawn from.

    An incremental answer also carries `totalCount`: how many rows the
    caller's store should hold for this project once it has applied the
    delta. A checkpoint is a promise that everything older is already
    held, and a client that took one without the rows behind it can never
    discover that on its own — every later sync asks only for changes, so
    the gap is permanent and silent. It showed up as a guest opening a
    shared project to an empty table and dashboard while a single task
    previewed fine beside them, and it stayed empty after the server was
    fixed. Handing over the count lets the client notice it is short and
    ask for everything again.

    `idSum` is the same check made stronger (MIP-945). One stale row plus one
    missing row is still the right COUNT, so a count alone lets the pair
    stand for good; the sum of the ids does not balance unless the sets are
    the same, and costs one number, not a list of ids. It is computed in the
    same query as the count.

    A delta looks back `DELTA_LOOKBACK` before the client's checkpoint
    (MIP-945). `ts_updated_at` is `auto_now`, stamped when `.save()` runs,
    BEFORE its transaction commits. A sync that snapshots `server_time`
    between the stamp and the commit cannot see the row, and its checkpoint
    then moves past the stamp: no later `ts_updated_at > since` returns it.
    Re-sending the last few seconds covers a transaction shorter than the
    look-back; the client's apply is an upsert or a delete, so a row sent
    twice costs nothing. Only the query looks back: `server_time`, which the
    client stores, stays the moment of the snapshot.
    """

    DELTA_LOOKBACK = timedelta(seconds=30)

    def get(self, request):
        team_id = request.GET.get("team_id")
        project_id = request.GET.get("project_id")
        # Both values came from the query string, so naming a project id
        # returned its whole task list with assignee emails.
        if project_id and not is_project_member(project_id, request.user.id, live_only=True):
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        if team_id is None or project_id is None:
            return Response(
                {"error": "team_id and project_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            wanted = parse_statuses(request.GET.get("statuses"))
        except BadStatuses as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # Snapshot server time BEFORE any query runs. See utils/incremental.py.
        server_time = capture_server_time()
        since, force_full = check_since(request)

        # Redis short-circuit only for the full-load path. Caching the
        # incremental path would require encoding `since` in the cache
        # key, which produces unbounded cache entries; the per-client
        # IDB checkpoint already provides the bigger latency win. Mutation
        # paths in this file + milestone_views + sprint_views call
        # `invalidate_project_tasks_cache(...)`, so any cached entry
        # only survives until the next task write or the TTL.
        # `daysLeft` is the only field that drifts with wall-clock time
        # and we tolerate the 5-min window for the latency win on
        # repeat hops.
        if since is None:
            # Before the rows are read: see `project_tasks_version`.
            version = project_tasks_version(project_id)
            cached = get_cached_project_tasks(team_id, project_id, version)
            if cached is not None:
                return Response(
                    build_delta_response(
                        _scoped_project_payload(cached, wanted),
                        server_time,
                        force_full_reload=force_full,
                    ),
                    status=status.HTTP_200_OK,
                )

        # The assignee and the project are read once per distinct value (`_with_row_relations`),
        # never per row: every row's `displayId` reads `project.code`, which once cost one query
        # per task (MIP-1416, test_project_tasks_query_count). `team_id` / `project_id` use the FK
        # column values directly (the FKs use `to_field`), so those need no relation.
        # Only the columns the row below reads (MIP-2728), the way `getTeamTasksPage` does (MIP-966):
        # a task also carries its whole body (`content`, a JSON document, parsed per row), and reading
        # the assignee whole brings in the user's encrypted personal fields, decrypted per row, for fields
        # this response never shows. No `task_tags` prefetch either: `tags` here is the JSON column on
        # the task itself, and nothing below reads the related rows.
        qs = _with_row_relations(
            TaskMaster.objects.only(*_PROJECT_TASK_ROW_FIELDS).filter(
                team=team_id, project=project_id, is_init_task=False
            )
        )
        if since is None:
            qs = qs.filter(is_deleted=False)
        else:
            # Incremental: include deleted rows so the client can apply
            # tombstones; bound by ts_updated_at against the checkpoint,
            # less the look-back (see the class docstring).
            # A task whose CHILD changed has a newer `last_progress_at` and an
            # untouched `ts_updated_at` (MIP-1351): without the second arm no
            # browser would ever hear that a parent or milestone moved.
            since_floor = since - self.DELTA_LOOKBACK
            qs = qs.filter(Q(ts_updated_at__gt=since_floor) | Q(last_progress_at__gt=since_floor))

        response_data = []
        for t in qs:
            response_data.append(
                {
                    "id": str(t.task_id),
                    "displayId": t.display_id,
                    "title": t.title,
                    "priority": t.priority,
                    "effortLevel": t.effort_level,
                    "createdDate": str(t.ts_created_at.date()),
                    "updatedAt": str(t.ts_updated_at),
                    "lastProgressAt": progress_at(t),
                    "dueDate": str(t.due_date) if t.due_date else None,
                    "startDate": str(t.start_date) if t.start_date else None,
                    "daysLeft": (
                        max(-1, (t.due_date - datetime.now().date()).days) if t.due_date else None
                    ),
                    "status": t.status,
                    "customStatusId": t.custom_status_id,
                    "assigneeId": t.assignee.id if t.assignee else None,
                    "assigneeEmail": t.assignee.email if t.assignee else None,
                    "assigneeName": t.assignee.username if t.assignee else None,
                    "assigneeImgPath": t.assignee.profile_image_file_name if t.assignee else None,
                    "parentTaskId": t.parent_task_id,
                    "rootTaskId": t.root_task_id,
                    "threadId": t.thread_id,
                    "tags": t.tags or [],
                    "concatTags": "/" + "/".join([tag["tagName"] for tag in (t.tags or [])]) + "/",
                    "teamId": str(t.team_id),
                    "projectId": t.project_id,
                    # Milestone hooks: TaskFilterMenu's milestone-scope
                    # filter and DraggableTaskTable's auto-expand effect
                    # rely on these to find the milestone's backing task
                    # and gather its children. Without them the milestone
                    # sidebar entry would render an empty table.
                    "isMilestone": t.is_milestone,
                    "milestoneId": t.milestone_id,
                    "sprintId": t.sprint_id,
                    "customFieldValues": t.custom_field_values or {},
                    # Tombstone flag for incremental sync; only set when
                    # the client provided ?since= and a soft-deleted row
                    # is being surfaced for eviction.
                    "isDeleted": t.is_deleted,
                },
            )

        if since is None:
            set_cached_project_tasks(team_id, project_id, response_data, version)
        if since is None:
            payload = _scoped_project_payload(response_data, wanted)
        else:
            # A delta is never narrowed by status: a task that moved into a hidden status must
            # still reach the client so it can drop the row (MIP-1994).
            payload = {"tasks": response_data}
            # Only on the incremental path: a full answer IS the count,
            # and the full path is the cached one — no reason to spend a
            # query there.
            live = TaskMaster.objects.filter(
                team=team_id, project=project_id, is_init_task=False, is_deleted=False
            )
            if wanted is not None:
                # What the client holds is counted by the statuses it asked for.
                payload["statusCounts"] = count_statuses(live.values_list("status", flat=True))
                live = live.filter(status__in=wanted)
            held = live.aggregate(count=Count("task_id"), id_sum=Sum("task_id"))
            payload["totalCount"] = held["count"]
            payload["idSum"] = held["id_sum"] or 0
        return Response(
            build_delta_response(payload, server_time, force_full_reload=force_full),
            status=status.HTTP_200_OK,
        )


def _ids_reading_as(wanted: frozenset[str], tasks) -> list[int]:
    """The ids of the live rows of `tasks` that read as one of `wanted`, in two queries."""
    rows = list(tasks.filter(is_deleted=False).values_list("task_id", "project_id", "status"))
    verdicts = task_ancestry.ancestor_verdicts(
        TaskMaster.objects.filter(
            project_id__in={project_id for _, project_id, _ in rows if project_id is not None},
            is_deleted=False,
            is_init_task=False,
        ).values_list(*task_ancestry.COLUMNS)
    )
    return [
        task_id
        for task_id, _, own in rows
        if task_ancestry.effective(own, verdicts.get(task_id)).status in wanted
    ]


class GetMyAssignedTasksView(AuthenticatedAPIView):
    """Tasks assigned to the CALLER in one team.

    `user_id` came from the query string and went straight into
    `assignee=`, so any authenticated user could read another member's
    assigned tasks. "My" is now enforced rather than assumed.

    The web app does not call this route (the dashboard's Member's Tasks tab
    reads the team-wide list and filters client-side); the phone app does.

    `statuses=Open,WIP,...` answers only the tasks that READ as one of these:
    a task under a finished parent or milestone reads as finished, the rule of
    every list (`services/task_ancestry`). This list has no parents to apply it
    to, so it is applied here. Without `statuses` every task comes with its own
    status, as before.
    """

    def get(self, request):
        team_id = request.GET.get("team_id")
        user_id = str(request.user.id)

        if not team_id:
            return Response(
                {"error": "team_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        claimed = request.GET.get("user_id")
        if claimed and str(claimed) != user_id:
            return Response(
                {"error": "Only the data owner can request."},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            wanted = parse_statuses(request.GET.get("statuses"))
        except BadStatuses as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        mine = TaskMaster.objects.filter(
            _team_task_scope(request.user.id, team_id),
            assignee=user_id,
            is_init_task=False,
        )
        if wanted is not None:
            mine = TaskMaster.objects.filter(task_id__in=_ids_reading_as(wanted, mine))
        task_with_tags = mine.select_related("assignee", "team", "project").prefetch_related(
            "task_tags"
        )
        response_data = []
        for t in task_with_tags:
            response_data.append(
                {
                    "id": t.task_id,
                    "displayId": t.display_id,
                    "title": t.title,
                    "priority": t.priority,
                    "effortLevel": t.effort_level,
                    "createdDate": str(t.ts_created_at.date()),
                    "updatedAt": str(t.ts_updated_at),
                    "lastProgressAt": progress_at(t),
                    "dueDate": str(t.due_date) if t.due_date else None,
                    "startDate": str(t.start_date) if t.start_date else None,
                    "daysLeft": (
                        max(-1, (t.due_date - datetime.now().date()).days) if t.due_date else None
                    ),
                    "status": t.status,
                    "customStatusId": t.custom_status_id,
                    "assigneeId": t.assignee.id if t.assignee else None,
                    "assigneeEmail": t.assignee.email if t.assignee else None,
                    "assigneeName": t.assignee.username if t.assignee else None,
                    "assigneeImgPath": t.assignee.profile_image_file_name if t.assignee else None,
                    "parentTaskId": t.parent_task_id,
                    "rootTaskId": t.root_task_id,
                    "threadId": t.thread_id,
                    "tags": t.tags or [],
                    # Both are SET_NULL: a task outlives its project.
                    "teamId": t.team_id,
                    "projectId": t.project_id,
                    "projectName": t.project.project_name if t.project else None,
                    "isMilestone": t.is_milestone,
                    "milestoneId": t.milestone_id,
                },
            )

        return Response(response_data, status=status.HTTP_200_OK)


def _attachment_answer(request, instance, data) -> Response:
    """What adding a file answers: the file's address, never its bytes. The shape
    `attachments=meta` reads (`file`, `file_url`, `name`, `type`). `attached_file` is absolute, so
    a page can use it as the file's `src` as it is."""
    path = instance.attached_file.name
    return Response(
        {
            **data,
            "attached_file": request.build_absolute_uri(instance.attached_file.url),
            "file": path,
            "file_url": settings.MEDIA_URL + path,
            "name": instance.original_filename or os.path.basename(path),
            "type": instance.attached_type,
        },
        status=status.HTTP_201_CREATED,
    )


def _replay_attachment(request, item_id):
    """The answer for a file this request's client id has added already (`create_correlation`)."""
    instance = TaskAttachments.objects.filter(pk=item_id).first()
    if instance is None or not can_access_task(instance.task_id, request.user.id):
        return None
    if str(instance.task_id) != str(request.POST.get("task")):
        return Response(
            {
                "error": "This correlation_id was used to create something else.",
                "code": "correlation_id_reused",
            },
            status=status.HTTP_409_CONFLICT,
        )
    return _attachment_answer(request, instance, TaskAttachmentsSerializer(instance).data)


class TaskAttachmentsView(AuthenticatedAPIView):
    parser_classes = [MultiPartParser]

    def post(self, request):
        """Add a file to a task. With `correlation_id` (a UUID) the same request can be sent
        again: the answer is the file the first one added, and nothing more is stored
        (`services/create_correlation`)."""
        return create_once(request, KIND_ATTACHMENT, replay=_replay_attachment, create=self._create)

    def _create(self, request, correlation):

        task = request.POST.get("task")
        attachment_id = request.POST.get("attachment_id")
        attached_type = request.POST.get("attached_type")
        attached_file = request.FILES.get("attached_file")

        if not can_access_task(task, request.user.id):
            return _no_task()
        if res := archived_task_response(task):
            return res

        original_name = ""
        if attached_file is not None:
            upload, res = check_attachment_upload(request.user, attached_file)
            if res:
                return res
            attached_file, original_name = upload.file, upload.display_name
            if upload.converted:  # the client's type is that of the file it sent
                attached_type = upload.mime

        # Add only a new attachment
        if attachment_id != "" and int(attachment_id) == -1:
            data = {
                "task": task,
                # Never a number the task has had before, deleted ones included (MIP-1582).
                "attachment_id": next_attachment_id(task),
                "attached_file": attached_file,
                "attached_type": attached_type,
                "original_filename": original_name,
            }

            serializer = TaskAttachmentsSerializer(data=data)
            if serializer.is_valid():
                # The file, then the row and the task's stamp in one transaction: teammates'
                # caches learn of the new file as they do of a delete (MIP-1595).
                instance = add_attachment(serializer, correlation)

                return _attachment_answer(request, instance, serializer.data)

            error = serializer.errors
            return Response(error, status=status.HTTP_400_BAD_REQUEST)
        else:
            return Response({}, status=status.HTTP_201_CREATED)

    def get(self, request):
        raw_task_id = request.GET.get("task_id")

        if not raw_task_id:
            return Response(
                {"error": "task_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            task = int(raw_task_id)
        except (TypeError, ValueError):
            return Response(
                {"error": "task_id must be an integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not can_access_task(task, request.user.id):
            return _no_task()
        # This filtered `TaskMaster` on a field it does not have, so it
        # was a FieldError for every caller; nothing in the client reads
        # it. It lists what it is named for now.
        attachments = TaskAttachments.objects.filter(task=task).order_by("attachment_id")
        serializer = TaskAttachmentsSerializer(attachments, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def delete(self, request):
        task = request.GET.get("task")
        attachment_id = request.GET.get("attachment_id")

        if not task or not attachment_id:
            return Response(
                {"error": "Both 'task' and 'attachment_id' are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # A deleted task answers as a missing one, like the rest of this route and the agent's
        # tool (MIP-1582, after MIP-1572 left it open): its media is already unreadable, and a
        # file taken off a task nobody can see is a delete nobody can look at or undo.
        if not can_access_task(task, request.user.id):
            return _no_task()
        if res := archived_task_response(task):
            return res

        try:
            attachment = TaskAttachments.objects.get(task=task, attachment_id=attachment_id)
        except (TaskAttachments.DoesNotExist, ValueError, TypeError):
            # A malformed id (`attachment_id=abc`) names nothing, as a missing one does: it
            # used to reach the query as a `ValueError` and answer 500.
            return Response(
                {"error": "Attachment not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        # The row (and the task's stamp), then the file once that has committed: the one delete
        # the agent's `delete_task_attachment` shares. Anyone who can open the task may delete any
        # of its files, whoever added it: there is no uploader column, and that is the intent.
        delete_attachment(attachment)
        # A 204 has no body.
        return Response(status=status.HTTP_204_NO_CONTENT)


def _own_comment(request, task_id, comment_id, *, allow_deleted=False):
    """The caller's own comment, or None.

    Someone else's comment is answered exactly like a missing one. The UI
    only offers edit and delete on your own (`TaskCommentBubble.isSent`),
    and the API offered both on everyone's.

    A deleted comment is gone too, unless the caller is the delete itself (which is
    idempotent): an edit must not put text back into a tombstone (MIP-1784).
    """
    try:
        comment = TaskComments.objects.filter(task=task_id, comment_id=comment_id).first()
    except (DjangoValidationError, TypeError, ValueError):
        return None
    if comment is None or str(comment.sender_id) != str(request.user.id):
        return None
    if comment.is_deleted and not allow_deleted:
        return None
    return comment


def _comment_broadcast_context(task_id) -> dict:
    """The task's own project, for the socket layer's live broadcast.

    genos-sockets used to broadcast a comment or reaction to
    `prj-{project_id}` with the `project_id` the CLIENT sent, which nothing
    tied to the task Django had just checked access to: a member of any
    project could push a fabricated comment event into another project's
    room. Returning the project from here makes the room a server fact.
    """
    task = TaskMaster.objects.filter(task_id=task_id).select_related("project").first()
    project = task.project if task is not None else None
    return {
        "projectId": project.project_id if project is not None else None,
        "projectName": project.project_name if project is not None else "",
        "isPrivate": bool(project.is_private) if project is not None else False,
        "displayId": task.display_id if task is not None else None,
    }


def _comment_via_by_comment_id(task_id: int, viewer_id) -> dict[int, dict | None]:
    """How each comment's LATEST write arrived (MIP-1486), as `viewer_id` may read it.

    A comment has no `via` of its own: the signal records it on the task's `comment_added` /
    `comment_edited` rows (`metadata.commentId`). The newest row of a comment decides, so a
    comment an app wrote and the person then fixed by hand is the person's now (`{"kind": "app"}`,
    which earns no chip), and one the person wrote and an app later rewrote carries the app. ONE
    query for the whole task. A comment with no row, or whose newest row has no `via` (a webhook,
    a command), is `None`: "unknown", not "typed".

    The row's actor is the owner of a key's or app's write, so `via_for_viewer` leaves the whole
    `via` to the actor and reduces everyone else's to its kind: the same rule as the activity feed.
    """
    # `DISTINCT ON (comment id)` with the newest row first: Postgres hands back one row per
    # comment, the latest write, instead of every edit of every comment.
    rows = (
        TaskActivity.objects.filter(
            task_id=task_id,
            action_type__in=(
                TaskActivityActionType.COMMENT_ADDED,
                TaskActivityActionType.COMMENT_EDITED,
            ),
        )
        .annotate(comment_key=KeyTextTransform("commentId", "metadata"))
        .exclude(comment_key__isnull=True)
        .order_by("comment_key", "-activity_id")
        .distinct("comment_key")
        .values_list("actor_id", "metadata", "comment_key")
    )
    out: dict[int, dict | None] = {}
    for actor_id, metadata, _ in rows:
        comment_id = (metadata or {}).get("commentId")
        # A number only: `int(None)` must not pin a stray row to comment 0.
        if isinstance(comment_id, bool) or not isinstance(comment_id, int):
            continue
        via = (metadata or {}).get("via")
        out[comment_id] = (
            via_for_viewer(via, actor_id, viewer_id) if isinstance(via, dict) else None
        )
    return out


def _refused_comment(request, task_id) -> Response | None:
    """The answer to a comment the check before sending refuses, or None (MIP-3630)."""
    refusal = check_text(request.data.get("comment_body"), team_id=partial(task_team_id, task_id))
    return Response(refusal.payload, status=REFUSED_STATUS) if refusal else None


def _replay_comment(request, item_id):
    """The answer for a comment this request's client id has added already (`create_correlation`)."""
    comment = TaskComments.objects.filter(pk=item_id, is_deleted=False).first()
    if comment is None or not can_access_task(comment.task_id, request.user.id):
        return None
    if str(comment.task_id) != str(request.data.get("task_id")):
        return Response(
            {
                "error": "This correlation_id was used to create something else.",
                "code": "correlation_id_reused",
            },
            status=status.HTTP_409_CONFLICT,
        )
    # Nobody is told a second time.
    return Response(
        {
            **TaskCommentsSerializer(comment).data,
            **_comment_broadcast_context(comment.task_id),
            "_v3_activities": [],
            "nonMemberMentions": [],
        },
        status=status.HTTP_201_CREATED,
    )


class TaskCommentsView(AuthenticatedAPIView):
    def post(self, request):
        """Add a comment. With `correlation_id` (a UUID) the same request can be sent again: the
        answer is the comment the first one added (`services/create_correlation`)."""
        return create_once(request, KIND_COMMENT, replay=_replay_comment, create=self._create)

    def _create(self, request, correlation):
        task_id = request.data.get("task_id")
        if task_id in (None, ""):
            return Response(
                {"error": "task_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not can_access_task(task_id, request.user.id):
            return _no_task()
        # An archived project is read-only until its owner restores it (MIP-1693).
        if res := archived_task_response(task_id):
            return res
        if res := _refused_comment(request, task_id):
            return res

        # `comment_id` is MAX + 1 under a lock on the task row (`next_task_comment_id`), counting
        # deleted rows too, so neither a delete nor a purge can make two comments share an id.
        with transaction.atomic():
            data = {
                "task": task_id,
                # The caller, never the body's `sender_id`: that named the
                # author, so a member could post as any colleague and the
                # activity feed and the push said it was them.
                "sender": request.user.id,
                "comment_id": next_task_comment_id(task_id),
                "comment_body": request.data.get("comment_body"),
            }

            serializer = TaskCommentsSerializer(data=data)
            comment_obj = None
            if serializer.is_valid():
                correlation.take()
                comment_obj = serializer.save()
                correlation.done(comment_obj.pk, comment_obj.task.team_id)
        if comment_obj is not None:
            # Webhook, v3 thread mirror, mention + participant activities
            # and web push all live in `task_comment_fanout`, shared with
            # the agent's `add_comment` tool so both produce the same
            # notifications. Every stage in there is best-effort — a
            # saved comment is never undone by an observer failing.
            #
            # Activities are returned under `_v3_activities` so the Flask
            # task_comment handler can broadcast `activity.created`
            # (mirrors the message-send proxy contract).
            fanout = fan_out_task_comment(comment_obj)
            # A recipient who cannot open the task is shown the minimal card (MIP-1593).
            # A guest is not told who a group mention reached (MIP-2809).
            activities = fanout.activities
            if message_mention_view.hand_over_activities(
                activities,
                request=request,
                team_id=task_team_id(task_id),
                body=comment_obj.comment_body,
            ):
                activities = []
            activities_wire = activities_wire_for_recipients(activities) if activities else []
            # A guest is told only of the people mentioned directly (MIP-2798).
            comment_mentioned_ids = mention_ids_filter(
                team_id=task_team_id(task_id),
                viewer_id=request.user.id,
                body=comment_obj.comment_body,
            )(fanout.mentioned_user_ids)
            # A task comment IS delivered to a non-project-member, and
            # the task is even readable — but `TaskMetaView` filters by
            # ProjectMembers, so it never appears in their lists and is
            # reachable only from that one notification. Report it so the
            # commenter can add them properly.
            context = _comment_broadcast_context(task_id)
            return Response(
                {
                    **serializer.data,
                    **context,
                    "_v3_activities": activities_wire,
                    "nonMemberMentions": non_member_mentions(
                        comment_mentioned_ids,
                        project_id=context["projectId"],
                        exclude_user_ids=[request.user.id],
                    ),
                },
                status=status.HTTP_201_CREATED,
            )

        error = serializer.errors
        return Response(error, status=status.HTTP_400_BAD_REQUEST)

    def put(self, request):
        task_id = request.data.get("task_id")
        comment_id = request.data.get("comment_id")

        if task_id is None or comment_id is None:
            return Response(
                {"error": "task_id and comment_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not can_access_task(task_id, request.user.id):
            return _no_task()
        if res := archived_task_response(task_id):
            return res
        message = _own_comment(request, task_id, comment_id)
        if message is None:
            return Response({"error": "Comment not found."}, status=status.HTTP_404_NOT_FOUND)
        if res := _refused_comment(request, task_id):
            return res

        # The body is the only thing an edit changes. The whole request
        # used to go to a partial serializer, so an edit could also hand
        # the comment to another author or move it onto another task.
        update_data = {}
        comment_body = request.data.get("comment_body")
        if comment_body is not None:
            update_data["comment_body"] = comment_body

        with transaction.atomic():
            # The save writes every column, so it starts from the row as it is now, locked
            # (MIP-3637).
            message = lock_live_comment(message)
            if message is None:
                return _no_comment()
            serializer = TaskCommentsSerializer(message, data=update_data, partial=True)
            valid = serializer.is_valid()
            if valid:
                serializer.save()
                # The PM thread shows the comment through its mirror row, so the
                # edit has to reach it too (MIP-946), under the same lock (MIP-3656).
                if "comment_body" in update_data:
                    unified_writer.update_task_comment_thread_reply(
                        task_id=int(task_id),
                        comment_id=int(comment_id),
                        body=serializer.instance.comment_body,
                    )
        if valid:
            realtime_push.push_task_comment(int(task_id), int(comment_id), realtime_push.EDITED)
            return Response(
                {**serializer.data, **_comment_broadcast_context(task_id)},
                status=status.HTTP_200_OK,
            )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request):
        """Soft-delete one task comment.

        Query params (matching `TaskCommentMentionView.delete`, the
        sibling DELETE on this resource): `task_id`, `comment_id`.

        Soft, not hard: `comment_id` is a per-task sequence the POST
        above derives from a row COUNT, so removing the row would make
        the next comment reuse this id. Flipping `is_deleted` also
        drives the existing `comment_record` signal, which records a
        COMMENT_DELETED activity, and every live-comment reader
        (`taskCommentCount` annotation, search chunker, the plain-comment
        fan-out) already filters on the flag.

        Idempotent: deleting an already-deleted comment re-reports the
        count without writing a second COMMENT_DELETED activity row.
        """
        task_id = request.GET.get("task_id")
        comment_id = request.GET.get("comment_id")

        if not task_id or not comment_id:
            return Response(
                {"error": "task_id and comment_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            int(task_id), int(comment_id)
        except (TypeError, ValueError):
            return Response(
                {"error": "task_id and comment_id must be integers."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not can_access_task(task_id, request.user.id):
            return _no_task()
        if res := archived_task_response(task_id):
            return res
        comment = _own_comment(request, task_id, comment_id, allow_deleted=True)
        if comment is None:
            return Response(
                {"error": "Comment not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # The soft delete, the mirror's tombstone and the search purge are
        # shared with the agent's `delete_comment` tool. The count comes back
        # authoritative, echoed so the Flask handler can broadcast it: the
        # FE's comment chip is bumped live from the socket payload and only
        # otherwise re-derived by a full channel resync, which nothing
        # triggers on delete.
        live_count = soft_delete_comment(comment)
        return Response(
            {
                **_comment_broadcast_context(task_id),
                "taskId": int(task_id),
                "commentId": int(comment_id),
                "taskCommentCount": live_count,
            },
            status=status.HTTP_200_OK,
        )

    def get(self, request):
        user_id = request.GET.get("user_id")
        raw_task_id = request.GET.get("task_id")
        if not raw_task_id:
            return Response("task_id is not found", status=status.HTTP_400_BAD_REQUEST)
        try:
            task_id = int(raw_task_id)
        except (TypeError, ValueError):
            return Response(
                "task_id must be an integer",
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Comments carry their authors' identities, and `user_id` above
        # was read but never used as a gate.
        if not can_access_task(task_id, request.user.id):
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
        if task_id:
            # Fetch ALL reactions for this task in a single SQL (JOIN via the
            # double-underscore traversal on sender). Group by comment_id in
            # Python so the per-comment loop below just looks up a dict
            # instead of re-querying — eliminates the previous nested N+1
            # (one reaction query per comment).
            reaction_rows = TaskCommentReactionFact.objects.filter(task_id=task_id).values_list(
                "comment_id",
                "reaction_id",
                "reaction_emoji",
                "sender__username",
                "sender__id",
                "sender__profile_image_file_name",
                "ts_created_at",
            )
            reactions_by_comment = defaultdict(list)
            for row in reaction_rows:
                reactions_by_comment[int(row[0])].append(
                    {
                        "id": int(row[1]),
                        "emoji": row[2],
                        "sender": {
                            "userName": row[3],
                            "userId": row[4],
                            "avatarImgPath": row[5],
                            "tsLastSeen": "",
                            "tsJoined": "",
                            "customStatus": "",
                        },
                        "tsSent": row[6],
                    }
                )

            comments = (
                TaskComments.objects.filter(task=task_id, is_deleted=False)
                .select_related("sender")
                .values(
                    "task",
                    "comment_id",
                    "comment_body",
                    "ts_sent_at",
                    "ts_updated_at",
                    "sender__id",
                    "sender__username",
                )
            )

            # The comment's mirror `Message` (a thread reply under the PM task header, see
            # `unified_writer.write_task_comment_as_thread_reply`). Flags and reminders on a
            # comment ride on that message, so the client needs its id: it has no uuid
            # library and the namespace is a server fact. `None` when the mirror is missing
            # (`repair_task_comment_mirrors` writes it), so the client offers nothing it cannot
            # honour. It is also `None` for someone who is not a member of the PM channel the
            # mirror lives in (MIP-1442): `can_access_task` lets in a task's assignee and
            # reporter without a project membership, but the flag and reminder endpoints
            # answer 404 for a non-member, so the menu must not offer what would silently fail.
            comments = list(comments)
            mirror_ids = {
                c["comment_id"]: unified_writer.task_comment_message_uuid(task_id, c["comment_id"])
                for c in comments
            }
            mirror_channels = dict(
                Message.objects.filter(id__in=list(mirror_ids.values())).values_list(
                    "id", "channel_id"
                )
            )
            # The one rule (`chat_member_q`), the one the flag and reminder endpoints answer by:
            # a stray channel-member row on a project chat is not a member (MIP-1480).
            member_of = set(
                Channel.objects.filter(
                    chat_member_q(request.user.id), id__in=set(mirror_channels.values())
                ).values_list("id", flat=True)
            )
            mirrored = {m for m, channel_id in mirror_channels.items() if channel_id in member_of}
            via_by_comment = _comment_via_by_comment_id(task_id, request.user.id)

            mark = block_effects.BlockedMark(request.user.id)
            response_data = []
            for comment in comments:
                mirror_id = mirror_ids[comment["comment_id"]]
                response_data.append(
                    {
                        "taskId": comment["task"],
                        "senderId": comment["sender__id"],
                        "senderName": comment["sender__username"],
                        "commentId": comment["comment_id"],
                        "commentBody": comment["comment_body"],
                        "messageId": str(mirror_id) if mirror_id in mirrored else None,
                        "reactions": reactions_by_comment.get(int(comment["comment_id"]), []),
                        "tsSent": str(comment["ts_sent_at"]),
                        "tsUpdated": str(comment["ts_updated_at"]),
                        # How its latest write arrived (MIP-1486): `{"kind": ...}` for an API key
                        # (`api_key`), a connected app (`oauth`), the agent, a plain edit (`app`);
                        # the key's or app's name only to the writer. `null` when unknown.
                        "via": via_by_comment.get(int(comment["comment_id"])),
                        # `fromBlocked`, only for a reader who blocks the sender (MIP-3628).
                        **mark(comment["sender__id"]),
                    }
                )

            return Response(
                sorted(response_data, key=lambda x: x["tsSent"], reverse=False),
                status=status.HTTP_200_OK,
            )
        else:
            return Response("task_id is not found", status=status.HTTP_400_BAD_REQUEST)


def _reaction_broadcast_context(task_id, comment_id, reactor) -> dict:
    """`_comment_broadcast_context`, plus the comment being reacted to.

    The socket layer's reaction activity names the comment's author (the
    one person whose feed keeps it) and quotes its first line. Both used to
    come from the client, so a reaction could put any text in front of any
    member, credited to a comment they never wrote. `commentSenderId` is
    None and `commentBody` empty when there is no live comment by that id.

    The reactor's name rides along for the same reason: the socket layer
    otherwise reads it off its connect URL, which nothing verifies.
    """
    comment = (
        TaskComments.objects.filter(task=task_id, comment_id=comment_id, is_deleted=False)
        .only("sender_id", "comment_body")
        .first()
    )
    return {
        **_comment_broadcast_context(task_id),
        "commentSenderId": str(comment.sender_id) if comment and comment.sender_id else None,
        "commentBody": comment.comment_body if comment is not None else [],
        "senderName": reactor.username,
    }


class TaskCommentReactionView(AuthenticatedAPIView):
    def post(self, request):
        body = body_object(request)
        # `task_id` is the first read, and `can_access_task` refuses a missing one, so by the
        # time the rest are asked for it is there.
        if not can_access_task(body.get("task_id"), request.user.id):
            return _no_task()
        if res := archived_task_response(body.get("task_id")):
            return res
        if res := require_fields(body, "comment_id", "reaction_emoji"):
            return res
        # A comment id is a number. Text, a list or an object here was a ValueError or a
        # TypeError (500) at the lookup below.
        comment_id = as_int(body["comment_id"])
        if comment_id is None:
            return Response(
                {"error": "comment_id must be an integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The task's own team, never the body's `team_id`: nothing tied that to the task the
        # access check above was about, so the row could be filed under any team the caller
        # named. A client still sends it (the sockets handler does); it is not read.
        task = TaskMaster.objects.filter(task_id=as_int(body["task_id"])).only("team_id").first()
        if task is None:
            return _no_task()
        # The same answer for a comment that never existed, one that was deleted and another
        # task's number: the agent's tool refuses the same three the same way.
        if not TaskComments.objects.filter(
            task=task.task_id, comment_id=comment_id, is_deleted=False
        ).exists():
            return _no_comment()

        # The tools' rule (`check_emoji`), so the page and the agent agree on what a reaction
        # is: a Unicode emoji or a team's `:name:`, at most 64 characters, no text and no
        # control characters. The column had no bound at all.
        try:
            emoji = task_comment_reactions.check_emoji(
                body["reaction_emoji"], task.team_id, field="reaction_emoji"
            )
        except task_comment_reactions.ReactionRefused as refused:
            return Response({"error": str(refused)}, status=status.HTTP_400_BAD_REQUEST)

        # One reaction per person and emoji: a repeat answers with the row already there (200,
        # not 201) and tells nobody again. It used to make a second row, which the DELETE then
        # could not take back.
        added = task_comment_reactions.store_reaction(
            team_id=task.team_id,
            task_id=task.task_id,
            comment_id=comment_id,
            # The caller, not the body's `sender_id`, for the same reason as a comment's
            # author: the reaction notifies as them.
            user_id=request.user.id,
            emoji=emoji,
        )
        if added.created:
            # Mirror the reaction onto the v3 PM comment message so the comment author gets an
            # activity-feed row + web push. The legacy TaskCommentReactionFact alone writes NO v3
            # activity, so reacting to a task comment used to notify nobody.
            task_comment_reactions.announce_reaction(
                task_id=task.task_id,
                comment_id=comment_id,
                emoji=emoji,
                actor_id=request.user.id,
            )
        return Response(
            {
                **TaskCommentReactionFactSerializer(added.reaction).data,
                **_reaction_broadcast_context(task.task_id, comment_id, request.user),
                # The status code says it too (201 / 200), but the sockets handler's HTTP client
                # returns the body of any 2xx alike: this is what it reads to announce a live toast
                # for a NEW reaction only (MIP-1595). Additive; the row's own keys are unchanged.
                "created": added.created,
            },
            status=status.HTTP_201_CREATED if added.created else status.HTTP_200_OK,
        )

    def delete(self, request):
        team_id = request.GET.get("team_id")
        sender_id = request.GET.get("sender_id")
        task_id = request.GET.get("task_id")
        raw_comment_id = request.GET.get("comment_id")
        reaction_emoji = request.GET.get("reaction_emoji")

        if not team_id or not sender_id or not task_id or not raw_comment_id or not reaction_emoji:
            return Response(
                {
                    "error": "`team_id`, `sender_id`, `task_id`, `comment_id`, and `reaction_emoji` are required."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not can_access_task(task_id, request.user.id):
            return _no_task()
        if res := archived_task_response(task_id):
            return res
        # A comment id is a number, as on the POST above. `int()` of text was a ValueError (500).
        comment_id = as_int(raw_comment_id)
        if comment_id is None:
            return Response(
                {"error": "comment_id must be an integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Only ever the caller's own reaction. `sender_id` and `team_id` are still required, so
        # older clients keep working, but neither is read: the first no longer names whose
        # reaction to take back, and the task fixes the team. Every copy goes (a repeat POST
        # used to make a second row, and `.get()` on two was a 500). The emoji is matched as
        # stored, not held to the POST's rule, so a reaction written before that rule stays
        # removable. It never asks for the comment either: a reaction on a comment that has
        # since gone must still be takeable back.
        removed_ids = task_comment_reactions.delete_reactions(
            task_id=int(task_id),
            comment_id=comment_id,
            user_id=request.user.id,
            emoji=reaction_emoji,
        )
        if not removed_ids:
            return Response(
                {"error": "Reaction not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        # 200 with a body, not 204: the socket layer is this route's only caller, and it
        # broadcasts the removal from this answer. `requests` can't parse an empty 204, so the
        # handler saw an error on every removal and nobody else's view updated.
        return Response(
            {
                "message": "Reaction deleted successfully.",
                "reaction_id": removed_ids[0],
                "comment_id": comment_id,
                "task": int(task_id),
                "sender": str(request.user.id),
                **_reaction_broadcast_context(task_id, comment_id, request.user),
            },
            status=status.HTTP_200_OK,
        )


def _mentionable_ids(body, *, team_id, author_id) -> set[str]:
    """The people a comment's mention rows may name: those its stored body mentions, directly
    or through a group. Groups count only for an author who is a member of the team: nobody
    else sees them (MIP-1030), so for anyone else the answer must not depend on them."""
    users, groups = extract_mentioned_user_ids(body), extract_mention_group_ids(body)
    if not is_team_member(team_id, author_id):
        groups = set()
    return resolve_mentions(users, groups, team_id=team_id)


def _hidden_group_ids(body, *, team_id) -> set[str]:
    """Rows a group in `body` accounts for that an author who is not a member of the team is
    not told about (`author_mention_ids`, which filters the same people out of the GET)."""
    users, groups = extract_mentioned_user_ids(body), extract_mention_group_ids(body)
    return resolve_group_members(groups, team_id=team_id) - {str(as_uuid(u)) for u in users}


class TaskCommentMentionView(AuthenticatedAPIView):
    def post(self, request):
        body = body_object(request)
        if not can_access_task(body.get("task_id"), request.user.id):
            return _no_task()
        if res := archived_task_response(body.get("task_id"), request.user.id):
            return res
        mentioned = body.get("mentioned_user_ids")
        if "mentioned_user_ids" in body and not isinstance(mentioned, list):
            return Response(
                {"error": "Failed to create mentions."}, status=status.HTTP_400_BAD_REQUEST
            )
        if mentioned and (
            too_many := check_batch_size(mentioned, MAX_MENTIONS_PER_COMMENT, "mentioned_user_ids")
        ):
            return too_many
        # The author only (MIP-2823): genos-sockets writes the rows with the author's token.
        # Nothing to save, or no comment named, keeps this view's earlier answers.
        comment = None
        if mentioned and "comment_id" in body:
            comment = _own_comment(request, body.get("task_id"), body["comment_id"])
            if not comment:
                return _no_comment()
        res = []
        try:
            # A missing field is a KeyError here, answered by the `except` below with this
            # view's own 400 ("Failed to create mentions."), and only once there is a
            # mention to save: an empty list saves nothing and answers 201 whatever else
            # the body lacks. Kept as it was (a change here is a change in what 201 means).
            wanted = list(body["mentioned_user_ids"])
            if wanted:
                comment_id = int(body["comment_id"])
                body["team_id"]  # still required of the caller, though not what is stored
                # The team is the task's own, and only people the stored comment mentions
                # get a row (MIP-2849): the request names neither.
                team_id = task_team_id(body["task_id"])
                allowed = _mentionable_ids(
                    comment.comment_body, team_id=team_id, author_id=request.user.id
                )
                wanted = [u for u in wanted if str(as_uuid(u)) in allowed]
            with transaction.atomic():
                for mentioned_user_id in wanted:
                    serializer = TaskCommentMentionFactSerializer(
                        data={
                            "team": team_id,
                            "task": body["task_id"],
                            "comment_id": comment_id,
                            "mentioned_user": mentioned_user_id,
                        }
                    )
                    if not serializer.is_valid():
                        transaction.set_rollback(True)
                        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                    serializer.save()
                    res.append(serializer.data)
        except Exception:
            return Response(
                {"error": "Failed to create mentions."}, status=status.HTTP_400_BAD_REQUEST
            )

        return Response(res, status=status.HTTP_201_CREATED)

    def get(self, request):
        team_id = request.GET.get("team_id")
        task_id = request.GET.get("task_id")
        comment_id = request.GET.get("comment_id")

        if not team_id or not task_id or not comment_id:
            return Response(
                {"error": "team_id, task_id, and comment_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Mentions name people. Same gate as the comments themselves.
        if not can_access_task(task_id, request.user.id):
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)

        # Task and comment name the rows, as in POST and DELETE: the caller's selected team can
        # differ from the task's.
        mentions = TaskCommentMentionFact.objects.filter(
            task=task_id,
            comment_id=comment_id,
        ).values()

        mentioned_user_ids = []
        for mention in mentions:
            mentioned_user_ids.append(mention["mentioned_user_id"])

        # A guest is told only of the people mentioned directly (MIP-2810). The comment's author
        # has their own rule: genos-sockets diffs their edit against this list.
        comment = (
            TaskComments.objects.filter(task=task_id, comment_id=comment_id)
            .values("sender_id", "comment_body")
            .first()
        )
        body = comment and comment["comment_body"]
        if comment is not None and str(comment["sender_id"]) == str(request.user.id):
            mentioned_user_ids = author_mention_ids(
                mentioned_user_ids,
                team_id=task_team_id(task_id),
                author_id=request.user.id,
                body=body,
            )
        else:
            mentioned_user_ids = mention_reader(request.user.id)(
                mentioned_user_ids, team_id=task_team_id(task_id), body=body
            )

        return Response(mentioned_user_ids, status=status.HTTP_200_OK)

    def delete(self, request):
        team_id = request.GET.get("team_id")
        task_id = request.GET.get("task_id")
        comment_id = request.GET.get("comment_id")
        mentioned_user_ids = request.GET.get("mentioned_user_ids")

        if not team_id or not mentioned_user_ids or not task_id or not comment_id:
            return Response(
                {"error": "`team_id`, `mentioned_user_ids`, `task_id`, `comment_id` are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not can_access_task(task_id, request.user.id):
            return _no_task()
        if res := archived_task_response(task_id, request.user.id):
            return res
        # The author only (MIP-2823). Anyone else gets the missing-comment answer whether or not
        # the person is mentioned, so the status tells nothing about the rows.
        comment = _own_comment(request, task_id, comment_id)
        if not comment:
            return _no_comment()

        ids = [as_uuid(raw) for raw in str(mentioned_user_ids).split(",")]
        if None in ids:
            return Response(
                {"error": "`mentioned_user_ids` must be user ids."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # For an author outside the team every id is answered as done, row or no row, so the
        # answer says nothing about a group's members (MIP-2849).
        team_id = task_team_id(task_id)
        member = is_team_member(team_id, request.user.id)
        hidden = set() if member else _hidden_group_ids(comment.comment_body, team_id=team_id)

        try:
            with transaction.atomic():
                for mentioned_user_id in ids:
                    if str(mentioned_user_id) in hidden:
                        continue
                    # The task and comment name the row; the team is not the request's to say.
                    row = TaskCommentMentionFact.objects.filter(
                        task=int(task_id),
                        comment_id=comment.comment_id,
                        mentioned_user=mentioned_user_id,
                    ).first()
                    if row is not None:
                        row.delete()
                    elif member:
                        raise TaskCommentMentionFact.DoesNotExist
        except TaskCommentMentionFact.DoesNotExist:
            return Response(
                {"error": "Mention not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(
            {"message": "Mention deleted successfully."},
            status=status.HTTP_204_NO_CONTENT,
        )


class TaskBodyAttachmentView(AuthenticatedAPIView):
    def post(self, request):
        request_user_id = request.user.id

        data = {
            "task": request.data.get("task_id"),
            "uploader": request.data.get("uploader"),
            "body_attachment_url": request.FILES.get("body_attachment_file"),
        }

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["uploader"])):
            return res

        # The uploader was checked against the caller; the task never was.
        if not can_access_task(data["task"], request_user_id):
            return _no_task()
        if res := archived_task_response(data["task"], request.user.id):
            return res

        upload, res = check_attachment_upload(request.user, data["body_attachment_url"])
        if res:
            return res
        data["body_attachment_url"] = upload.file

        serializer = TaskBodyAttachmentFactSerializer(data=data)
        if serializer.is_valid():
            serializer.save(size_bytes=upload.size_bytes)
            res = {
                "taskId": serializer.data["task"],
                "uploader": serializer.data["uploader"],
                "attachmentId": serializer.data["attachment_id"],
                "taskBodyAttachmentUrl": serializer.data["body_attachment_url"],
                "tsCreated": serializer.data["ts_created_at"],
                "tsUpdated": serializer.data["ts_updated_at"],
                **upload.said(),
            }
            return Response(res, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


def _effective_status_by_task(other_tasks):
    """`{task_id: effective status}` for the 'other' endpoints of a set of dependency rows.

    The status the closed-ancestor rule reads (`services/task_ancestry`, MIP-1413): a task under
    a Closed or Deleted parent, grandparent or milestone reads as Closed or Deleted, whatever its
    own status. Two queries per team (edges are same-team, so one in practice), however many
    tasks. A task with no entry (no team, no project tree) is left out: its callers fall back to
    its own status.
    """
    ids_by_team: dict = {}
    for task in other_tasks:
        if task.team_id is not None:
            ids_by_team.setdefault(task.team_id, set()).add(task.task_id)
    out = {}
    for team_id, ids in ids_by_team.items():
        for task_id, found in task_ancestry.effective_statuses(ids, team_id).items():
            out[task_id] = found.status
    return out


def _hydrate_dependency_ref(dep, other_task, effective=None):
    """Shape a TaskDependency row + its 'other' endpoint for the API.

    `other_task` is the endpoint the caller doesn't already have — i.e.
    when the row appears in `blocking`, `other_task` is the blocked
    side; when it appears in `blockedBy`, `other_task` is the blocker.

    `effectiveStatus` is the status the closed-ancestor rule reads for that endpoint (MIP-1549),
    from `effective` (`_effective_status_by_task`); its own status when it has none. `status`
    stays the task's own, so a chip keeps showing what the row says. The client's Blocked badge
    asks `effectiveStatus`, so it agrees with the server's auto-Blocked flip (MIP-1544).
    """
    status_label = other_task.status or ""
    effective_label = (effective or {}).get(other_task.task_id) or status_label
    status_colors = status_color(status_label)
    return {
        "dependencyId": dep.id,
        "otherTaskId": other_task.task_id,
        "displayId": other_task.display_id,
        "projectId": other_task.project_id,
        "projectName": (other_task.project.project_name if other_task.project_id else None),
        "title": other_task.title,
        "status": {
            "code": 0,
            "status": status_label,
            "color": status_colors["chipColor"],
            "textColor": status_colors["textColor"],
        },
        "effectiveStatus": effective_label,
        "assigneeUserId": other_task.assignee_id,
        "isMilestone": other_task.is_milestone,
    }


def _openable_task_q(user_id, prefix):
    """`can_access_task` as a filter on the task at `prefix`.

    Each edge carries the other end's title, project and assignee, so an
    edge into a task the caller cannot open is not theirs to see either.
    The memberships are subqueries rather than a fetched id list, so the
    filter rides inside the query that reads the edges (the batch list
    has its query count pinned).
    """
    member_of = ProjectMembers.objects.filter(attendee=user_id).values("project_id")
    owned = ProjectMaster.objects.filter(owner=user_id).values("project_id")
    return (
        Q(**{f"{prefix}assignee_id": user_id})
        | Q(**{f"{prefix}reporter_id": user_id})
        | Q(**{f"{prefix}project_id__in": member_of})
        | Q(**{f"{prefix}project_id__in": owned})
    ) & not_in_gone_project(prefix)


# A longer loop keeps its two ends in the refusal and counts the middle.
_LOOP_NAMES_SHOWN = 7
_LOOP_TITLE_CHARS = 40


def _loop_refusal(loop, user_id):
    """The 400 text for an edge that would close `loop` (task ids, first repeated at the end).

    The chain can run through tasks the caller cannot open, or deleted ones: those are
    counted as links of the loop but not named.
    """
    named = {
        task.task_id: task
        for task in TaskMaster.objects.filter(
            _openable_task_q(user_id, ""), task_id__in=loop, is_deleted=False
        ).select_related("project")
    }

    def _name(task_id):
        task = named.get(task_id)
        if task is None:
            return "(a task you can't see)"
        title = task.title or ""
        if len(title) > _LOOP_TITLE_CHARS:
            title = title[: _LOOP_TITLE_CHARS - 1].rstrip() + "…"
        return f"{task.display_id} “{title}”" if task.display_id else f"“{title}”"

    if len(loop) > _LOOP_NAMES_SHOWN:
        head, tail = loop[:4], loop[-3:]
        names = [
            *map(_name, head),
            f"({len(loop) - len(head) - len(tail)} more)",
            *map(_name, tail),
        ]
    else:
        names = [_name(t) for t in loop]
    return (
        "This link would make a loop: " + " → ".join(names) + ", each blocking the next. "
        "To add it, remove one of the other links in that loop first."
    )


class TaskDependencyView(AuthenticatedAPIView):
    """CRUD for task↔task dependency edges.

    Endpoints (see urls/task/urls.py for the mounted paths):
      GET    ?task_id=<id>                     -> { blocking, blockedBy }
      POST   { blocker_task_id, blocked_task_id } -> created row
      DELETE /<id>/                            -> 204
    """

    def get(self, request):
        raw_task_id = request.GET.get("task_id")
        if not raw_task_id:
            return Response(
                {"error": "task_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            task_id = int(raw_task_id)
        except (TypeError, ValueError):
            return Response(
                {"error": "task_id must be an integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not can_access_task(task_id, request.user.id):
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)

        # `blocking` = rows where the current task is the blocker; the
        # "other" endpoint is the blocked side.
        # `blockedBy` = rows where the current task is the blocked one;
        # the "other" endpoint is the blocker.
        # Tombstones (either endpoint soft-deleted) are filtered so the
        # UI never shows ghosts, and so is any edge whose other end the
        # caller cannot open.
        user_id = request.user.id
        blocking_rows = (
            TaskDependency.objects.filter(blocker_task_id=task_id)
            .filter(_openable_task_q(user_id, "blocked_task__"))
            .select_related("blocked_task", "blocked_task__project")
            .exclude(blocked_task__is_deleted=True)
        )
        blocked_by_rows = (
            TaskDependency.objects.filter(blocked_task_id=task_id)
            .filter(_openable_task_q(user_id, "blocker_task__"))
            .select_related("blocker_task", "blocker_task__project")
            .exclude(blocker_task__is_deleted=True)
        )

        blocking_rows = list(blocking_rows)
        blocked_by_rows = list(blocked_by_rows)
        effective = _effective_status_by_task(
            [d.blocked_task for d in blocking_rows] + [d.blocker_task for d in blocked_by_rows]
        )
        return Response(
            {
                "blocking": [
                    _hydrate_dependency_ref(d, d.blocked_task, effective) for d in blocking_rows
                ],
                "blockedBy": [
                    _hydrate_dependency_ref(d, d.blocker_task, effective) for d in blocked_by_rows
                ],
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        blocker_task_id = request.data.get("blocker_task_id")
        blocked_task_id = request.data.get("blocked_task_id")
        if blocker_task_id is None or blocked_task_id is None:
            return Response(
                {"error": "blocker_task_id and blocked_task_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Clean message before falling through to the DB-level
        # CheckConstraint, which would raise IntegrityError.
        if str(blocker_task_id) == str(blocked_task_id):
            return Response(
                {"error": "A task cannot block itself."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        not_found = Response(
            {"error": "One or both tasks were not found."},
            status=status.HTTP_404_NOT_FOUND,
        )
        # Both ends: the 201 echoes the blocked task's title, project and
        # assignee, and the edge then shows on the blocker's side to
        # everyone who can open that one.
        if not (
            can_access_task(blocker_task_id, request.user.id)
            and can_access_task(blocked_task_id, request.user.id)
        ):
            return not_found
        for end in (blocker_task_id, blocked_task_id):
            if res := archived_task_response(end, request.user.id):
                return res

        try:
            blocker = TaskMaster.objects.select_related("project").get(
                task_id=blocker_task_id, is_deleted=False
            )
            blocked = TaskMaster.objects.select_related("project").get(
                task_id=blocked_task_id, is_deleted=False
            )
        except TaskMaster.DoesNotExist:
            return not_found

        if blocker.team_id is None or blocked.team_id is None:
            return Response(
                {"error": "Tasks without a team cannot participate in dependencies."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if blocker.team_id != blocked.team_id:
            return Response(
                {"error": "Cross-team dependencies are not allowed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if TaskDependency.objects.filter(
            blocker_task_id=blocked_task_id, blocked_task_id=blocker_task_id
        ).exists():
            return Response(
                {"error": "The reverse dependency already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if TaskDependency.objects.filter(
            blocker_task_id=blocker_task_id, blocked_task_id=blocked_task_id
        ).exists():
            return Response(
                {"error": "This dependency already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The longer loops: does the blocked task already block the blocker through others?
        if chain := path_along_blocks(blocker.team_id, blocked.task_id, blocker.task_id):
            return Response(
                {"error": _loop_refusal([*chain, blocked.task_id], request.user.id)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        dep = TaskDependency.objects.create(
            blocker_task=blocker,
            blocked_task=blocked,
            team_id=blocker.team_id,
            created_by=request.user if request.user.is_authenticated else None,
        )
        # Return the row hydrated as a Ref keyed against `blocked_task`
        # so the caller (which was viewing `blocker`) can drop it into
        # its `blocking` list without a refetch.
        return Response(
            _hydrate_dependency_ref(dep, blocked, _effective_status_by_task([blocked])),
            status=status.HTTP_201_CREATED,
        )

    def delete(self, request, dependency_id=None):
        if dependency_id is None:
            return Response(
                {"error": "dependency_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        dep = TaskDependency.objects.filter(pk=dependency_id).first()
        # An edge the caller could not see in either list is not theirs
        # to remove, so it needs both ends, as creating one does.
        if dep is None or not (
            can_access_task(dep.blocker_task_id, request.user.id)
            and can_access_task(dep.blocked_task_id, request.user.id)
        ):
            return Response(
                {"error": "Dependency not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        for end in (dep.blocker_task_id, dep.blocked_task_id):
            if res := archived_task_response(end, request.user.id):
                return res
        dep.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class TaskDependencyBatchListView(AuthenticatedAPIView):
    """Batched variant of `TaskDependencyView.get`:
    `GET /api/v2/task/dependency/list-for-tasks/?task_ids=1,2,3`.

    The task-graph diagram needs the dependency edges for EVERY node in
    the visible tree — per-task GETs meant one request (plus its own
    CORS preflight, since the preflight cache is keyed by exact URL)
    per node. This resolves the whole set in two indexed queries.

    Response: `{"dependencies_by_task": {"<taskId>": {"blocking": [...],
    "blockedBy": [...]}}}` — the per-task ref shape is identical to the
    single view (shared `_hydrate_dependency_ref`). Every requested id
    gets a key; unknown ids map to empty lists so one bad id can't fail
    the batch.
    """

    MAX_TASK_IDS = 500
    throttle_classes = with_defaults(BatchReadThrottle)

    def get(self, request):
        raw_ids = request.GET.get("task_ids") or ""
        try:
            task_ids = sorted({int(p) for p in raw_ids.split(",") if p.strip()})
        except ValueError:
            return Response(
                {"error": "task_ids must be a comma-separated list of integers."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(task_ids) > self.MAX_TASK_IDS:
            return Response(
                {"error": f"Too many task_ids (max {self.MAX_TASK_IDS})."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        by_task = {str(tid): {"blocking": [], "blockedBy": []} for tid in task_ids}
        if not task_ids:
            return Response({"dependencies_by_task": by_task}, status=status.HTTP_200_OK)

        # Both ends filtered: the requested ids are as walkable as the
        # single view's, which refuses a task the caller cannot open, and
        # this answers up to 500 of them at a time. An id the caller
        # cannot open keeps its empty lists, same as an unknown one.
        user_id = request.user.id
        blocking_rows = (
            TaskDependency.objects.filter(blocker_task_id__in=task_ids)
            .filter(_openable_task_q(user_id, "blocker_task__"))
            .filter(_openable_task_q(user_id, "blocked_task__"))
            .select_related("blocked_task", "blocked_task__project")
            .exclude(blocked_task__is_deleted=True)
            # The task asked about is held to the rule the single list's gate applies
            # (`can_access_task`): a soft-deleted one keeps its empty lists (MIP-1572).
            .exclude(blocker_task__is_deleted=True)
        )
        blocked_by_rows = (
            TaskDependency.objects.filter(blocked_task_id__in=task_ids)
            .filter(_openable_task_q(user_id, "blocked_task__"))
            .filter(_openable_task_q(user_id, "blocker_task__"))
            .select_related("blocker_task", "blocker_task__project")
            .exclude(blocker_task__is_deleted=True)
            .exclude(blocked_task__is_deleted=True)
        )
        blocking_rows = list(blocking_rows)
        blocked_by_rows = list(blocked_by_rows)
        effective = _effective_status_by_task(
            [d.blocked_task for d in blocking_rows] + [d.blocker_task for d in blocked_by_rows]
        )
        for d in blocking_rows:
            by_task[str(d.blocker_task_id)]["blocking"].append(
                _hydrate_dependency_ref(d, d.blocked_task, effective)
            )
        for d in blocked_by_rows:
            by_task[str(d.blocked_task_id)]["blockedBy"].append(
                _hydrate_dependency_ref(d, d.blocker_task, effective)
            )
        return Response({"dependencies_by_task": by_task}, status=status.HTTP_200_OK)
