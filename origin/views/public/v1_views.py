"""Public API v1.

    GET    /api/public/v1/me/                    who this key acts as
    GET    /api/public/v1/projects/              projects the key can see
    GET    /api/public/v1/tasks/                 tasks, optionally by project
    POST   /api/public/v1/tasks/                 create a task      (write)
    GET    /api/public/v1/tasks/<id>/            one task
    PATCH  /api/public/v1/tasks/<id>/            update a task      (write)

## Scoping

Every read goes through `scope_guards`, the same helpers the app uses.
That is the point: the public API must not be able to see anything its
principal cannot see through the UI, so it borrows the app's ACL rather
than reimplementing it. A second implementation is how the two drift.

A **team key** is pinned to its own team — the `team_id` parameter is
ignored for it, because letting a key name a different team would make
the binding advisory — and works only while its owner is still in that
team. A **personal token** must name a team it belongs to, since a
person can be in several.

## Authentication

This is the only place a `gnos_` key authenticates. The key class is
named here rather than in `DEFAULT_AUTHENTICATION_CLASSES`, because a
key that also worked on the app's own v2/v3 endpoints was a full
session there: none of them read the key's scope or team, so a leaked
read-only key could export the account, delete it and write anywhere
its owner could (MIP-718).

## Field names

snake_case here, unlike the camelCase the app's own endpoints return.
The app's casing is an artefact of what its client wanted; a public API
is a contract with strangers and should look like the ecosystem it lives
in. Diverging deliberately once is better than exporting an accident
forever.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, Throttled
from rest_framework.response import Response
from rest_framework.views import APIView

from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.services import agent_calls
from origin.services.archive import archived_project_response
from origin.services.custom_fields import parse_stored_date
from origin.services.hidden_scope import project_hidden_from
from origin.services.milestone_service import sync_backing_task
from origin.services.project_statuses import custom_status_ref
from origin.services.session_auth import SessionJWTAuthentication
from origin.services.task_collaborators import may_name_person
from origin.services.task_create import CreateRefused, create_task, permit_create
from origin.services.task_status_reason import (
    locked_status_change,
    post_status_change_comment,
    status_reason_error,
    status_reason_suggestions,
)
from origin.services.task_status_values import status_value_error
from origin.views.common.api_key_auth import ApiKeyAuthentication
from origin.views.common.object_body import ObjectBodyMixin
from origin.views.public.credentials import credential_of, reaches_team, team_for
from origin.views.public.permissions import (
    DAILY_LIMIT_HIT,
    HasApiKey,
    HasRequiredScope,
    PublicApiDailyThrottle,
    PublicApiThrottle,
)
from origin.views.utils.scope_guards import (
    can_access_task,
    member_project_ids,
)

log = logging.getLogger(__name__)

MAX_OFFSET = 1_000_000
MAX_PAGE = 100


class PublicApiDisabled(APIException):
    """Raised by `PublicApiView.initial` when an off switch is on."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE


class PublicApiView(ObjectBodyMixin, APIView):
    """Shared base: API key required, scope enforced, throttled per key.

    A JSON body must be an object, as on the app's own views
    (`object_body`): a list or a number is a 400 before the handler, an
    empty body reads as `{}`, and a malformed one is a 400 of its own.
    """

    # The key authenticator, and the only view family that names it — see
    # "Authentication" above. JWT is kept beside it so a signed-in session
    # still reaches `HasApiKey` and hears "This endpoint requires an API
    # key." (403), rather than a bare 401 that reads like a broken token.
    authentication_classes = [SessionJWTAuthentication, ApiKeyAuthentication]
    permission_classes = [HasApiKey, HasRequiredScope]
    throttle_classes = [PublicApiThrottle, PublicApiDailyThrottle]

    # What a successful GET is called in the agent call log (`agent_calls.REST_TOOLS`, MIP-3102),
    # and what the handler learned for that row: the team it answered for and the objects the
    # CALLER named. MCP has no GET and keeps its own rows.
    rest_read: str | None = None
    read_team_id: str | None = None
    read_targets: tuple[tuple[str, int], ...] = ()

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        self._log_read(request, response)
        return response

    def _log_read(self, request, response) -> None:
        """One row for a successful read. Never raises: the log never fails a request."""
        try:
            if (
                self.rest_read is None
                or request.method not in ("GET", "HEAD")
                or not 200 <= response.status_code < 300
                or not agent_calls.enabled()
            ):
                return
            credential = credential_of(request)
            if credential is None:
                return
            agent_calls.schedule_rest_read(
                response,
                agent_calls.RestRead(
                    tool=self.rest_read,
                    user_id=request.user.id,
                    team_id=self.read_team_id or credential.pinned_team_id,
                    credential=credential,
                    client=agent_calls.identify(request, None).client,
                    targets=self.read_targets,
                    started=self._started,
                ),
            )
        except Exception:  # noqa: BLE001
            log.warning("agent call log: a REST read was not recorded", exc_info=True)

    def throttled(self, request, wait):
        limit = getattr(request, DAILY_LIMIT_HIT, None)
        if limit:
            raise Throttled(
                wait, detail=f"Daily limit of {limit} requests reached. It resets at 00:00 UTC."
            )
        super().throttled(request, wait)

    # Incident off switch (MIP-865). Checked in `initial`, before DRF
    # authenticates, so a refused request does no key lookup and a caller
    # learns nothing about whether their key is valid. Read from `settings`
    # per request, not at import.
    def disabled_message(self) -> str | None:
        if getattr(settings, "PUBLIC_API_DISABLED", False):
            return "The public API is temporarily unavailable."
        return None

    def initial(self, request, *args, **kwargs):
        self._started = time.perf_counter()
        message = self.disabled_message()
        if message is not None:
            raise PublicApiDisabled(message)
        super().initial(request, *args, **kwargs)

    def handle_exception(self, exc):
        if isinstance(exc, PublicApiDisabled):
            return self.disabled_response(str(exc.detail))
        return super().handle_exception(exc)

    def disabled_response(self, message: str) -> Response:
        return Response({"error": message}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    def resolve_team(self, request):
        """The team this request operates in, or `None`.

        The rule is `credentials.team_for`, shared with MCP (MIP-1078): a team key answers
        by itself, any other credential has to name a team it may use, and has to belong.
        """
        credential = credential_of(request)
        if credential is None:
            return None
        named = None
        if not credential.pinned_team_id:
            raw = request.query_params.get("team_id") or (
                request.data.get("team_id") if hasattr(request.data, "get") else None
            )
            if raw:
                # Parsed before it reaches a query. `team_id` is a UUIDField, so
                # a malformed value raises `ValidationError` (not `ValueError`)
                # out of `to_python` deep inside the ORM — a 500 that anyone
                # could trigger with `?team_id=abc`. Treated as "no such team",
                # which is what a caller who sent nonsense should hear, and NOT
                # as "none named": a credential with a default team must not
                # quietly fall back to it on a typo.
                try:
                    named = str(uuid.UUID(str(raw)))
                except (ValueError, AttributeError, TypeError):
                    return None
        team = team_for(credential, request.user.id, named)
        if team is not None:
            self.read_team_id = str(team.team_id)
        return team

    def key_reaches_team(self, request, team_id) -> bool:
        """May this credential touch an object that lives in `team_id`?

        For the routes that name an object rather than a team, so never
        pass through `resolve_team`; see `credentials.reaches_team`.
        """
        credential = credential_of(request)
        return credential is not None and reaches_team(credential, request.user.id, team_id)


def _team_required():
    return Response(
        {
            "error": "team_id is required for a personal access token, "
            "and must name a team you belong to."
        },
        status=status.HTTP_400_BAD_REQUEST,
    )


def _next_month_start() -> str:
    """When a monthly limit starts over: the 1st of next month, 00:00 UTC, as ISO 8601. The month is
    the one `quota.get_used_month` sums."""
    first = timezone.now().astimezone(dt_timezone.utc).date().replace(day=1)
    after = (first + timedelta(days=32)).replace(day=1)
    return datetime(after.year, after.month, after.day, tzinfo=dt_timezone.utc).isoformat()


def _serialize_project(p: ProjectMaster) -> dict:
    return {
        "id": p.project_id,
        "name": p.project_name,
        "code": p.code,
        "team_id": str(p.team_id) if p.team_id else None,
        "is_private": p.is_private,
        "created_at": p.ts_created_at,
    }


def _may_assign(project: ProjectMaster, user_id: str) -> bool:
    """May this person be the assignee of a task in `project`? The app's own bar (its members, or
    its team's: `may_name_person`), for a person who exists and can see the project."""
    return (
        CustomUser.objects.filter(id=user_id, is_deleted=False).exists()
        and may_name_person(project, user_id)
        and not project_hidden_from(project, user_id)
    )


def _serialize_task(t: TaskMaster) -> dict:
    return {
        "id": t.task_id,
        "display_id": t.display_id,
        "title": t.title,
        "status": t.status,
        "custom_status": custom_status_ref(t),
        "priority": t.priority,
        "project_id": t.project_id,
        "team_id": str(t.team_id) if t.team_id else None,
        "assignee_id": str(t.assignee_id) if t.assignee_id else None,
        "reporter_id": str(t.reporter_id) if t.reporter_id else None,
        "due_date": t.due_date,
        "start_date": t.start_date,
        "created_at": t.ts_created_at,
        "updated_at": t.ts_updated_at,
    }


class MeView(PublicApiView):
    """Key introspection. The first call an integrator makes, and the one
    that tells them whether their key works before anything else fails
    for a subtler reason."""

    rest_read = "rest_me"

    def get(self, request):
        key = request.auth
        return Response(
            {
                "user_id": str(request.user.id),
                "username": request.user.username,
                "email": request.user.email,
                "key": {
                    "id": str(key.id),
                    "name": key.name,
                    "scope": key.scope,
                    "team_id": str(key.team_id) if key.team_id else None,
                },
            },
            status=status.HTTP_200_OK,
        )


class ProjectListView(PublicApiView):
    rest_read = "rest_list_projects"

    def get(self, request):
        team = self.resolve_team(request)
        if team is None:
            return _team_required()
        project_ids = member_project_ids(request.user.id, team_id=team.team_id)
        projects = ProjectMaster.objects.filter(
            project_id__in=project_ids, is_deleted=False
        ).order_by("project_id")
        return Response(
            {"projects": [_serialize_project(p) for p in projects]},
            status=status.HTTP_200_OK,
        )


class TaskListCreateView(PublicApiView):
    rest_read = "rest_list_tasks"

    def get(self, request):
        team = self.resolve_team(request)
        if team is None:
            return _team_required()

        # Default scope is every project the principal belongs to —
        # never the whole team, which is the shape that made
        # GetTeamTasksView a finding in ACL_AUDIT.md.
        allowed = member_project_ids(request.user.id, team_id=team.team_id, live_only=True)
        raw_project = request.query_params.get("project_id")
        if raw_project:
            try:
                project_id = int(raw_project)
            except (TypeError, ValueError):
                return Response(
                    {"error": "project_id must be an integer."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if project_id not in allowed:
                return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
            allowed = [project_id]
            self.read_targets = (("project", project_id),)

        try:
            # CLAMPED AT BOTH ENDS. `offset` was already floored at 0;
            # `limit` was only ceilinged, so `?limit=-1` produced a
            # negative queryset slice and `ValueError: Negative indexing
            # is not supported` — a 500 on a public endpoint from one
            # query parameter.
            limit = max(1, min(int(request.query_params.get("limit", 50)), MAX_PAGE))
            offset = max(0, int(request.query_params.get("offset", 0)))
        except (TypeError, ValueError):
            return Response(
                {"error": "limit and offset must be integers."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # An offset larger than Postgres' bigint is a `DataError` from
        # the driver — another 500 from one query parameter. Bounded
        # rather than clamped: a 40-digit offset is a bug in the caller's
        # paging loop, and silently answering "no results" would hide it
        # from them for as long as it takes to notice the empty page.
        if offset > MAX_OFFSET:
            return Response(
                {"error": f"offset must not exceed {MAX_OFFSET}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        qs = (
            TaskMaster.objects.select_related("custom_status")
            .filter(project_id__in=allowed, is_deleted=False, is_init_task=False)
            .order_by("-ts_updated_at")
        )
        total = qs.count()
        tasks = qs[offset : offset + limit]
        return Response(
            {
                "tasks": [_serialize_task(t) for t in tasks],
                "total": total,
                "limit": limit,
                "offset": offset,
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        team = self.resolve_team(request)
        if team is None:
            return _team_required()

        # Types come from JSON, so they are the caller's choice.
        # `(x or "").strip()` assumed a string and raised `AttributeError:
        # 'int' object has no attribute 'strip'` on `{"title": 123}`;
        # `project_id` went to a query unparsed, which is the same shape
        # that made a malformed UUID a 500 elsewhere in this session.
        raw_title = request.data.get("title")
        if raw_title is not None and not isinstance(raw_title, str):
            return Response(
                {"error": "title must be a string."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        title = (raw_title or "").strip()
        raw_project = request.data.get("project_id")
        if not title or raw_project is None:
            return Response(
                {"error": "title and project_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            raw_project = int(raw_project)
        except (TypeError, ValueError):
            return Response(
                {"error": "project_id must be an integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # The project must also live in the team this request resolved
        # to. Membership alone let a key bound to team A file a task into
        # its owner's project in team B — written with `team=A` over a
        # team-B project, a row neither team's views agree on.
        try:
            permit = permit_create(
                ProjectMaster.objects.filter(
                    project_id=raw_project, team_id=team.team_id, is_deleted=False
                ).first(),
                request.user.id,
            )
        except CreateRefused as refused:
            return refused.response

        # MIP-2391: the same six values on create as on PATCH.
        if message := status_value_error(request.data.get("status") or "Open"):
            return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)

        # MIP-4130: optional; absent, null and "" all mean none.
        due_date = None
        if request.data.get("due_date") not in (None, ""):
            due_date = parse_stored_date(request.data.get("due_date"))
            if due_date is None:
                return Response(
                    {"error": "due_date must be a date as YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        assignee_id = None
        if request.data.get("assignee_id") not in (None, ""):
            try:
                assignee_id = str(uuid.UUID(str(request.data.get("assignee_id"))))
            except ValueError:
                return Response(
                    {"error": "assignee_id must be a user id (a UUID)."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # One answer for every reason, so a guessed id does not say whose account exists.
            if not _may_assign(permit.project, assignee_id):
                return Response(
                    {"error": "assignee_id is not someone who can be assigned in this project."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # MIP-4115: the key's owner's monthly number of tasks, as in the app. After the input checks,
        # so a wrong argument is a 400 also at the limit. No `Retry-After`: the wait can be weeks,
        # and many HTTP clients sleep for that header by themselves. `resets_at` says it instead.
        try:
            permit.check_limit()
        except CreateRefused as refused:
            refused.response.data["resets_at"] = _next_month_start()
            return refused.response

        # A key has no browser to send the "task created" card the app would (MIP-1462): it is
        # posted with the task.
        task = create_task(
            permit,
            {
                "title": title[:255],
                "status": request.data.get("status") or "Open",
                "priority": request.data.get("priority"),
                # The KEY's user is the reporter. Attribution has to name a
                # real person: "created by an integration" is not something
                # the task surfaces can render, and a null reporter would
                # drop the task out of `can_access_task` for its own author.
                "reporter": request.user,
                "assignee_id": assignee_id,
                "due_date": due_date,
            },
        )
        return Response(_serialize_task(task), status=status.HTTP_201_CREATED)


class TaskDetailView(PublicApiView):
    rest_read = "rest_get_task"

    def _task(self, request, task_id: int):
        """The task, or `None` for every reason it can't be had — one 404
        for "no such task", "not yours" and "outside this key's team", so
        the id space doesn't say which."""
        if not can_access_task(task_id, request.user.id):
            return None
        task = TaskMaster.objects.filter(task_id=task_id, is_deleted=False).first()
        if task is None or not self.key_reaches_team(request, task.team_id):
            return None
        return task

    def get(self, request, task_id: int):
        task = self._task(request, task_id)
        if task is None:
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
        self.read_team_id = str(task.team_id) if task.team_id else None
        self.read_targets = (("task", task.task_id),)
        return Response(_serialize_task(task), status=status.HTTP_200_OK)

    def patch(self, request, task_id: int):
        task = self._task(request, task_id)
        if task is None:
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
        if res := archived_project_response(task.project_id, request.user.id):
            return res

        # An allowlist, not `**request.data`. The app's own task PUT
        # accepts a broad payload; a public API that forwarded arbitrary
        # keys would let an integrator write columns nobody meant to
        # expose, and every new model field would silently join the API.
        fields = []
        # MIP-2017: a milestone's backing row is a mirror; its authoritative values (the
        # status the caller is changing included) live on the MilestoneMaster.
        milestone = (
            MilestoneMaster.objects.filter(task_id=task.task_id, is_deleted=False).first()
            if task.is_milestone
            else None
        )
        status_before = milestone.status if milestone is not None else task.status
        for field, cap in (("title", 255), ("status", None), ("priority", None)):
            if field in request.data:
                value = request.data.get(field)
                if field == "status":
                    # MIP-1997: the new status must be a real one (the change is posted as a
                    # comment, "Open → banana" would read as a bug). A change should say why, but
                    # a missing reason is only suggested in the response (never refused).
                    if message := status_value_error(value, status_before):
                        return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)
                    if message := status_reason_error(
                        status_before, value, request.data.get("reason"), team_id=task.team_id
                    ):
                        return Response(
                            {"error": message, "field": "reason"},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                if field == "title":
                    # `(value or "").strip()` assumed a string: `{"title":
                    # 123}` raised `AttributeError: 'int' object has no
                    # attribute 'strip'`. Request bodies are JSON, so the
                    # type is the caller's choice, not ours to assume.
                    if value is not None and not isinstance(value, str):
                        return Response(
                            {"error": "title must be a string."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    value = (value or "").strip()
                    if not value:
                        return Response(
                            {"error": "title cannot be empty."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    value = value[:cap]
                setattr(task, field, value)
                fields.append(field)

        if not fields:
            return Response(
                {"error": "No writable fields supplied."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        task.ts_updated_at = timezone.now()
        with transaction.atomic():
            if milestone is not None:
                # Same path as `update_task` / `manage_milestone`: write the milestone, then let
                # `sync_backing_task` push it down, or the next milestone edit reverts this.
                milestone = MilestoneMaster.objects.select_for_update().get(pk=milestone.pk)
                status_event = None
                if "status" in fields and milestone.status != task.status:
                    status_event = (milestone.status, task.status)
                for field in fields:
                    setattr(milestone, field, getattr(task, field))
                milestone.save()
                sync_backing_task(milestone)
                task.refresh_from_db()
            else:
                # The status this replaces, read under the row's lock (MIP-1997): a concurrent
                # identical change posts once.
                status_event = (
                    locked_status_change(task.task_id, task.status) if "status" in fields else None
                )
                task.save(update_fields=[*fields, "ts_updated_at"])
            if status_event is not None:
                post_status_change_comment(
                    task_id=task.task_id,
                    actor_id=request.user.id,
                    old=status_event[0],
                    new=status_event[1],
                    reason=request.data.get("reason"),
                )
        body = _serialize_task(task)
        if status_event is not None and (
            suggestions := status_reason_suggestions(
                status_event[0], status_event[1], request.data.get("reason")
            )
        ):
            body["suggestions"] = suggestions
        return Response(body, status=status.HTTP_200_OK)
