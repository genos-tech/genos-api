import logging

from django.db import transaction
from django.db.models import Case, CharField, F, IntegerField, Q, Value, When
from django.db.models.functions import Concat
from rest_framework import status
from rest_framework.response import Response

from apis.request_id import describe_exception, error_response
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.search_engine.acl_dirty import mark_projects_dirty
from origin.search_engine.quota import NOTE_CREATE_KEY, increment_usage
from origin.serializers.note.note_serializers import *
from origin.services.archive import (
    archived_project_of_task,
    archived_project_response,
    archived_task_note_response,
)
from origin.services.note_delete import DeleteRefused, delete_note
from origin.services.note_role_revoke import (
    restore_task_roles_on_move,
    revoke_task_roles_on_move,
)
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.forged_fields import refuse_forged_fields, stored_values
from origin.views.utils.html_note_refusal import html_note_put_refusal
from origin.views.utils.mention_handler import (
    extractMentionedUsers,
    mention_delta_for_viewer,
    mention_ids_filter,
    mentions_in_tables,
    resolve_mentions,
)
from origin.views.utils.mention_membership import non_member_mentions
from origin.views.utils.note_role import (
    ROLE_EDITOR,
    ROLE_OWNER,
    get_effective_role,
    require_read_role,
    require_write_role,
)
from origin.views.utils.note_version import (
    snapshot_note_version,
    ts_edited,
)
from origin.views.utils.quota_guards import check_monthly_creation_quota
from origin.views.utils.request_validators import (
    as_int,
    validate_request_data,
    validate_request_user,
)
from origin.views.utils.scope_guards import (
    can_access_task,
    is_project_member,
    require_team_participant_or_response,
    shared_projects_open_from,
    shared_task_notes_q,
)
from origin.views.utils.upload_validation import check_attachment_upload

logger = logging.getLogger(__name__)

NOTE_TYPE = 2  # Task Notes

# Columns of a note that its autosave PUT never changes (MIP-1018).
TASK_NOTE_SERVER_OWNED_FIELDS = (
    "team",
    "project",
    "owner",
    "task",
    "parent_note_id",
    "mentioned_user_ids",
)


# MIP-1667: a note's row names EVERY task above its own, not only the immediate parent, so the sidebar
# can put a sub-task's folder inside its parent's, at any depth. The server's own tree walkers stop
# at 64 levels (`task_tree_consistency`); so does this.
MAX_ANCESTOR_DEPTH = 64


def _ancestor_nodes(team_id, task_ids, shared_projects=None):
    """`{task_id: node}` for each of `task_ids` and for every task above them.

    One query per LEVEL of the tree (a handful), never one per note. A task that is not there (deleted,
    or another team's) is simply missing from the map; a cycle ends the walk because a task already
    read is not read again. `shared_projects` (`{owner team: project ids}`) adds the live tasks of
    those projects.
    """
    within = Q(team=team_id)
    for owner_team_id, project_ids in (shared_projects or {}).items():
        within |= Q(team=owner_team_id, project__in=project_ids, is_deleted=False)
    nodes = {}
    frontier = {task_id for task_id in task_ids if task_id is not None}
    for _ in range(MAX_ANCESTOR_DEPTH):
        frontier -= nodes.keys()
        if not frontier:
            break
        parents = set()
        rows = (
            TaskMaster.objects.filter(within, task_id__in=frontier)
            .select_related("project")
            .only(
                "task_id",
                "title",
                "is_milestone",
                "status",
                "project",
                "project_task_number",
                "parent_task_id",
            )
        )
        for task in rows:
            nodes[task.task_id] = {
                "taskId": task.task_id,
                "title": task.title,
                "displayId": task.display_id,
                "isMilestone": task.is_milestone,
                "status": task.status,
                "parentTaskId": task.parent_task_id,
            }
            if task.parent_task_id is not None:
                parents.add(task.parent_task_id)
        frontier = parents
    return nodes


def _ancestor_chain(task_id, parent_task_id, nodes):
    """The task's ancestors, ROOT FIRST and ending at its parent: `[{taskId, title, displayId,
    isMilestone, status}]` (`status` is read in the same query as the rest, so the sidebar can hide
    the folders of Closed or Rejected milestones, MIP-3422). A milestone's tasks hang off its backing task, so that task is the first entry
    for any task in a milestone.

    Stops at a task `nodes` does not hold and at a cycle (the task itself counts), so a damaged tree
    gives a shorter chain, never a loop. `[]` for a task with no parent.
    """
    chain, seen = [], {task_id}
    current = parent_task_id
    while current is not None and current not in seen and current in nodes:
        seen.add(current)
        node = nodes[current]
        chain.append(
            {key: node[key] for key in ("taskId", "title", "displayId", "isMilestone", "status")}
        )
        if len(chain) >= MAX_ANCESTOR_DEPTH:
            break
        current = node["parentTaskId"]
    chain.reverse()
    return chain


def _task_hierarchy_fields(team_id, task_id):
    """Resolve the Project → Milestone → Task → Subtask fields the meta
    endpoint exposes for one task. Shared by POST (so the sidebar can
    place a newly-created note without a full meta refetch) and
    TaskNoteMoveView (same need after a re-anchor). Missing task → all
    Nones; the next meta refetch fills in the right fields."""
    fields = {
        "taskTitle": None,
        "displayId": None,
        "projectName": None,
        "parentTaskId": None,
        "isMilestone": False,
        "taskStatus": None,
        "milestoneId": None,
        "milestoneTitle": None,
        "parentTaskTitle": None,
        "parentTaskIsMilestone": None,
        "parentTaskDisplayId": None,
        "ancestors": [],
    }
    try:
        task = TaskMaster.objects.select_related("milestone", "project").get(task_id=task_id)
    except TaskMaster.DoesNotExist:
        return fields
    # `taskTitle` / `projectName` mirror the fields the meta endpoint
    # returns. Without them, the sidebar would render "Task #<id>" /
    # "Project <id>" until the next full meta refetch. `displayId`
    # surfaces the human-readable "<code>-<n>" id (same fallback
    # semantics as `TaskMaster.display_id`).
    fields["taskTitle"] = task.title
    fields["displayId"] = task.display_id
    fields["projectName"] = task.project.project_name if task.project else None
    fields["parentTaskId"] = task.parent_task_id
    fields["isMilestone"] = task.is_milestone
    fields["taskStatus"] = task.status
    fields["milestoneId"] = task.milestone_id
    fields["milestoneTitle"] = task.milestone.title if task.milestone else None
    if task.parent_task_id is not None:
        nodes = _ancestor_nodes(team_id, [task.parent_task_id])
        parent = nodes.get(task.parent_task_id)
        fields["parentTaskTitle"] = parent["title"] if parent else None
        fields["parentTaskIsMilestone"] = parent["isMilestone"] if parent else None
        fields["parentTaskDisplayId"] = parent["displayId"] if parent else None
        fields["ancestors"] = _ancestor_chain(task.task_id, task.parent_task_id, nodes)
    return fields


def _accessible_task_note_ids(team_id, user_id):
    """Notes the user can see: project-member notes + explicitly granted notes."""
    project_ids = list(
        ProjectMembers.objects.filter(team=team_id, attendee=user_id).values_list(
            "project_id", flat=True
        )
    )
    project_note_ids = set(
        TaskNoteMaster.objects.filter(team=team_id, project__in=project_ids).values_list(
            "note_id", flat=True
        )
    )
    explicit_note_ids = set(
        NotePermissionMaster.objects.filter(
            team=team_id, user=user_id, note_type=NOTE_TYPE
        ).values_list("note_id", flat=True)
    )
    return project_note_ids | explicit_note_ids


def _accessible_task_notes_q(team_id, user_id):
    """The same notes as `_accessible_task_note_ids`, as a filter on `TaskNoteMaster`: subqueries
    in the list's own query, instead of three reads and the ids sent back as parameters."""
    return Q(
        project__in=ProjectMembers.objects.filter(team=team_id, attendee=user_id).values(
            "project_id"
        )
    ) | Q(
        note_id__in=NotePermissionMaster.objects.filter(
            team=team_id, user=user_id, note_type=NOTE_TYPE
        ).values("note_id")
    )


def _listed_task_notes_q(team_id, user_id, own):
    """The notes a team's Notes lists show: the team's own (`own`), and the task notes of the
    projects shared with it that the person can open there."""
    condition = Q(team=team_id) & own
    shared = shared_task_notes_q(user_id, team_id)
    return condition if shared is None else condition | shared


def _role_map(user_id, note_ids):
    """Map note_id -> role_id from explicit NotePermissionMaster rows."""
    return {
        row["note_id"]: row["role_id"]
        for row in NotePermissionMaster.objects.filter(
            user=user_id, note_type=NOTE_TYPE, note_id__in=list(note_ids)
        ).values("note_id", "role_id")
    }


class AllTaskNotesView(AuthenticatedAPIView):
    def get(self, request):
        request_user_id = request.user.id

        data = {"team_id": request.GET.get("team_id"), "user_id": request.GET.get("user_id")}

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["user_id"])):
            return res

        accessible = _accessible_task_note_ids(data["team_id"], request_user_id)
        listed = _listed_task_notes_q(data["team_id"], request_user_id, Q(note_id__in=accessible))

        notes = list(
            TaskNoteMaster.objects.filter(listed)
            .annotate(
                noteType=Value(NOTE_TYPE, output_field=IntegerField()),
                teamId=F("team"),
                ownerId=F("owner"),
                noteId=F("note_id"),
                parentNoteId=F("parent_note_id"),
                projectId=F("project"),
                taskId=F("task"),
                tsCreated=F("ts_created_at"),
                tsUpdated=F("ts_updated_at"),
                bodyFormat=F("body_format"),
            )
            .order_by("-tsUpdated")
            .values(
                "noteType",
                "teamId",
                "ownerId",
                "noteId",
                "parentNoteId",
                "projectId",
                "taskId",
                "title",
                "body",
                "tsCreated",
                "tsUpdated",
                "bodyFormat",
            )
        )

        role_map = _role_map(request_user_id, [n["noteId"] for n in notes])
        for n in notes:
            n["roleId"] = role_map.get(n["noteId"], ROLE_EDITOR)

        return Response(notes, status=status.HTTP_200_OK)


class AllTaskNoteMetaView(AuthenticatedAPIView):
    def get(self, request):
        request_user_id = request.user.id

        data = {"team_id": request.GET.get("team_id"), "user_id": request.GET.get("user_id")}

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["user_id"])):
            return res

        listed = _listed_task_notes_q(
            data["team_id"],
            request_user_id,
            _accessible_task_notes_q(data["team_id"], request_user_id),
        )

        # The five fields (parentTaskId, isMilestone, milestoneId,
        # milestoneTitle, plus parentTaskTitle resolved below) let the
        # frontend sidebar group notes by Project → Milestone → Task →
        # Subtask without having to load full task metadata client-side.
        # `task__milestone` adds one JOIN for the milestone title.
        #
        # Scope: in the team's own notes, the union of project-member notes
        # and notes the user has an explicit NotePermissionMaster grant on,
        # so shared-out task notes show up even if the user isn't a
        # project member; plus those of the projects shared with the team.
        notes = list(
            TaskNoteMaster.objects.filter(listed)
            .select_related("project", "task", "task__milestone")
            .annotate(
                noteType=Value(NOTE_TYPE, output_field=IntegerField()),
                noteId=F("note_id"),
                parentNoteId=F("parent_note_id"),
                taskId=F("task"),
                projectId=F("project"),
                projectName=F("project__project_name"),
                taskTitle=F("task__title"),
                # Mirror `TaskMaster.display_id` at the DB level so the
                # sidebar's task-folder label can render "<code>-<n>"
                # without an extra lookup. NULL when either side is
                # missing — frontend `formatTaskDisplayId` falls back to
                # "#<taskId>".
                displayId=Case(
                    When(
                        Q(task__project__code__isnull=False)
                        & Q(task__project_task_number__isnull=False),
                        then=Concat(
                            F("task__project__code"),
                            Value("-"),
                            F("task__project_task_number"),
                            output_field=CharField(),
                        ),
                    ),
                    default=Value(None),
                    output_field=CharField(),
                ),
                parentTaskId=F("task__parent_task_id"),
                isMilestone=F("task__is_milestone"),
                taskStatus=F("task__status"),
                milestoneId=F("task__milestone_id"),
                milestoneTitle=F("task__milestone__title"),
                tsUpdated=F("ts_updated_at"),
                bodyFormat=F("body_format"),
            )
            .order_by("-tsUpdated")
            .values(
                "noteType",
                "noteId",
                "parentNoteId",
                "projectId",
                "taskId",
                "projectName",
                "taskTitle",
                "displayId",
                "parentTaskId",
                "isMilestone",
                "taskStatus",
                "milestoneId",
                "milestoneTitle",
                "title",
                "tsUpdated",
                "bodyFormat",
            )
        )

        # `TaskMaster.parent_task_id` is a plain BigIntegerField (not a
        # ForeignKey), so `task__parent_task__title` won't resolve through
        # the ORM. Resolve `(title, is_milestone)` for the distinct set of
        # parent task ids in one extra query and stamp them onto each note
        # row. `parentTaskIsMilestone` lets the frontend collapse the case
        # where a note's parent task is itself the milestone's backing task
        # — without it, the sidebar would show a duplicate "Task N" folder
        # underneath the milestone folder that already represents task N.
        parent_ids = {row["parentTaskId"] for row in notes if row["parentTaskId"] is not None}
        # One read per LEVEL of the task tree gives the parent AND every ancestor above it
        # (MIP-1667): `ancestors` is the chain root first, so the sidebar can nest a sub-task's
        # folder inside its parent's, at any depth. Each node carries its `displayId` (computed
        # from project.code + project_task_number), the label of its folder.
        nodes = _ancestor_nodes(
            data["team_id"],
            parent_ids,
            shared_projects_open_from(request_user_id, data["team_id"]) if notes else None,
        )
        for row in notes:
            parent = nodes.get(row["parentTaskId"])
            row["parentTaskTitle"] = parent["title"] if parent else None
            row["parentTaskIsMilestone"] = parent["isMilestone"] if parent else None
            row["parentTaskDisplayId"] = parent["displayId"] if parent else None
            row["ancestors"] = _ancestor_chain(row["taskId"], row["parentTaskId"], nodes)

        return Response(notes, status=status.HTTP_200_OK)


def _refuse_task_note_access(request, team_id, task_id):
    """The refusal of a note on a task the caller cannot reach, or None."""
    # The note goes on a task the caller can open, in a team they take part in.
    if not can_access_task(task_id, request.user.id):
        return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
    return require_team_participant_or_response(request.user, team_id)


def _refuse_project_note_access(request, team_id, project_id):
    """The refusal of a project note with no task, or None: a live project of the named team that
    the caller owns or is a member of (the rule of the `create_note` tool)."""
    if res := require_team_participant_or_response(request.user, team_id):
        return res
    project_id = as_int(project_id)
    if (
        project_id is None
        or not is_project_member(project_id, request.user.id, live_only=True)
        or not ProjectMaster.objects.filter(project_id=project_id, team_id=team_id).exists()
    ):
        return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
    return None


class TaskNoteMasterView(AuthenticatedAPIView):
    def get(self, request):
        data = {
            "team": request.GET.get("team_id"),
            "project_id": request.GET.get("project_id"),
            "task_id": request.GET.get("task_id"),
        }

        if res := validate_request_data(data):
            return res
        # Every scope value here came from the query string. Task notes
        # are readable by whoever can read the task, so reuse that rule
        # rather than inventing a second one.
        if not can_access_task(data["task_id"], request.user.id):
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)

        task_notes = (
            TaskNoteMaster.objects.filter(
                team=data["team"],
                project=data["project_id"],
                task=data["task_id"],
            )
            .annotate(
                noteType=Value(NOTE_TYPE, output_field=IntegerField()),
                teamId=F("team"),
                ownerId=F("owner"),
                noteId=F("note_id"),
                taskId=F("task"),
                projectId=F("project"),
                parentNoteId=F("parent_note_id"),
                tsCreated=F("ts_created_at"),
                tsUpdated=F("ts_updated_at"),
                tsEdited=ts_edited(NOTE_TYPE),
                bodyFormat=F("body_format"),
            )
            .order_by("tsCreated")  # ASC by created at
            .values(
                "noteType",
                "teamId",
                "ownerId",
                "noteId",
                "parentNoteId",
                "projectId",
                "taskId",
                "title",
                "body",
                "tsCreated",
                "tsUpdated",
                "tsEdited",
                "bodyFormat",
            )
        )

        return Response(list(task_notes), status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        request_user_id = request.user.id

        data = {
            "team": request.data.get("team_id"),
            "owner": request.data.get("user_id"),
            "project": request.data.get("project_id"),
            "task": request.data.get("task_id"),
            "title": request.data.get("title"),
            "body": request.data.get("body"),
        }

        # A project note may belong to no task (the `create_note` tool makes such notes).
        required = {key: value for key, value in data.items() if key != "task"}
        if res := validate_request_data(required):
            return res

        if res := validate_request_user(str(request_user_id), str(data["owner"])):
            return res

        if data["task"] is None:
            res = _refuse_project_note_access(request, data["team"], data["project"])
        else:
            res = _refuse_task_note_access(request, data["team"], data["task"])
        if res:
            return res

        # The named project AND the task's own project: the body's `project_id` is the client's, so
        # a live one could be paired with a task of an archived project. Only a project the caller is
        # on is checked, so the answer never says whether someone else's project is archived.
        for project_id in (data["project"], archived_project_of_task(data["task"])):
            if is_project_member(project_id, request_user_id) and (
                res := archived_project_response(project_id)
            ):
                return res

        # Under the task's own project, never another the client names.
        if data["task"] is not None and not (
            TaskMaster.objects.filter(task_id=data["task"], project_id=data["project"]).exists()
        ):
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)

        # Tier quota: monthly note-creation cap (shared across
        # personal / task / chat notes).
        if res := check_monthly_creation_quota(request_user_id, NOTE_CREATE_KEY, "note_create"):
            return res

        data["parent_note_id"] = request.data.get("parent_note_id")
        # A sub-note stays on its parent's task, or, with no task, in its parent's project.
        if data["parent_note_id"] is not None:
            parent_id = as_int(data["parent_note_id"])
            if data["task"] is None:
                parents = TaskNoteMaster.objects.filter(
                    note_id=parent_id,
                    team=data["team"],
                    project=data["project"],
                    task__isnull=True,
                )
            else:
                parents = TaskNoteMaster.objects.filter(note_id=parent_id, task_id=data["task"])
            if (
                not parents.exists()
                or get_effective_role(request_user_id, NOTE_TYPE, parent_id) is None
            ):
                return Response(
                    {"error": "Parent note not found."}, status=status.HTTP_400_BAD_REQUEST
                )

        serializer = TaskNoteMasterSerializer(data=data)
        if serializer.is_valid():
            try:
                # Wrap the database operations in a transaction
                with transaction.atomic():
                    # First, create the main note
                    # The serializer's save() method will call its .create() method
                    serializer.save()

                    note = {
                        "teamId": serializer.data["team"],
                        "ownerId": serializer.data["owner"],
                        "noteType": NOTE_TYPE,
                        "noteId": serializer.data["note_id"],
                        "parentNoteId": serializer.data["parent_note_id"],
                        "projectId": serializer.data["project"],
                        "taskId": serializer.data["task"],
                        "title": serializer.data["title"],
                        "body": serializer.data["body"],
                        "tsCreated": serializer.data["ts_created_at"],
                        "tsUpdated": serializer.data["ts_updated_at"],
                    }

                    # Stamp the same Project → Milestone → Task → Subtask
                    # hierarchy fields the meta endpoint exposes so the
                    # sidebar can place the newly-created note in the
                    # correct folder without waiting for a full meta
                    # refetch.
                    note.update(_task_hierarchy_fields(data["team"], data["task"]))
                    if data["task"] is None:
                        note["projectName"] = serializer.instance.project.project_name

                    # Second, create the associated role for that note
                    team_obj = TeamMaster.objects.get(team_id=data["team"])
                    NotePermissionMaster.objects.create(
                        team=team_obj,
                        user=CustomUser.objects.get(id=request_user_id),
                        note_id=note["noteId"],
                        note_type=NOTE_TYPE,
                        role_id=ROLE_OWNER,
                    )

                    # Third, write the initial version snapshot (v1).
                    snapshot_note_version(
                        team=team_obj,
                        editor=request.user,
                        note_type=NOTE_TYPE,
                        note_id=note["noteId"],
                        title=note["title"],
                        body=note["body"],
                    )

            except Exception as e:
                # The cause goes to the log, not to the client (MIP-622).
                return error_response(
                    "task note create failed", e, message="Failed to create note and role."
                )

            increment_usage(str(request_user_id), NOTE_CREATE_KEY)

            # If the transaction is successful, return the created note data
            return Response(note, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def put(self, request):
        request_user_id = request.user.id

        data = {
            "note_id": request.data.get("note_id"),
            "title": request.data.get("title"),
        }
        # No `body` key at all: a rename, which leaves the stored body as it is. The app's
        # copy can be older than an agent's write (MIP-2819).
        if "body" in request.data:
            data["body"] = request.data.get("body")

        if res := validate_request_data(data):
            return res

        if res := require_write_role(request_user_id, NOTE_TYPE, data["note_id"]):
            return res

        if res := archived_task_note_response(data["note_id"]):
            return res

        try:
            note = TaskNoteMaster.objects.get(note_id=data["note_id"])
        except TaskNoteMaster.DoesNotExist:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        # An HTML note's text is made from its page (MIP-2218): guide, write nothing.
        if res := html_note_put_refusal(note):
            return res

        # An autosave changes the title and the body, and the app sends nothing
        # else (moves have their own endpoints). The whole request used to reach
        # a partial `__all__` serializer, so a writer could also take the note's
        # `owner`, re-file it, or point it at another team, project or channel,
        # past the move endpoints' checks. The note's own value is accepted and
        # unused; any other is a 400 (MIP-1018).
        if res := refuse_forged_fields(
            request.data, stored_values(note, TASK_NOTE_SERVER_OWNED_FIELDS)
        ):
            return res
        update_data = {key: data[key] for key in ("title", "body") if key in data}
        previous_body = note.body

        # Mirror personal/task body PUT: walk BlockNote body, dedupe
        # direct user + group-expanded mentions, persist the full set,
        # and return the three lists the socket handler needs.
        newly_mentioned_user_ids = []
        all_mentioned_user_ids = []
        removed_user_ids = []
        if "body" in update_data:
            extract_user_handler = extractMentionedUsers()
            extract_user_handler.extract(update_data["body"])
            full_mentioned = resolve_mentions(
                extract_user_handler.mentioned_user_ids,
                extract_user_handler.mentioned_group_ids,
                team_id=note.team_id,
            )
            update_data["mentioned_user_ids"] = list(full_mentioned)

            prev_set = set(note.mentioned_user_ids or [])
            # Only for what is new: a retraction goes by the stored set alone.
            in_tables = mentions_in_tables(previous_body, team_id=note.team_id)
            newly_mentioned_user_ids = list(full_mentioned - prev_set - in_tables)
            removed_user_ids = list(prev_set - full_mentioned)
            all_mentioned_user_ids = list(full_mentioned)

        serializer = TaskNoteMasterSerializer(note, data=update_data, partial=True)
        if serializer.is_valid():
            serializer.save()
            try:
                snapshot_note_version(
                    team=note.team,
                    editor=request.user,
                    note_type=NOTE_TYPE,
                    note_id=note.note_id,
                    title=note.title,
                    body=note.body,
                )
            except Exception as e:
                logger.warning(
                    "NoteVersion snapshot failed for task note %s: %s",
                    note.note_id,
                    describe_exception(e),
                )
            # A guest is told only of the people mentioned directly (MIP-2798).
            shown = mention_ids_filter(
                team_id=note.team_id, viewer_id=request.user.id, body=note.body
            )
            newly_mentioned_user_ids, all_mentioned_user_ids, removed_user_ids = (
                mention_delta_for_viewer(
                    team_id=note.team_id,
                    viewer_id=request.user.id,
                    previous_body=previous_body,
                    body=note.body,
                    newly=newly_mentioned_user_ids,
                    current=all_mentioned_user_ids,
                    removed=removed_user_ids,
                )
            )
            return Response(
                {
                    **serializer.data,
                    "mentioned_user_ids": shown(serializer.data["mentioned_user_ids"]),
                    "newly_mentioned_user_ids": newly_mentioned_user_ids,
                    "all_mentioned_user_ids": all_mentioned_user_ids,
                    "removed_user_ids": removed_user_ids,
                    # A task note is readable by PROJECT members, so a
                    # mention outside the project 403s on open.
                    "nonMemberMentions": non_member_mentions(
                        newly_mentioned_user_ids,
                        project_id=note.project_id,
                        exclude_user_ids=[request_user_id],
                    ),
                },
                status=status.HTTP_200_OK,
            )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request):
        request_user_id = request.user.id

        data = {
            "team": request.GET.get("team_id"),
            "note_id": request.GET.get("note_id"),
        }

        if res := validate_request_data(data):
            return res

        if res := require_write_role(request_user_id, NOTE_TYPE, data["note_id"]):
            return res

        if res := archived_task_note_response(data["note_id"]):
            return res

        try:
            delete_note(team_id=data["team"], family="task", note_id=data["note_id"])
        except DeleteRefused as refused:
            return Response({"error": refused.message, **refused.extra}, status=refused.status)
        return Response(
            {"message": "Note deleted successfully."},
            status=status.HTTP_204_NO_CONTENT,
        )


class SingleTaskNoteView(AuthenticatedAPIView):
    def get(self, request):
        request_user_id = request.user.id

        data = {
            "team": request.GET.get("team_id"),
            "note_id": request.GET.get("note_id"),
        }

        if res := validate_request_data(data):
            return res

        if res := require_read_role(request_user_id, NOTE_TYPE, data["note_id"], data["team"]):
            return res

        role = get_effective_role(request_user_id, NOTE_TYPE, data["note_id"], data["team"])

        task_notes = (
            TaskNoteMaster.objects.filter(team=data["team"], note_id=data["note_id"])
            .annotate(
                noteType=Value(NOTE_TYPE, output_field=IntegerField()),
                roleId=Value(role, output_field=IntegerField()),
                teamId=F("team"),
                ownerId=F("owner"),
                noteId=F("note_id"),
                projectId=F("project"),
                taskId=F("task"),
                parentNoteId=F("parent_note_id"),
                tsCreated=F("ts_created_at"),
                tsUpdated=F("ts_updated_at"),
                tsEdited=ts_edited(NOTE_TYPE),
                bodyFormat=F("body_format"),
            )
            .values(
                "noteType",
                "teamId",
                "ownerId",
                "roleId",
                "noteId",
                "parentNoteId",
                "projectId",
                "taskId",
                "title",
                "body",
                "tsCreated",
                "tsUpdated",
                "tsEdited",
                "bodyFormat",
            )
        )

        if len(task_notes) == 0:
            return Response(
                {"error": "Note not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(task_notes[0], status=status.HTTP_200_OK)


class TaskNoteAttachmentView(AuthenticatedAPIView):
    def post(self, request):
        request_user_id = request.user.id

        data = {
            "note": request.data.get("note_id"),
            "uploader": request.data.get("uploader"),
            "note_attachment_url": request.FILES.get("note_attachment_file"),
        }

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["uploader"])):
            return res

        if res := require_write_role(request_user_id, NOTE_TYPE, data["note"]):
            return res

        if res := archived_task_note_response(data["note"]):
            return res

        upload, res = check_attachment_upload(request.user, data["note_attachment_url"])
        if res:
            return res
        data["note_attachment_url"] = upload.file

        serializer = TaskNoteAttachmentFactSerializer(data=data)
        if serializer.is_valid():
            serializer.save(size_bytes=upload.size_bytes)
            res = {
                "noteType": NOTE_TYPE,
                "noteId": serializer.data["note"],
                "uploader": serializer.data["uploader"],
                "attachmentId": serializer.data["attachment_id"],
                "noteAttachmentUrl": serializer.data["note_attachment_url"],
                "tsCreated": serializer.data["ts_created_at"],
                "tsUpdated": serializer.data["ts_updated_at"],
                **upload.said(),
            }
            return Response(res, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class TaskNoteMoveView(AuthenticatedAPIView):
    """Re-anchor a task note (and its whole descendant subtree) to a
    different task. The sidebar's DnD "drop note onto another task
    folder" lands here.

    Design notes:
      - Dedicated endpoint rather than the generic PUT: the PUT's
        None-strip contract is load-bearing for autosave, and a move
        needs target validation + a descendant cascade that don't
        belong in the field-update path.
      - `project` is ALWAYS derived from the target task, never
        client-supplied, so a task/project mismatch can't be written.
      - The cascade `.update()` explicitly bumps `ts_updated_at` so the
        incremental OpenSearch reindex (`opensearch_reindex
        --since-minutes N` cron, filters ts_updated_at__gte) re-ingests
        every moved note with the NEW project's ACL. Without it, old
        project members would keep finding the moved sub-notes in
        Spotlight until a full reindex.
    """

    def put(self, request):
        from django.utils import timezone

        request_user_id = request.user.id

        data = {
            "team_id": request.data.get("team_id"),
            "user_id": request.data.get("user_id"),
            "note_id": request.data.get("note_id"),
            "task_id": request.data.get("task_id"),
        }

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["user_id"])):
            return res

        if res := require_write_role(request_user_id, NOTE_TYPE, data["note_id"]):
            return res

        if res := archived_task_note_response(data["note_id"]):
            return res

        try:
            note = TaskNoteMaster.objects.get(team=data["team_id"], note_id=data["note_id"])
        except TaskNoteMaster.DoesNotExist:
            return Response({"error": "Note not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            target_task = TaskMaster.objects.get(team=data["team_id"], task_id=data["task_id"])
        except TaskMaster.DoesNotExist:
            return Response({"error": "Target task not found."}, status=status.HTTP_404_NOT_FOUND)

        # The mover must be a member of the target task's project —
        # mirrors the implicit-access rule in `_accessible_task_note_ids`.
        if not ProjectMembers.objects.filter(
            team=data["team_id"], attendee=request_user_id, project=target_task.project_id
        ).exists():
            return Response(
                {"error": "You are not a member of the target task's project."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if res := archived_project_response(target_task.project_id):
            return res

        now = timezone.now()
        with transaction.atomic():
            # Read BEFORE the notes are re-filed: the Owner rows of people who are not on the
            # target project end below (MIP-1493).
            moves = [(note.note_id, note.project_id)]
            note.task = target_task
            note.project = target_task.project
            # A parent that is not on the target task is left behind.
            if (
                note.parent_note_id is not None
                and not TaskNoteMaster.objects.filter(
                    note_id=note.parent_note_id, task=target_task
                ).exists()
            ):
                note.parent_note_id = None
            note.save(update_fields=["task", "project", "parent_note_id", "ts_updated_at"])

            # Cascade to the whole descendant subtree (parent_note_id is
            # a plain int — walk level by level). Children must follow
            # the root note to the new task, or the task-scoped listing
            # and the sidebar grouping would diverge. The explicit
            # ts_updated_at bump is what routes them into the
            # incremental reindex window (ACL refresh — see class doc).
            visited = {note.note_id}
            frontier = [note.note_id]
            while frontier:
                children = list(
                    TaskNoteMaster.objects.filter(team=data["team_id"], parent_note_id__in=frontier)
                    .exclude(note_id__in=visited)
                    .values_list("note_id", "project_id")
                )
                child_ids = [c[0] for c in children]
                if not child_ids:
                    break
                moves.extend(children)
                TaskNoteMaster.objects.filter(note_id__in=child_ids).update(
                    task=target_task,
                    project=target_task.project,
                    ts_updated_at=now,
                )
                visited.update(child_ids)
                frontier = child_ids

            revoke_task_roles_on_move(moves=moves, target_project_id=target_task.project_id)
            # ... and a move to a project the author is on writes back what an earlier move ended.
            restore_task_roles_on_move(moves=moves, target_project_id=target_task.project_id)
            # Refreshes the destination in search, the notes' summaries with it.
            if any(old != target_task.project_id for _, old in moves):
                mark_projects_dirty([target_task.project_id])

        res = {
            "noteType": NOTE_TYPE,
            "noteId": note.note_id,
            "parentNoteId": note.parent_note_id,
            "projectId": target_task.project_id,
            "taskId": target_task.task_id,
            "title": note.title,
            "tsUpdated": note.ts_updated_at,
        }
        res.update(_task_hierarchy_fields(data["team_id"], target_task.task_id))
        return Response(res, status=status.HTTP_200_OK)
