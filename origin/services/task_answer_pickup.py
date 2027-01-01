"""A person's answer goes back to the AI app that asked (MIP-4196).

An app asks in a task comment (`task_questions`) and the person answers wherever they are. This
module hands that answer to the asker's own apps and records that it was handed out, so the app
can say "Picked up by Claude" only when that is true. Nothing here starts, wakes or steers an app:
an answer is given only in the reply to a call the app (or its plugin's hook) makes.

**Who gets an answer.** Only the person whose app asked (`asked_by`), on a task they can read now,
in the team of their credential, for `RECENT_DAYS` days after the answer. Never another member.

**Once.** `picked_up_at` is the first time any of their apps was given it, marked from the result
as it leaves (`mark_shown`, after the size limits), never for a row that was cut. The plugin's hook also
names the Claude Code session that asked (`note_session`): that session is given its answer even
when another app read it first, and until then other running sessions leave it alone. A session
that calls for the first time (a new one) may take it.

An answer recorded by the caller's own connection is not sent back to it: it heard it already.
The session that asked is the exception, because several sessions share one connection and the
answer may have been given in another: it can hear its own twice, never not at all.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.core.cache import cache
from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.crypto import salted_hmac

from origin.models.task.task_question_models import TaskQuestion
from origin.search_engine.agent.tools.base import ToolContext, wrap_workspace_content
from origin.services import app_links, task_questions
from origin.services.item_lines import readable_task_q
from origin.services.mcp_client_family import COUNTED_FAMILIES
from origin.services.write_via import recorded_via

APP_OTHER = "other"
# The most answers one hook call or one briefing gives; the rest come on a later call.
HOOK_CAP = 3
BRIEFING_CAP = 5
SCAN_CAP = 50
# A session is handed an answer to a question it did not ask only this long after the answer was
# given: older ones stay in `get_my_briefing` and `get_task`. Without it a backlog comes with every
# prompt, a few at a time.
OTHERS_FRESH = timedelta(hours=48)
QUESTION_CHARS = 200
ANSWER_CHARS = 500
# The tools whose results show answers to the person whose app asked.
SHOWS_ANSWERS = frozenset({"get_task", "get_my_briefing"})
# A question is bound to the session that asked only right after it was asked.
BIND_WINDOW = timedelta(minutes=10)
# How long a session is remembered as one that has called before.
SESSION_TTL = 30 * 24 * 60 * 60


def reader_app() -> str | None:
    """The kind of AI app the call in progress comes from (`claude`, `chatgpt`, `other`), or None
    when it is not a key or a connected app."""
    via = recorded_via()
    if via is None:
        return None
    app = via.get("app")
    return app if app in COUNTED_FAMILIES else APP_OTHER


def _recorded_here(ctx: ToolContext) -> Q | None:
    """The caller's answers that the calling connection itself recorded, as a subquery (a JSON
    key that is missing would make a plain `exclude` drop rows that must stay)."""
    via = recorded_via()
    for key in ("connection_id", "key_id"):
        if via and via.get(key):
            mine = TaskQuestion.objects.filter(
                asked_by_id=ctx.user_id,
                answer_via__kind=via.get("kind"),
                **{f"answer_via__{key}": via[key]},
            )
            return Q(pk__in=mine.values("pk"))
    return None


def session_key(session_id: Any) -> str:
    """A keyed hash of the client's session id (the raw id is never stored)."""
    raw = str(session_id or "").strip()[:200]
    return salted_hmac("task-question-session", raw).hexdigest()[:32] if raw else ""


def first_call_of(user_id: str, session: str) -> bool:
    """Is this the first call this session makes? False when the cache cannot say."""
    if not session:
        return False
    try:
        return bool(cache.add(f"taskq:session:{user_id}:{session}", 1, SESSION_TTL))
    except Exception:  # noqa: BLE001 - a hint: the asking session is still served
        return False


def forget_session(user_id: str, session: str) -> None:
    """Its first call gave nothing in time: the next one is still a new session's."""
    try:
        cache.delete(f"taskq:session:{user_id}:{session}")
    except Exception:  # noqa: BLE001 - a hint
        pass


def note_session(ctx: ToolContext, session: str, asked: Any) -> None:
    """The plugin's hook after `add_comment`: this session asked the question with these words."""
    text = str(asked or "").strip()
    if not session or not text:
        return
    q = (
        TaskQuestion.objects.filter(
            team_id=ctx.team_id,
            asked_by_id=ctx.user_id,
            question=text[: task_questions.MAX_QUESTION],
            asked_session="",
            created_at__gte=timezone.now() - BIND_WINDOW,
        )
        .order_by("-created_at")
        .values_list("pk", flat=True)
        .first()
    )
    if q is not None:
        TaskQuestion.objects.filter(pk=q, asked_session="").update(asked_session=session)


def waiting(
    ctx: ToolContext, session: str = "", project_id: int | None = None
) -> list[TaskQuestion]:
    """The caller's answered questions not given out yet (to any app, or to the session that
    asked): the calling session's own questions first, then newest answer first, so that a backlog
    can never keep a new answer out of the `SCAN_CAP` rows read. One query."""
    unseen = Q(picked_up_at__isnull=True)
    if (here := _recorded_here(ctx)) is not None:
        unseen &= ~here
    if session:
        unseen |= Q(asked_session=session, session_got_at__isnull=True)
    qs = task_questions._live(
        TaskQuestion.objects.filter(
            unseen,
            team_id=ctx.team_id,
            asked_by_id=ctx.user_id,
            ask_via__isnull=False,
            answered_at__gte=timezone.now() - timedelta(days=task_questions.RECENT_DAYS),
        )
    ).filter(readable_task_q(ctx, "task__"))
    if project_id is not None:
        qs = qs.filter(task__project_id=project_id)
    order = ["-answered_at"]
    if session:
        qs = qs.annotate(mine=Case(When(asked_session=session, then=Value(0)), default=Value(1)))
        order.insert(0, "mine")
    return list(qs.select_related("task__project", "answered_by").order_by(*order)[:SCAN_CAP])


def mark(q: TaskQuestion, app: str, *, own_session: bool = False) -> bool:
    """Record that `app` was given this answer. False when someone else took it a moment ago."""
    now = timezone.now()
    rows = TaskQuestion.objects.filter(pk=q.pk)
    if not own_session:
        return bool(
            rows.filter(picked_up_at__isnull=True).update(picked_up_at=now, picked_up_app=app)
        )
    return bool(
        rows.filter(session_got_at__isnull=True).update(
            session_got_at=now,
            picked_up_at=Coalesce("picked_up_at", Value(now)),
            picked_up_app=Case(
                When(picked_up_at__isnull=True, then=Value(app)), default=F("picked_up_app")
            ),
        )
    )


def for_session(rows: list[TaskQuestion], session: str, new_session: bool) -> list[TaskQuestion]:
    """Which of the waiting answers this session should get: its own questions first; then those
    no session claimed; and, for a new session, any nobody picked up. Others than its own only while
    fresh (`OTHERS_FRESH`)."""
    own = [q for q in rows if session and q.asked_session == session]
    fresh_since = timezone.now() - OTHERS_FRESH
    other = [
        q
        for q in rows
        if q not in own
        and q.picked_up_at is None
        and q.answered_at >= fresh_since
        and (new_session or not q.asked_session)
    ]
    return own + other


def answer_of(q: TaskQuestion) -> str:
    text = " — ".join(part for part in (q.answer_option, q.answer_text) if part)
    return text if len(text) <= ANSWER_CHARS else text[:ANSWER_CHARS] + "… (all of it: get_task)"


def took_without_reason(q: TaskQuestion) -> dict[str, Any]:
    """For a click on the recommended choice: what was recommended, and how to record it."""
    if q.answer_text or not task_questions.took_recommendation(q):
        return {}
    return {
        "took_recommendation": True,
        "recommendation": wrap_workspace_content(q.recommendation),
        "note": task_questions.TOOK_NOTE,
    }


def _row(q: TaskQuestion) -> dict[str, Any]:
    return {
        "task": q.task.display_id,
        "task_id": q.task_id,
        "comment_id": q.comment_id,
        "url": app_links.task_url(q.task.project_id, q.task_id, q.comment_id),
        "question": wrap_workspace_content(q.question[:QUESTION_CHARS]),
        "answer": wrap_workspace_content(answer_of(q)),
        "by": q.answered_by.username if q.answered_by else None,
        "at": q.answered_at.isoformat(),
        **took_without_reason(q),
    }


def with_my_answers(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    """`get_my_briefing` augment: answers to the caller's apps' questions not picked up yet. One
    query when there are none; nothing while `AGENT_QUESTIONS` is off. `mark_shown` marks them."""
    if not task_questions.enabled() or reader_app() is None:
        return payload
    project = args.get("project_id")
    project = int(project) if str(project or "").isdigit() else None
    rows = waiting(ctx, project_id=project)[:BRIEFING_CAP]
    if not rows:
        return payload
    # First, so that a long briefing is the last thing to cost an answer its place.
    return {"answers_to_your_questions": [_row(q) for q in rows], **payload}


def mark_shown(tool: str, payload: dict[str, Any], ctx: ToolContext) -> None:
    """The answers this final result carries to the person whose app asked are picked up now.

    Called with the result as it is about to be sent, after the size limits, so an answer that was
    cut is not marked. It changes nothing in the result and queries only when there are answers."""
    app = reader_app()
    if app is None:
        return
    shown: list[tuple[Any, Any]] = []
    if tool == "get_my_briefing":
        rows = payload.get("answers_to_your_questions") or ()
        shown = [(row.get("task_id"), row.get("comment_id")) for row in rows]
    elif tool == "get_task":
        changed = payload.get("changed_since_your_last_read")
        rows = [
            *(payload.get("questions") or ()),
            *((changed.get("answers") or ()) if isinstance(changed, dict) else ()),
        ]
        shown = [
            (payload.get("task_id"), row.get("comment_id"))
            for row in rows
            if row.get("answer") and str(row.get("asked_by")) == ctx.user_id
        ]
    wanted = Q()
    for task_id, comment_id in shown:
        if isinstance(task_id, int) and isinstance(comment_id, int):
            wanted |= Q(task_id=task_id, comment_id=comment_id)
    if wanted:
        TaskQuestion.objects.filter(
            wanted,
            asked_by_id=ctx.user_id,
            answered_at__isnull=False,
            picked_up_at__isnull=True,
        ).update(picked_up_at=timezone.now(), picked_up_app=app)
