"""Settings > Schedules: a member's own schedules over REST (MIP-1150).

    GET    /api/v2/schedules/?team_id=            the schedules, the jobs they can run, the limit
    POST   /api/v2/schedules/                     create one (`team_id` in the body)
    PATCH  /api/v2/schedules/<id>/?team_id=       change, pause (`enabled: false`) or resume one
    DELETE /api/v2/schedules/<id>/?team_id=       delete one
    POST   /api/v2/schedules/<id>/run/?team_id=   run one now (once a minute at most)
    GET    /api/v2/schedules/dashboards/?team_id= the dashboards to open: own and shared (MIP-2356)

The same service as the MCP tools (`services/schedules.py`), so a schedule made here and one
made from Claude are the same rows with the same rules, and the words come from the same place
(`services/schedule_text.py`). Only the member's own, in the team they name, and JWT only: an
API key does not manage schedules. A schedule that is someone else's, in another team or not
an id at all is the same 404. Every refusal is one `{"error": "<sentence>"}` the page shows as
written.
"""

from __future__ import annotations

from typing import Any

from rest_framework import status
from rest_framework.response import Response

from origin.models.common.schedule_models import MemberSchedule
from origin.models.common.team_models import TeamMembers
from origin.search_engine.agent.tools.base import ToolContext
from origin.services import (
    ai_consent,
    app_words,
    schedule_audience,
    schedule_dashboards,
    schedule_defaults,
    schedule_error_words,
    schedule_text,
    schedules,
)
from origin.services.schedule_jobs import JOBS
from origin.services.session_auth import SessionJWTAuthentication
from origin.services.throttles import WindowRateThrottle
from origin.services.user_time import user_zone
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import as_uuid


class SchedulesThrottle(WindowRateThrottle):
    scope = "schedules"
    rate = "120/min"
    fail_closed = True


def _error(message: str, code: int = status.HTTP_400_BAD_REQUEST) -> Response:
    return Response({"error": message}, status=code)


# The recurrence and content fields a request may carry, camelCase on the wire.
_FIELDS = {
    "name": "name",
    "job": "job",
    "params": "params",
    "frequency": "frequency",
    "timeOfDay": "time_of_day",
    "weekdays": "weekdays",
    "monthDay": "month_day",
    "runDate": "run_date",
    "deliverPush": "deliver_push",
    "aiEffort": "ai_effort",
    "deliverChannelId": "deliver_channel_id",
    "runNow": "run_now",
}


def _changes(body: dict[str, Any]) -> dict[str, Any]:
    return {service: body[wire] for wire, service in _FIELDS.items() if wire in body}


def _ai_available(user_id: Any) -> bool:
    """True when a report's AI part may run in this process: the operator switch is on, the cost
    meter is on and the model's credentials exist (`report_ai.llm.preflight`, the guard every AI
    call goes through). A bool and nothing more: which guard failed is the operator's business.
    Never raises: a lookup that fails reads as "not available"."""
    try:
        from origin.services.report_ai import effort, llm  # noqa: PLC0415

        run = effort.resolve(None, effort.FALLBACK_EFFORT, user_id)
        return llm.preflight(run) == ""
    except Exception:  # noqa: BLE001 - a form hint never fails the list
        return False


def _ai_credits_out(user_id: Any) -> bool:
    """True when the member has no AI credits left AND credits are their limit. Never raises
    (`credit_block` fails open)."""
    from origin.services.report_ai import llm  # noqa: PLC0415

    return llm.credit_block(str(user_id), monthly=False) == llm.SKIP_NO_CREDITS


def _row(sched, zone, readable_chats: set[Any] | None = None) -> dict[str, Any]:
    """The service's words, with the camelCase keys the rest of Settings uses."""
    p = schedule_text.present(sched, zone)
    out: dict[str, Any] = {
        "id": p["schedule_id"],
        "name": p["name"],
        "job": p["job"],
        "jobTitle": p["job_title"],
        "params": p["params"],
        "when": p["when"],
        "frequency": p["frequency"],
        "timeOfDay": p["time_of_day"],
        "enabled": p["enabled"],
        "deliverPush": p["deliver_push"],
        "nextRun": p["next_run"],
        "lastRun": p["last_run"],
        "lastStatus": p["last_status"],
    }
    for wire, key in (
        ("weekdays", "weekdays"),
        ("monthDay", "month_day"),
        ("runDate", "run_date"),
        ("pausedReason", "paused_reason"),
        ("aiEffort", "ai_effort"),
        ("aiEffortEffective", "ai_effort_effective"),
        ("lastError", "last_error"),
        ("lastResult", "last_result"),
        ("problem", "problem"),
    ):
        if key in p:
            out[wire] = p[key]
    # Where the report goes (MIP-1420): absent = the Inbox. REST only; the connected-AI-app tools
    # keep their shape.
    if sched.deliver_channel_id:
        channel = sched.deliver_channel
        title = channel.title or (channel.project.project_name if channel.project_id else "")
        if readable_chats is not None and sched.deliver_channel_id not in readable_chats:
            title = ""  # the member is no longer in that chat: its name is not theirs to read
        out["deliverChannelId"] = str(sched.deliver_channel_id)
        out["deliverChannel"] = {
            "id": str(sched.deliver_channel_id),
            "title": title,
            "kind": "project" if channel.project_id else "group",
        }
    out.update(_running(sched, zone))
    # The stable code beside the English label above (MIP-1231): `manual`, `failures`,
    # `left_team`, `inactive` or `plan`. REST only; the connected-AI-app tools keep their shape.
    if not sched.enabled and sched.paused_reason:
        out["pausedReasonCode"] = sched.paused_reason
    return out


def _running(sched, zone) -> dict[str, Any]:
    """Whether a run holds the schedule right now (MIP-2457), so the page can say "Running…"
    from the server's word. `runningSince` is written as `lastRun` will be for that run."""
    since = schedules.running_since(sched)
    if since is None:
        return {"running": False}
    return {"running": True, "runningSince": schedule_text.local_time(since, zone)}


def _run_answer(out: dict[str, Any]) -> dict[str, Any]:
    """The service's run answer with the REST casing."""
    if "started_at" not in out:
        return out
    return {**{k: v for k, v in out.items() if k != "started_at"}, "startedAt": out["started_at"]}


def _job(entry: dict[str, Any]) -> dict[str, Any]:
    """A job of the catalog with the camelCase keys the page reads: `usesAi` (false: hide the AI
    effort control), `effortDefault`, and `effortCost`, an ESTIMATE per level."""
    return {
        "job": entry["job"],
        "title": entry["title"],
        "description": entry["description"],
        "params": entry["params"],
        # The member writes a message that is sent as them (MIP-2482): the form shows the chat
        # editor and `messageChatTargets`, with no Inbox and no push. Absent for the others.
        **({"postsAsOwner": True} if entry.get("posts_as_owner") else {}),
        "usesAi": entry["uses_ai"],
        # Whether its report may be posted in a chat other people read (MIP-1420): it is about
        # one project. Any job may go to a chat the member is alone in.
        "shareable": JOBS[entry["job"]].shareable if entry["job"] in JOBS else False,
        "effortDefault": entry["effort_default"],
        "effortCost": _camel_cost(entry["effort_cost"]),
        # A job that saves a note on each run (a dashboard): the plan's saves-per-hour sentence the
        # form shows beside the schedule (MIP-2359). Absent for the others.
        **({"savesNote": entry["saves_note"]} if entry.get("saves_note") else {}),
    }


def _camel_cost(cost: dict[str, Any] | None) -> dict[str, Any] | None:
    if cost is None:
        return None
    return {
        "estimate": cost["estimate"],
        "basis": cost["basis"],
        "levels": {
            level: {
                "model": row["model"],
                "creditsMilli": row["credits_milli"],
                "usdMicro": row["usd_micro"],
            }
            for level, row in cost["levels"].items()
        },
    }


def _ask_before_ai(
    request, *, job: Any = None, params: Any = None, schedule_id: Any = None
) -> None:
    """A schedule whose report is made by AI is AI use like any other: the phone app asks first
    (MIP-3489). `schedule_id` reads what it runs; another person's id reads nothing."""
    if not (ai_consent.is_required() and app_words.from_app(request)):
        return
    if schedule_id is not None:
        row = (
            MemberSchedule.objects.filter(user_id=request.user.pk, pk=as_uuid(schedule_id))
            .values_list("job", "params")
            .first()
        )
        if row is None:
            return
        job, params = row[0], params if isinstance(params, dict) else row[1]
    spec = JOBS.get(job) if isinstance(job, str) else None
    if spec is not None and spec.ai_applies(params if isinstance(params, dict) else {}):
        ai_consent.check(request)


class _Base(AuthenticatedAPIView):
    authentication_classes = [SessionJWTAuthentication]
    throttle_classes = [SchedulesThrottle]

    def _ctx(self, request, team_id: Any) -> ToolContext | Response:
        """The member and the team they name; a team that is not a UUID or that they are not
        in is refused by the service as the same "not found" an unknown schedule gets."""
        team = as_uuid(team_id)
        if team is None:
            return _error("`team_id` is required.")
        return ToolContext(team_id=str(team), user_id=str(request.user.id))

    def _run(self, call):
        try:
            return call(), None
        except schedules.ScheduleNotFound as exc:
            return None, _error(self._say(exc), status.HTTP_404_NOT_FOUND)
        except schedules.SchedulePlanRequired as exc:
            # Free (MIP-1213): the upgrade sentence, 403, and a code the page keys on to show
            # its upgrade call instead of a form. Listing, pausing and deleting still work.
            return None, Response(
                {"error": str(exc), "code": "plan_required"}, status=status.HTTP_403_FORBIDDEN
            )
        except schedules.ScheduleLimitReached as exc:
            # The plan's count (MIP-1960): 429 like the other plan limits, with the numbers; the
            # sentence is English, the page words it in the member's language from the code.
            return None, Response(
                {
                    "error": str(exc),
                    "code": "plan_limit",
                    "limit_reached": True,
                    "used": exc.used,
                    "limit": exc.limit,
                    "category": exc.category,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        except schedules.ScheduleError as exc:
            return None, _error(self._say(exc))

    def _say(self, exc: Exception) -> str:
        """The refusal in the member's language. The plan's two sentences are not translated
        here: the page says those itself, from the code."""
        return schedule_error_words.say(self.request.user.pk, str(exc))


class ScheduleListView(_Base):
    def get(self, request):
        ctx = self._ctx(request, request.query_params.get("team_id"))
        if isinstance(ctx, Response):
            return ctx
        # A member's first list in their default team creates the suggested schedules
        # (MIP-1178). Never raises, and only for a live member of this team.
        allowed = schedules.plan_allows(request.user.pk)
        if allowed:  # Core and up (MIP-1213); a Free member is never seeded, so skip the work
            schedule_defaults.seed_if_default_team(request.user, ctx.team_id)
        rows, problem = self._run(lambda: schedules.list_schedules(ctx))
        if problem:
            return problem
        zone = user_zone(request.user)
        readable = schedule_audience.readable_ids(
            request.user.pk, (s.deliver_channel_id for s in rows)
        )
        return Response(
            {
                # Core and up (MIP-1213): False shows the upgrade call instead of the form.
                "planAllowed": allowed,
                "planMessage": "" if allowed else schedules.PLAN_SENTENCE,
                # Whether AI reports can run here at all (MIP-1309): the same test a job makes
                # before it calls a model. False hides the AI switch, the effort and the cost.
                "aiAvailable": _ai_available(request.user.pk),
                # The member's AI credits are used up (MIP-1967): the form shows the AI switch off
                # and disabled, with the buy/upgrade actions, instead of offering a run that
                # would skip its AI part.
                "aiCreditsOut": _ai_credits_out(request.user.pk),
                "timeZone": zone.key,
                "limit": schedules.schedule_limit(request.user.pk),
                "jobs": [_job(j) for j in schedule_text.job_catalog(owner_posts=True)],
                "schedules": [_row(s, zone, readable) for s in rows],
                # The chats a report can be pointed at (MIP-1420), for the form's picker. Whether
                # a given report may go to one is decided when the schedule is saved.
                "chatTargets": schedule_audience.chat_targets(request.user.pk, ctx.team_id),
                # The chats a scheduled message can be sent to (MIP-2482): public group chats too.
                "messageChatTargets": schedule_audience.message_targets(
                    request.user.pk, ctx.team_id
                ),
                # What the member does not have of the two defaults: one step to (re-)add.
                "suggestions": [
                    {
                        "key": d["key"],
                        "name": d["name"],
                        "job": d["job"],
                        "params": d["params"],
                        "frequency": d["frequency"],
                        "timeOfDay": d["time_of_day"],
                    }
                    for d in (schedule_defaults.suggestions_for(rows) if allowed else [])
                ],
            }
        )

    def post(self, request):
        body = request.data
        ctx = self._ctx(request, body.get("team_id"))
        if isinstance(ctx, Response):
            return ctx
        fields = _changes(body)
        _ask_before_ai(request, job=fields.get("job"), params=fields.get("params"))
        if fields.get("run_now") is True:
            # "Run right away" (MIP-2402): a one-time schedule made and run at once. The server
            # picks the date and time; the run's own result, or `started` for a slow job
            # (MIP-2457), comes back with the schedule.
            made, problem = self._run(
                lambda: schedules.create_and_run(
                    ctx,
                    name=fields.get("name"),
                    job=fields.get("job"),
                    params=fields.get("params"),
                    frequency=fields.get("frequency"),
                    deliver_push=bool(fields.get("deliver_push", True)),
                    ai_effort=fields.get("ai_effort"),
                    deliver_channel_id=fields.get("deliver_channel_id"),
                )
            )
            if problem:
                return problem
            sched, out = made
            return Response(
                {"schedule": _row(sched, user_zone(request.user)), "run": _run_answer(out)},
                status=201,
            )
        sched, problem = self._run(
            lambda: schedules.create(
                ctx,
                name=fields.get("name"),
                job=fields.get("job"),
                params=fields.get("params"),
                frequency=fields.get("frequency"),
                time_of_day=fields.get("time_of_day"),
                weekdays=fields.get("weekdays"),
                month_day=fields.get("month_day"),
                run_date=fields.get("run_date"),
                deliver_push=bool(fields.get("deliver_push", True)),
                ai_effort=fields.get("ai_effort"),
                deliver_channel_id=fields.get("deliver_channel_id"),
            )
        )
        if problem:
            return problem
        return Response({"schedule": _row(sched, user_zone(request.user))}, status=201)


class ScheduleDetailView(_Base):
    def patch(self, request, schedule_id):
        body = request.data
        ctx = self._ctx(request, request.query_params.get("team_id"))
        if isinstance(ctx, Response):
            return ctx
        changes = _changes(body)
        enabled = body.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            return _error("`enabled` must be true or false.")
        if not changes and enabled is None:
            return _error("Nothing to change.")
        if enabled or changes:
            _ask_before_ai(request, params=changes.get("params"), schedule_id=schedule_id)

        def apply():
            sched = None
            if changes:
                sched = schedules.update(ctx, schedule_id, **changes)
            if enabled is not None:
                sched = schedules.set_enabled(ctx, schedule_id, enabled)
            return sched

        sched, problem = self._run(apply)
        if problem:
            return problem
        return Response({"schedule": _row(sched, user_zone(request.user))})

    def delete(self, request, schedule_id):
        ctx = self._ctx(request, request.query_params.get("team_id"))
        if isinstance(ctx, Response):
            return ctx
        _, problem = self._run(lambda: schedules.delete(ctx, schedule_id))
        if problem:
            return problem
        return Response(status=status.HTTP_204_NO_CONTENT)


class ScheduleRunView(_Base):
    def post(self, request, schedule_id):
        ctx = self._ctx(request, request.query_params.get("team_id"))
        if isinstance(ctx, Response):
            return ctx
        _ask_before_ai(request, schedule_id=schedule_id)
        out, problem = self._run(lambda: schedules.run_now(ctx, schedule_id))
        if problem:
            return problem
        return Response(_run_answer(out))


def _dashboard_note(row) -> dict[str, Any]:
    note = row["note"]
    return {
        "noteId": note.note_id,
        "noteType": schedule_dashboards.NOTE_TYPE,
        "title": note.title,
        # Where the app shows it (MIP-2408): Team Notes, not My Notes or Shared with me.
        "inTeamFolder": row["in_team_folder"],
    }


class ScheduleDashboardsView(_Base):
    """The "Custom dashboards by AI" tab (MIP-2356): the member's own dashboard schedules and the
    dashboards other members' schedules keep that this member may read. Only the note's id and
    title and its owner's display name are sent for a shared one; the schedule behind it is
    private, and a note the member cannot open never appears (the note ACL decides)."""

    def get(self, request):
        ctx = self._ctx(request, request.query_params.get("team_id"))
        if isinstance(ctx, Response):
            return ctx
        found = TeamMembers.objects.filter(
            team_id=ctx.team_id, attendee_id=ctx.user_id, is_deleted=False, team__is_deleted=False
        ).exists()
        if not found:
            return _error("Schedule not found.", status.HTTP_404_NOT_FOUND)
        data = schedule_dashboards.list_dashboards(ctx)
        zone = user_zone(request.user)
        own = []
        for row in data["own"]:
            p = schedule_text.present(row["schedule"], zone)
            item: dict[str, Any] = {
                "scheduleId": p["schedule_id"],
                "name": p["name"],
                "enabled": p["enabled"],
                "lastRun": p["last_run"],
                "lastStatus": p["last_status"],
                "note": _dashboard_note(row) if row["note"] else None,
                **_running(row["schedule"], zone),
            }
            if "paused_reason" in p:
                item["pausedReason"] = p["paused_reason"]
            own.append(item)
        shared = [
            {**_dashboard_note(row), "ownerName": row["owner"].username or ""}
            for row in data["shared"]
        ]
        return Response({"own": own, "shared": shared})
