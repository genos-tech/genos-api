from django.db import transaction
from django.db.models import Prefetch
from rest_framework import status
from rest_framework.response import Response

from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.milestone_models import (
    MilestoneAssignees,
    MilestoneFolder,
    MilestoneMaster,
)
from origin.models.task.sprint_models import Sprint
from origin.search_engine.quota import TASK_CREATE_KEY, increment_usage
from origin.services import automation_engine, mention_extractor
from origin.services.archive import archived_project_response
from origin.services.custom_fields import sanitize_custom_field_values
from origin.services.draft_pictures import move_to_milestone
from origin.services.member_removal import active_team_member_ids
from origin.services.milestone_manage import (
    FOLDER_NAME_MAX,
    PATCHABLE_FIELDS,
    UNSET,
    clean_folder_name,
    create_folder,
    delete_milestone,
    folder_name_taken,
    lock_live_milestone,
    move_assignee_problem,
    update_milestone,
)
from origin.services.milestone_rollup import milestone_work_counts
from origin.services.milestone_service import (
    assignee_note,
    create_milestone,
    ensure_backing_task,
    offer_assignee_change,
    parse_iso_date,
    sync_backing_task,
    sync_milestone_assignees,
)
from origin.services.project_statuses import (
    StatusError,
    is_same_status_id,
    pick_custom_status,
)
from origin.services.task_assignment_notice import notify_milestone_assigned
from origin.services.task_cache import invalidate_project_tasks_cache
from origin.services.task_card_post import post_milestone_created_card
from origin.services.task_collaborators import (
    collaborators_prefetch,
    may_name_person,
    ordered_collaborators,
    refuse_new_milestone_people,
    sync_task_collaborators,
)
from origin.services.task_create import own_draft, unused_draft
from origin.services.task_progress import progress_at
from origin.services.task_status_values import status_value_error
from origin.services.thread_link import (
    THREAD_NOT_FOUND,
    thread_link_is_unreadable,
)
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.mention_handler import (
    mention_delta_for_viewer,
    mentions_in_tables,
    resolve_mentions,
)
from origin.views.utils.quota_guards import check_monthly_creation_quota
from origin.views.utils.request_validators import (
    refuse_unsafe_link_urls,
    validate_request_data,
)
from origin.views.utils.scope_guards import can_access_task, is_project_member

# Backing-task invariants moved to `origin/services/milestone_service.py`
# so the agent's composite write tool (`create_task_plan`) shares them.
# Aliases keep every call site in this module byte-identical.
_parse_iso_date = parse_iso_date
_ensure_backing_task = ensure_backing_task
_sync_backing_task = sync_backing_task


def _deny_not_found(kind: str):
    """404 rather than 403 — milestone/sprint/project ids are sequential
    integers, so a 403 would turn this endpoint into an existence oracle
    for the whole install. Mirrors the `channel_views` convention."""
    return Response({"error": f"{kind} not found."}, status=status.HTTP_404_NOT_FOUND)


def _assigned_on_team(m: MilestoneMaster, user_id) -> bool:
    """Is `user_id` an assignee of `m` who is on its team (the project's, else its own)?

    Reads the assignee rows `m` was loaded with."""
    if all(str(a.user_id) != str(user_id) for a in m.milestone_assignees.all()):
        return False
    return bool(active_team_member_ids(m.project.team_id or m.team_id, [user_id]))


def _converted_or_not_found(request, milestone_id: int):
    """A milestone that is not there: a 404, unless it was turned into a task.

    A milestone converted back to a task (MIP-1042) is retired, but its id is
    still in links, history and search results. For someone who could see it, and
    can see the task it became, the answer is a 410 that names the task, so the
    client can follow it. Anyone else, and any milestone that was just deleted or
    never existed, gets the plain 404.
    """
    gone = (
        MilestoneMaster.objects.filter(
            milestone_id=milestone_id, is_deleted=True, converted_to_task__isnull=False
        )
        .select_related("converted_to_task__project")
        .first()
    )
    if gone is None or not is_project_member(gone.project_id, request.user.id, live_only=True):
        return Response({"error": "Milestone not found."}, status=status.HTTP_404_NOT_FOUND)
    task = gone.converted_to_task
    if task.is_deleted or not can_access_task(task.task_id, request.user.id):
        return Response({"error": "Milestone not found."}, status=status.HTTP_404_NOT_FOUND)
    return Response(
        {
            "error": "This milestone was converted to a task.",
            "code": "milestone_converted_to_task",
            "convertedToTask": {
                "taskId": task.task_id,
                "displayId": task.display_id,
                "projectId": task.project_id,
                "isMilestone": bool(task.is_milestone),
                # If the task became a milestone again, the id to open it by.
                "milestoneId": task.milestone_id if task.is_milestone else None,
            },
        },
        status=status.HTTP_410_GONE,
    )


def _resolve_folder(data, project_id):
    """The `folder_id` of a milestone write, as `(folder, error_response)`.

    Absent / null / "" means unfiled (`(None, None)`). A folder must belong
    to the milestone's own project: a folder from another project is
    refused with a 400 that does not say whether the id exists elsewhere.
    """
    raw = data.get("folder_id")
    if raw in (None, "", "null"):
        return None, None
    try:
        folder = MilestoneFolder.objects.get(folder_id=raw, project_id=project_id)
    except (MilestoneFolder.DoesNotExist, ValueError, TypeError):
        return None, Response(
            {"error": "Folder not found in this project."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return folder, None


def _format_due_date(value):
    if value in (None, ""):
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _serialize_user(user) -> dict | None:
    if user is None:
        return None
    return {
        "userId": user.id,
        "username": getattr(user, "username", None),
        "firstName": getattr(user, "first_name", None),
        "lastName": getattr(user, "last_name", None),
        "email": getattr(user, "email", None),
        "profileImageUrl": (
            user.profile_image_url.url if getattr(user, "profile_image_url", None) else None
        ),
    }


def _serialize_assignee(a: MilestoneAssignees) -> dict:
    user = a.user
    if user is None:
        return {"userId": None, "username": None}
    return _serialize_user(user) or {"userId": None, "username": None}


def _serialize_milestone(
    m: MilestoneMaster,
    *,
    with_aggregates: bool = True,
    counts: tuple[int, int] | None = None,
    assignees=None,
    with_description: bool = True,
) -> dict:
    """One milestone as the API describes it.

    Alone (the detail / PATCH / assignee endpoints) it asks the database for
    its own assignees and progress. The list passes `assignees` (the milestone's
    `MilestoneAssignees` rows with `user` loaded, from a prefetch) and `counts`
    (`(total, closed)` from `milestone_work_counts`) so that a list of N
    milestones does not cost N times those queries.

    `with_description=False` leaves the `description` key out altogether (never
    null: null means the milestone has none), for a list that asked for that.
    """
    if assignees is None:
        assignees = m.milestone_assignees.select_related("user").order_by("id")
    out = {
        "milestoneId": m.milestone_id,
        "taskId": m.task_id,
        # Human-readable id from the backing task's `display_id`
        # property ("<code>-<n>"). Lets the table / preview surfaces
        # show "TP-3" instead of "#3" for milestone rows without an
        # extra lookup. Falls back to None when the milestone has no
        # backing task yet (legacy rows lazy-backfilled below).
        "displayId": m.task.display_id if m.task_id is not None and m.task else None,
        # Chat-thread origin, carried on the backing TaskMaster row —
        # set when the milestone was created from a DM/GM/MDM thread.
        # Same `-1` legacy-junk normalization as GetTaskView. Drives
        # the milestone preview's "Check thread" affordance.
        "chatType": (
            m.task.chat_type
            if m.task_id is not None and m.task and m.task.chat_type and m.task.chat_type != -1
            else None
        ),
        "chatId": (
            m.task.chat_id
            if m.task_id is not None and m.task and m.task.chat_id and m.task.chat_id != "-1"
            else None
        ),
        "threadId": (
            m.task.thread_id
            if m.task_id is not None and m.task and m.task.thread_id and m.task.thread_id != "-1"
            else None
        ),
        "projectId": m.project_id,
        "teamId": m.team_id,
        "sprintId": m.sprint_id,
        # Grouping folder (MIP-847); null = unfiled. Independent of the sprint.
        "folderId": m.folder_id,
        "reporterId": m.reporter_id,
        # Resolved reporter user object so the milestone preview can
        # render an avatar / name without an extra team-member lookup.
        "reporter": _serialize_user(getattr(m, "reporter", None)),
        "title": m.title,
        **({"description": m.description} if with_description else {}),
        "status": m.status,
        "customStatusId": m.custom_status_id,
        "statusCode": m.status_code,
        "priority": m.priority,
        "priorityCode": m.priority_code,
        "effortLevel": m.effort_level,
        "effortLevelCode": m.effort_level_code,
        "startDate": _format_due_date(m.start_date),
        "dueDate": _format_due_date(m.due_date),
        "tags": m.tags,
        "links": m.links,
        # Custom field values live ONLY on the backing task row (so
        # `sync_backing_task` — which rewrites the backing row from
        # milestone fields — can never clobber them, and the project
        # task table gets them with no extra plumbing). Serialized here
        # so the milestone preview can edit them like a task does.
        "customFieldValues": (
            (m.task.custom_field_values or {}) if m.task_id is not None and m.task else {}
        ),
        # Collaborators also live on the backing task row (M2M), same as
        # custom field values — so the milestone preview edits them like a
        # task does and the notification fan-out (keyed on the backing
        # task) already covers them. `_serialize_user` shape matches the
        # reporter / assignees embeds on this payload.
        "collaborators": (
            [_serialize_user(c) for c in ordered_collaborators(m.task)]
            if m.task_id is not None and m.task
            else []
        ),
        "isDeleted": m.is_deleted,
        "tsCreatedAt": m.ts_created_at,
        "tsUpdatedAt": m.ts_updated_at,
        # When the milestone, or any task under it, last had real progress
        # (MIP-1351). Carried on the backing task row, like the custom fields.
        "lastProgressAt": progress_at(m.task) if m.task_id is not None and m.task else None,
        "assignees": [_serialize_assignee(a) for a in assignees],
    }
    if with_aggregates:
        # Progress is counted over the milestone's live work (MIP-777): not its
        # own backing row, and not "Deleted" tasks (gone, not finished). A task
        # under a Closed ancestor counts as closed, one under a Deleted ancestor
        # is not counted (MIP-1389: the rule the client applies everywhere). The
        # agent/MCP rollups share the rest of the definition (`milestone_work_q`)
        # but not that rule yet: it is model-visible, so it waits for the eval.
        if counts is not None:
            total, closed = counts
        else:
            total, closed = milestone_work_counts([m], ancestor_rule=True)[m.milestone_id]
        out["tasksTotal"] = total
        out["tasksClosed"] = closed
    return out


# What `_serialize_milestone` reads of a person (`_serialize_user`), of the backing task's project
# (`displayId` reads its code) and what it does NOT read of the backing task. The list loads one of
# each per milestone, so a column it never sends is read, decoded (the task body is a JSON document
# as long as the description) and, for a person's encrypted fields, decrypted for nothing (MIP-3071).
#
# ADDING A FIELD TO `_serialize_milestone`? Take it off these lists too. Reading a deferred field is
# not a wrong response, it is one query per milestone; the budget in `test_milestone_list_queries`
# fails when that happens.
_SENT_USER_FIELDS = ("id", "username", "email", "profile_image_url")
_SENT_PROJECT_FIELDS = ("project_id", "code")
_UNSENT_TASK_FIELDS = ("content", "links", "tags", "title", "mentioned_user_ids")


def _all_but(model, keep, prefix=""):
    """The columns of `model` to `defer`, as lookups from the queryset that joins it."""
    return [prefix + f.name for f in model._meta.concrete_fields if f.name not in keep]


def _milestone_list_rows(queryset, *, with_description=True):
    """`queryset` with the relations the list serializes, and only the columns it reads."""
    if not with_description:
        queryset = queryset.defer("description")
    assignees = (
        MilestoneAssignees.objects.select_related("user")
        .defer(*_all_but(CustomUser, _SENT_USER_FIELDS, "user__"))
        .order_by("id")
    )
    return (
        queryset.select_related("task__project", "reporter")
        .defer(
            *(f"task__{name}" for name in _UNSENT_TASK_FIELDS),
            *_all_but(ProjectMaster, _SENT_PROJECT_FIELDS, "task__project__"),
            *_all_but(CustomUser, _SENT_USER_FIELDS, "reporter__"),
        )
        .prefetch_related(
            Prefetch("milestone_assignees", queryset=assignees),
            collaborators_prefetch(
                "task__collaborators", CustomUser.objects.only(*_SENT_USER_FIELDS)
            ),
        )
    )


class ProjectMilestonesView(AuthenticatedAPIView):
    """List milestones for a project with optional status / sprint filters.

    `without=description` leaves each milestone's description out; read it from
    `GET /milestone/<id>/`. Without the parameter the answer is unchanged.
    """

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

        statuses_param = request.GET.get("statuses")
        sprint_id_param = request.GET.get("sprint_id")
        with_description = "description" not in request.GET.get("without", "").split(",")

        # The query count of this list does not depend on how many milestones
        # there are (MIP-966): everything a milestone needs is joined, prefetched
        # or counted for all of them at once. `task__project` is there because
        # `displayId` reads the project's code; the assignees are ordered by their
        # row id so the order is the order they were added in.
        qs = _milestone_list_rows(
            MilestoneMaster.objects.filter(project=project, is_deleted=False),
            with_description=with_description,
        ).order_by("-ts_updated_at")

        if statuses_param:
            wanted = [s.strip() for s in statuses_param.split(",") if s.strip()]
            qs = qs.filter(status__in=wanted)

        if sprint_id_param is not None and sprint_id_param != "":
            if sprint_id_param == "null":
                qs = qs.filter(sprint__isnull=True)
            else:
                qs = qs.filter(sprint_id=sprint_id_param)

        # Lazy backfill for legacy milestones that predate the backing
        # task FK. Walking the queryset is cheap because `.select_related`
        # already pulled the task row; only milestones with `task_id is
        # None` actually trigger a write.
        milestones_list = list(qs)
        for m in milestones_list:
            if m.task_id is None:
                _ensure_backing_task(m)

        # After the backfill, so every milestone has its backing row to count by.
        counts = milestone_work_counts(milestones_list, ancestor_rule=True)
        milestones = [
            _serialize_milestone(
                m,
                counts=counts[m.milestone_id],
                assignees=m.milestone_assignees.all(),
                with_description=with_description,
            )
            for m in milestones_list
        ]
        return Response({"milestones": milestones}, status=status.HTTP_200_OK)


class MilestoneView(AuthenticatedAPIView):
    """CRUD for a single milestone.

    PATCH explicitly supports moving a milestone between sprints by
    sending `{ sprint_id: <int|null> }`. Tasks ride along automatically
    because they only FK the milestone, not the sprint.
    """

    def get(self, request, milestone_id: int):
        try:
            m = (
                MilestoneMaster.objects.select_related(
                    "project", "team", "sprint", "task", "reporter"
                )
                .prefetch_related(
                    "milestone_assignees__user", collaborators_prefetch("task__collaborators")
                )
                .get(milestone_id=milestone_id, is_deleted=False, project__is_deleted=False)
            )
        except MilestoneMaster.DoesNotExist:
            return _converted_or_not_found(request, milestone_id)
        # The project's members, whoever may open the milestone's own task (its assignee and
        # reporter while on the team, MIP-3621), and any other assignee of the milestone while
        # on the team (MIP-3725). This read only: the writes, the list and the folders are for
        # the project's members.
        if not (
            is_project_member(m.project_id, request.user.id)
            or can_access_task(m.task_id, request.user.id)
            or _assigned_on_team(m, request.user.id)
        ):
            return _deny_not_found("Milestone")
        # Lazy-create the backing task for legacy milestones so the
        # client always gets a non-null `taskId` to drive comments /
        # notes / attachments tabs against.
        _ensure_backing_task(m)
        return Response(
            {"milestone": _serialize_milestone(m)},
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        data = {
            "project_id": request.data.get("project_id"),
            "title": request.data.get("title"),
        }
        if res := validate_request_data(data):
            return res

        try:
            project = ProjectMaster.objects.get(project_id=data["project_id"], is_deleted=False)
        except ProjectMaster.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        if not is_project_member(project.project_id, request.user.id):
            return _deny_not_found("Project")
        # An archived project is read-only (MIP-1887); after the membership gate.
        if res := archived_project_response(project.project_id):
            return res
        # A milestone is one of the person's monthly tasks (MIP-4131), as one an AI app makes is:
        # the same check as a task's POST, at the same point, and the same 429. The create form's
        # draft has counted already, so a milestone made from it takes that count over.
        draft = unused_draft(request.data.get("draft_task_id"), request.user.id)
        if not draft.exists():
            if res := check_monthly_creation_quota(request.user.id, TASK_CREATE_KEY, "task_create"):
                return res

        # MIP-2391: the status has to be one of the six (the default is Open).
        if message := status_value_error(request.data.get("status") or "Open"):
            return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)

        # MIP-2492: the project's own status, as a task's POST takes it.
        initial_status = request.data.get("status") or "Open"
        custom_status = None
        if request.data.get("custom_status") not in (None, ""):
            try:
                custom_status, implied = pick_custom_status(
                    project.project_id,
                    request.data.get("custom_status"),
                    current_id=None,
                    current_status="Open",
                    requested_status=request.data.get("status"),
                )
            except StatusError as exc:
                return Response({"error": exc.message, "code": exc.code}, status=exc.status)
            initial_status = implied or initial_status

        # After the membership gate (a stranger learns nothing), before anything
        # is written. Same rule as a task's links: a milestone's links are
        # rendered as `<a href>` too (MIP-821).
        if res := refuse_unsafe_link_urls(request.data.get("links")):
            return res

        # The reporter, the assignees and the collaborators are grants
        # (assignees read the milestone), so they have to be people who could
        # be put on it: a member of the project or of its team (MIP-915).
        # The reporter defaults to the caller, who is a member by the gate above.
        if message := refuse_new_milestone_people(None, project, request.data):
            return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)

        sprint_id = request.data.get("sprint_id")
        sprint = None
        if sprint_id is not None:
            try:
                sprint = Sprint.objects.get(sprint_id=sprint_id, project=project, is_deleted=False)
            except Sprint.DoesNotExist:
                return Response(
                    {"error": "Sprint not found in this project."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        folder, res = _resolve_folder(request.data, project.project_id)
        if res:
            return res

        # Chat-thread origin (milestone created from a DM/GM/MDM thread).
        # Stored on the backing TaskMaster row, the same columns as a
        # regular task: the backing row IS a task row. A thread can have
        # any number of either (MIP-653).
        chat_type = request.data.get("chat_type")
        chat_id = request.data.get("chat_id")
        thread_id = request.data.get("thread_id")
        if chat_id and thread_id:
            # It has to be a chat the writer can read (MIP-1314).
            if thread_link_is_unreadable(request.user.id, project.team_id, chat_id, thread_id):
                return Response({"error": THREAD_NOT_FOUND}, status=status.HTTP_404_NOT_FOUND)

        # What became of several people sent as assignees, for the reply.
        report: dict = {}
        with transaction.atomic():
            # One statement, so two requests can't both take the same draft's count.
            paid_by_draft = draft.update(is_milestone=True) == 1
            milestone = create_milestone(
                project,
                reporter_id=request.data.get("reporter_id") or request.user.id,
                title=data["title"],
                description_blocks=request.data.get("description"),
                status=initial_status,
                custom_status=custom_status,
                status_code=request.data.get("status_code"),
                priority=request.data.get("priority"),
                priority_code=request.data.get("priority_code"),
                effort_level=request.data.get("effort_level"),
                effort_level_code=request.data.get("effort_level_code"),
                start_date=request.data.get("start_date"),
                due_date=request.data.get("due_date"),
                sprint=sprint,
                folder=folder,
                tags=request.data.get("tags"),
                links=request.data.get("links"),
                assignee_ids=request.data.get("assignee_ids") or [],
                # The create form's list (absent key => none), on the backing task M2M,
                # the same backing-task-only storage as custom fields below.
                collaborators=request.data.get("collaborators")
                if "collaborators" in request.data
                else None,
                report=report,
            )
            # Pictures typed into the description are stored under the draft (MIP-4161).
            if own := own_draft(request.data.get("draft_task_id"), request.user.id).first():
                move_to_milestone(own.task_id, milestone)
            if chat_id and thread_id:
                backing = _ensure_backing_task(milestone)
                backing.chat_type = chat_type
                backing.chat_id = str(chat_id)
                backing.thread_id = str(thread_id)
                backing.save(update_fields=["chat_type", "chat_id", "thread_id", "ts_updated_at"])

            # Seed custom field values from the create form. Stored on
            # the backing task only — see _serialize_milestone.
            raw_custom_values = request.data.get("custom_field_values")
            if raw_custom_values is not None:
                cleaned_values = sanitize_custom_field_values(raw_custom_values)
                if cleaned_values:
                    backing = _ensure_backing_task(milestone)
                    backing.custom_field_values = cleaned_values
                    backing.save(update_fields=["custom_field_values", "ts_updated_at"])

        # Charged after the write: a refused or failed create costs nothing.
        if not paid_by_draft:
            increment_usage(str(request.user.id), TASK_CREATE_KEY)
        # Creating a milestone always writes a backing TaskMaster row,
        # which the project task table renders alongside regular tasks.
        invalidate_project_tasks_cache(milestone.team_id, milestone.project_id)
        # The project-chat card, posted here so it does not depend on the browser (MIP-2483).
        post_milestone_created_card(milestone, actor_id=request.user.id, self_assign=True)
        response_data = {"milestone": _serialize_milestone(milestone)}
        if note := assignee_note(
            milestone.project, report.get("assignees"), viewer_id=request.user.id
        ):
            response_data["assigneeNote"] = note
        return Response(response_data, status=status.HTTP_201_CREATED)

    def patch(self, request, milestone_id: int):
        try:
            milestone = MilestoneMaster.objects.get(
                milestone_id=milestone_id, is_deleted=False, project__is_deleted=False
            )
        except MilestoneMaster.DoesNotExist:
            return Response({"error": "Milestone not found."}, status=status.HTTP_404_NOT_FOUND)
        if not is_project_member(milestone.project_id, request.user.id):
            return _deny_not_found("Milestone")
        if res := archived_project_response(milestone.project_id):
            return res

        # MIP-2391: a status this patch sets must be one of the six; restating the stored one passes.
        if request.data.get("status") is not None and (
            message := status_value_error(request.data.get("status"), milestone.status)
        ):
            return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)

        if res := refuse_unsafe_link_urls(request.data.get("links")):
            return res

        # Project move. A milestone is the top of its own hierarchy, so
        # unlike a sub-task it may change project — and everything filed
        # under it moves with it (see `milestone_subtree_task_ids`).
        # Resolved before the transaction so a bad destination 404s without
        # half-applying the rest of the patch.
        source_project_id = milestone.project_id
        source_team_id = milestone.team_id
        project_move = None
        if request.data.get("project_id") not in (None, "", "null"):
            try:
                dest_project = ProjectMaster.objects.get(
                    project_id=request.data.get("project_id"), is_deleted=False
                )
            except (ProjectMaster.DoesNotExist, ValueError, TypeError):
                return _deny_not_found("Project")
            # Membership is checked against the DESTINATION as well as the
            # source above — otherwise naming a project id would file a
            # milestone into a project (in any team) the caller can't reach.
            if not is_project_member(dest_project.project_id, request.user.id):
                return _deny_not_found("Project")
            if res := archived_project_response(dest_project.project_id):
                return res
            if str(dest_project.project_id) != str(source_project_id):
                project_move = dest_project

        # Only people being ADDED are checked (the app re-sends the whole lists
        # on a save, and someone who has since left must not block it), judged
        # against the project the milestone ends up in (MIP-915). Before the
        # transaction, so a refused person changes nothing.
        if message := refuse_new_milestone_people(
            milestone, project_move or milestone.project, request.data
        ):
            return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)

        # The people already on the milestone and its tasks are judged against the destination
        # too (MIP-1583), by the save's own assignee list when it sends one.
        if project_move is not None and (
            message := move_assignee_problem(
                milestone,
                project_move,
                assignee_ids=(request.data.get("assignee_ids") or [])
                if "assignee_ids" in request.data
                else UNSET,
            )
        ):
            return Response(
                {"error": message, "code": "assignee_not_on_destination"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # MIP-2492: `custom_status`, with the task PUT's rules. A project move leaves it
        # behind (statuses belong to one project), as it does the folder.
        status_pick: dict = {}
        if (
            project_move is None
            and "custom_status" in request.data
            and not is_same_status_id(request.data.get("custom_status"), milestone.custom_status_id)
        ):
            try:
                row, implied = pick_custom_status(
                    milestone.project_id,
                    request.data.get("custom_status"),
                    current_id=milestone.custom_status_id,
                    current_status=milestone.status,
                    requested_status=request.data.get("status"),
                )
            except StatusError as exc:
                return Response({"error": exc.message, "code": exc.code}, status=exc.status)
            status_pick["custom_status"] = row
            if implied:
                status_pick["status"] = implied

        # Validate custom field values BEFORE the transaction below —
        # rejecting them mid-transaction (after milestone.save()) would
        # return a 400 for a patch that had already half-applied.
        custom_values_in_request = "custom_field_values" in request.data
        cleaned_custom_values = None
        if custom_values_in_request:
            cleaned_custom_values = sanitize_custom_field_values(
                request.data.get("custom_field_values")
            )
            if cleaned_custom_values is None:
                return Response(
                    {"error": "custom_field_values must be an object."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Folder move (MIP-847): resolved before the transaction like the other
        # lookups. A project move leaves the folder behind (folders belong to
        # one project), so a `folder_id` riding along with it is ignored.
        new_folder = UNSET
        if project_move is None and "folder_id" in request.data:
            new_folder, res = _resolve_folder(request.data, milestone.project_id)
            if res:
                return res

        # Sprint move support: explicit `sprint_id` key (including
        # `None`) is honored; absent key leaves the sprint as-is. Resolved
        # before the transaction, like the folder.
        new_sprint = UNSET
        if project_move is None and "sprint_id" in request.data:
            new_sprint_id = request.data.get("sprint_id")
            if new_sprint_id in (None, "null", ""):
                new_sprint = None
            else:
                try:
                    new_sprint = Sprint.objects.get(
                        sprint_id=new_sprint_id,
                        project_id=milestone.project_id,
                        is_deleted=False,
                    )
                except Sprint.DoesNotExist:
                    return Response(
                        {"error": "Target sprint not found in this project."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        # Read before the save mirrors the new description onto it (MIP-2798).
        previous_body = milestone.task.content if milestone.task_id else None

        added_assignee_ids: list[str] = []
        move_report: dict = {}
        with transaction.atomic():
            # The copy above is a moment old: lock the row and write from what is stored, so a
            # milestone converted, deleted or moved by another tab in that moment is not written
            # back over (MIP-1583). Answered as a missing one is.
            if lock_live_milestone(milestone, project_id=source_project_id) is None:
                return Response({"error": "Milestone not found."}, status=status.HTTP_404_NOT_FOUND)
            # A project move clears the milestone's sprint, folder and tags and carries its tasks
            # into the destination; `update_milestone` does all of it, LAST (`project_move`).
            fields = {f: request.data.get(f) for f in PATCHABLE_FIELDS if f in request.data}
            fields.update(status_pick)

            def _backing_only_writes():
                # Custom field values are stored on the backing task only —
                # written AFTER _sync_backing_task so this save is never
                # overwritten by the mirror pass (which doesn't touch the
                # column). Replace-whole-map semantics, same as the task PUT.
                # (Validated before the transaction opened.)
                if custom_values_in_request:
                    backing = _ensure_backing_task(milestone)
                    backing.custom_field_values = cleaned_custom_values
                    backing.save(update_fields=["custom_field_values", "ts_updated_at"])

                # Collaborators live on the backing task M2M (see
                # _serialize_milestone). Absent key => leave untouched, a list
                # (incl. []) => wholesale replace — same contract as the task
                # PUT. Independent of _sync_backing_task, which only mirrors
                # scalar milestone columns and never touches the M2M.
                if "collaborators" in request.data:
                    backing = _ensure_backing_task(milestone)
                    sync_task_collaborators(backing, request.data.get("collaborators"))

            added_assignee_ids = update_milestone(
                milestone,
                fields=fields,
                start_date=request.data.get("start_date")
                if "start_date" in request.data
                else UNSET,
                due_date=request.data.get("due_date") if "due_date" in request.data else UNSET,
                sprint=new_sprint,
                folder=new_folder,
                assignee_ids=(
                    (request.data.get("assignee_ids") or [])
                    if "assignee_ids" in request.data
                    else UNSET
                ),
                after_sync=_backing_only_writes,
                project_move=project_move,
                report=move_report,
            )

        # Whoever was just added to an existing milestone is told (MIP-1464). After the commit.
        notify_milestone_assigned(
            milestone, actor_id=request.user.id, added_user_ids=added_assignee_ids
        )

        # Re-read with prefetch to render the latest assignee list.
        milestone = (
            MilestoneMaster.objects.prefetch_related(
                "milestone_assignees__user", collaborators_prefetch("task__collaborators")
            )
            .select_related("task", "reporter")
            .get(milestone_id=milestone.milestone_id)
        )
        # `_sync_backing_task` mirrors most milestone fields onto the
        # backing TaskMaster row, and the sprint-changed branch updates
        # every milestone-linked task. Drop the project-tasks cache so
        # the table reflects the changes on next read. A project move also
        # emptied the SOURCE project's table, keyed by the team that owned
        # it before the move (which differs from the destination's team when
        # either project is externally shared).
        invalidate_project_tasks_cache(milestone.team_id, milestone.project_id)
        if project_move is not None:
            invalidate_project_tasks_cache(source_team_id, source_project_id)

        # Compute @mention delta for the description so the FE can emit
        # `task_body_mention` and Flask can broadcast live activity rows.
        # Milestones share the task-body (surface_type=5) mention path: the
        # backing TaskMaster is the authoritative task row, so we use its
        # `task_id` and `display_id`. We compute the delta from the backing
        # task's previously stored `mentioned_user_ids` vs the new body —
        # avoiding a separate `mentioned_user_ids` column on MilestoneMaster.
        newly_mentioned: list[str] = []
        all_mentioned: list[str] = []
        removed_mentioned: list[str] = []
        if "description" in request.data and milestone.task_id is not None:
            new_body = request.data.get("description") or []
            new_set: set[str] = resolve_mentions(
                mention_extractor.extract_mentioned_user_ids(new_body),
                mention_extractor.extract_mention_group_ids(new_body),
                team_id=milestone.team_id,
            )
            backing = milestone.task
            prev_set: set[str] = set(backing.mentioned_user_ids or []) if backing else set()
            # Only for what is new: a retraction goes by the stored set alone.
            in_tables = mentions_in_tables(previous_body, team_id=milestone.team_id)
            newly_mentioned = list(new_set - prev_set - in_tables)
            removed_mentioned = list(prev_set - new_set)
            all_mentioned = list(new_set)
            # Mirror the new mention set onto the backing task so future edits
            # compute the correct delta (matching the task PUT path).
            if backing is not None and new_set != prev_set:
                backing.mentioned_user_ids = list(new_set)
                backing.save(update_fields=["mentioned_user_ids", "ts_updated_at"])

        response_data = {"milestone": _serialize_milestone(milestone)}
        if note := assignee_note(
            milestone.project, move_report.get("assignees"), viewer_id=request.user.id
        ):
            response_data["assigneeNote"] = note
        # Automation rules run now, after every write of this save, so the answer shows the
        # milestone as it is (MIP-2521); as the task PUT does.
        before_rules = milestone.project_id
        ruled = automation_engine.flush().get(milestone.task_id)
        if ruled is not None:
            response_data["automation"] = {"ruleId": ruled.rule_id, "outcome": ruled.state}
            if ruled.destination_project_id:
                response_data["movedFromProjectId"] = (
                    source_project_id if project_move is not None else before_rules
                )
            after = (
                MilestoneMaster.objects.prefetch_related(
                    "milestone_assignees__user", collaborators_prefetch("task__collaborators")
                )
                .select_related("task", "reporter")
                .filter(milestone_id=milestone.milestone_id, is_deleted=False)
                .first()
            )
            # A rule may move it somewhere the person saving cannot read: they keep what they
            # saw, and `movedFromProjectId` says to re-pull.
            if after is not None and is_project_member(after.project_id, request.user.id):
                response_data["milestone"] = _serialize_milestone(after)
        if project_move is not None:
            # How many task notes lost their author's Owner role because the author is not on the
            # destination (MIP-1583). It is not silent, and a move back writes the roles again.
            response_data["notesNarrowed"] = move_report.get("notes_narrowed", 0)
            # How many people who filed a task that moved are not on the destination or its team
            # (MIP-1597). Not refused (a reporter is who filed it, not who works it): they keep
            # reading what they filed, and the person who moved it can tell them.
            response_data["reportersOutsideDestination"] = move_report.get(
                "reporters_outside_destination", 0
            )
        if newly_mentioned or removed_mentioned:
            # A guest is told only of the people mentioned directly (MIP-2798).
            newly_mentioned, all_mentioned, removed_mentioned = mention_delta_for_viewer(
                team_id=milestone.team_id,
                viewer_id=request.user.id,
                previous_body=previous_body,
                body=new_body,
                newly=newly_mentioned,
                current=all_mentioned,
                removed=removed_mentioned,
            )
            response_data["newly_mentioned_user_ids"] = newly_mentioned
            response_data["all_mentioned_user_ids"] = all_mentioned
            response_data["removed_user_ids"] = removed_mentioned
        return Response(response_data, status=status.HTTP_200_OK)

    def delete(self, request, milestone_id: int):
        try:
            milestone = MilestoneMaster.objects.get(
                milestone_id=milestone_id, project__is_deleted=False
            )
        except MilestoneMaster.DoesNotExist:
            return Response({"error": "Milestone not found."}, status=status.HTTP_404_NOT_FOUND)
        if not is_project_member(milestone.project_id, request.user.id):
            return _deny_not_found("Milestone")
        if res := archived_project_response(milestone.project_id):
            return res
        delete_milestone(milestone)
        return Response(
            {"message": "Milestone soft-deleted."},
            status=status.HTTP_200_OK,
        )


class MilestoneAssigneesView(AuthenticatedAPIView):
    """Set or remove a milestone's assignee. POST replaces whoever is assigned: a milestone
    has one assignee (MIP-4385)."""

    def post(self, request, milestone_id: int):
        user_id = request.data.get("user_id")
        if res := validate_request_data({"user_id": user_id}):
            return res

        try:
            milestone = MilestoneMaster.objects.get(
                milestone_id=milestone_id, is_deleted=False, project__is_deleted=False
            )
        except MilestoneMaster.DoesNotExist:
            return Response({"error": "Milestone not found."}, status=status.HTTP_404_NOT_FOUND)
        if not is_project_member(milestone.project_id, request.user.id):
            return _deny_not_found("Milestone")
        if res := archived_project_response(milestone.project_id, request.user.id):
            return res

        try:
            user = CustomUser.objects.get(id=user_id)
        except CustomUser.DoesNotExist:
            return Response({"error": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        # An assignee reads the milestone, so a new one has to be a member of
        # the project or of its team. Someone already assigned is left as is.
        if not MilestoneAssignees.objects.filter(
            milestone=milestone, user=user
        ).exists() and not may_name_person(milestone.project, user.id):
            return Response(
                {"error": "User is not a member of this project or its team."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            # Locked and re-read: a milestone converted a moment ago must not be mirrored back
            # onto the task it became (MIP-1583).
            if lock_live_milestone(milestone, project_id=milestone.project_id) is None:
                return Response({"error": "Milestone not found."}, status=status.HTTP_404_NOT_FOUND)
            added = sync_milestone_assignees(milestone, [str(user.id)])
            # Mirror the picked assignee onto the backing task so the
            # project task table reflects the change without a reload.
            _sync_backing_task(milestone)
        invalidate_project_tasks_cache(milestone.team_id, milestone.project_id)
        # Someone just assigned to an existing milestone is told (MIP-1464).
        notify_milestone_assigned(milestone, actor_id=request.user.id, added_user_ids=added)
        milestone = (
            MilestoneMaster.objects.prefetch_related(
                "milestone_assignees__user", collaborators_prefetch("task__collaborators")
            )
            .select_related("task", "reporter")
            .get(milestone_id=milestone_id)
        )
        return Response(
            {"milestone": _serialize_milestone(milestone)},
            status=status.HTTP_200_OK,
        )

    def delete(self, request, milestone_id: int, user_id):
        try:
            milestone = MilestoneMaster.objects.get(
                milestone_id=milestone_id, is_deleted=False, project__is_deleted=False
            )
        except MilestoneMaster.DoesNotExist:
            return Response({"error": "Milestone not found."}, status=status.HTTP_404_NOT_FOUND)
        if not is_project_member(milestone.project_id, request.user.id):
            return _deny_not_found("Milestone")
        if res := archived_project_response(milestone.project_id, request.user.id):
            return res
        with transaction.atomic():
            if lock_live_milestone(milestone, project_id=milestone.project_id) is None:
                return Response({"error": "Milestone not found."}, status=status.HTTP_404_NOT_FOUND)
            removed, _ = MilestoneAssignees.objects.filter(
                milestone=milestone, user_id=user_id
            ).delete()
            # Backing task assignee may need to fall back to the reporter
            # when the removed user was the previously synced assignee.
            _sync_backing_task(milestone)
            if removed:
                offer_assignee_change(milestone, [])
        invalidate_project_tasks_cache(milestone.team_id, milestone.project_id)
        milestone = (
            MilestoneMaster.objects.prefetch_related(
                "milestone_assignees__user", collaborators_prefetch("task__collaborators")
            )
            .select_related("task", "reporter")
            .get(milestone_id=milestone_id)
        )
        return Response(
            {"milestone": _serialize_milestone(milestone)},
            status=status.HTTP_200_OK,
        )


_FOLDER_NAME_MAX = FOLDER_NAME_MAX


def _serialize_folder(f: MilestoneFolder) -> dict:
    return {
        "folderId": f.folder_id,
        "projectId": f.project_id,
        "name": f.name,
        "sortOrder": f.sort_order,
        "tsCreatedAt": f.ts_created_at,
        "tsUpdatedAt": f.ts_updated_at,
    }


def _clean_folder_name(raw):
    """`(name, error_response)`: trimmed, non-empty, within the column."""
    name = clean_folder_name(raw)
    if name is None:
        return None, Response(
            {"error": f"name is required, at most {_FOLDER_NAME_MAX} characters."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return name, None


class MilestoneFolderListView(AuthenticatedAPIView):
    """GET (list) / POST (create) milestone folders of a project (MIP-847).

    Any project member may read and manage folders, like milestones.
    """

    def get(self, request):
        project_id = request.GET.get("project_id")
        if res := validate_request_data({"project_id": project_id}):
            return res
        try:
            project = ProjectMaster.objects.get(project_id=project_id, is_deleted=False)
        except (ProjectMaster.DoesNotExist, ValueError):
            return _deny_not_found("Project")
        if not is_project_member(project.project_id, request.user.id):
            return _deny_not_found("Project")
        folders = MilestoneFolder.objects.filter(project=project).order_by(
            "sort_order", "folder_id"
        )
        return Response({"folders": [_serialize_folder(f) for f in folders]})

    def post(self, request):
        project_id = request.data.get("project_id")
        if res := validate_request_data({"project_id": project_id}):
            return res
        try:
            project = ProjectMaster.objects.get(project_id=project_id, is_deleted=False)
        except (ProjectMaster.DoesNotExist, ValueError, TypeError):
            return _deny_not_found("Project")
        if not is_project_member(project.project_id, request.user.id):
            return _deny_not_found("Project")
        if res := archived_project_response(project.project_id):
            return res
        name, res = _clean_folder_name(request.data.get("name"))
        if res:
            return res
        if folder_name_taken(project.project_id, name):
            return Response(
                {"error": "This project already has a folder with that name."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        folder = create_folder(project, name)
        return Response({"folder": _serialize_folder(folder)}, status=status.HTTP_201_CREATED)


class MilestoneFolderView(AuthenticatedAPIView):
    """PATCH (rename / reorder) / DELETE one milestone folder (MIP-847).

    Deleting a folder unfiles its milestones (FK is SET_NULL); no
    milestone or task is deleted.
    """

    def _get_folder(self, request, folder_id):
        try:
            folder = MilestoneFolder.objects.get(folder_id=folder_id)
        except MilestoneFolder.DoesNotExist:
            return None
        if not is_project_member(folder.project_id, request.user.id):
            return None
        return folder

    def patch(self, request, folder_id: int):
        folder = self._get_folder(request, folder_id)
        if folder is None:
            return _deny_not_found("Folder")
        if res := archived_project_response(folder.project_id):
            return res
        if "name" in request.data:
            name, res = _clean_folder_name(request.data.get("name"))
            if res:
                return res
            if folder_name_taken(folder.project_id, name, exclude_folder_id=folder.folder_id):
                return Response(
                    {"error": "This project already has a folder with that name."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            folder.name = name
        if "sort_order" in request.data:
            try:
                folder.sort_order = int(request.data.get("sort_order") or 0)
            except (TypeError, ValueError):
                return Response(
                    {"error": "sort_order must be an integer."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        folder.save()
        return Response({"folder": _serialize_folder(folder)})

    def delete(self, request, folder_id: int):
        folder = self._get_folder(request, folder_id)
        if folder is None:
            return _deny_not_found("Folder")
        if res := archived_project_response(folder.project_id):
            return res
        folder.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
