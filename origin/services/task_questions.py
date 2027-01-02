"""An agent's question to a person, as a kind of task comment (MIP-3285).

The question is posted as an ordinary comment (readable text, the decider @mentioned, so nothing new
is needed in the app to see it) and a `TaskQuestion` row keeps its structure and, later, the answer.
The answer may come from anywhere (the Claude console, a terminal, chat, a plain comment): whoever
hears it records it with `record_answer`, saying where it was given. A plain reply comment by the
decider can be recorded as the answer by pointing at it.

Rules, from the owner's decision note (MIP-3282):
  * nothing here asks the person for a step; a person who never opens Genos can still answer;
  * task status is never written; it is read only to close a question with its task (MIP-3348);
  * open = `answered_at` is null, the question's comment is not deleted and its task does not read
    as Closed, Rejected or Deleted (`effective_status`, so also through a closed parent or
    milestone). That is derived at read time: nothing is rewritten, so reopening the task brings
    the question back, and an answer is still accepted on a question closed with its task;
  * the whole feature is MCP-side and exists only while `AGENT_QUESTIONS` is on.
"""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from functools import partial
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from origin.models.project.prj_models import ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.models.task.task_question_models import TaskQuestion
from origin.search_engine.agent.acl import task_acl_user_ids
from origin.search_engine.agent.tools import shared_write, task_access
from origin.search_engine.agent.tools.base import (
    ToolContext,
    ToolError,
    wrap_workspace_content,
)
from origin.search_engine.agent.tools.project_gone import task_is_gone
from origin.search_engine.text_extraction import extract_text
from origin.services import app_links, content_filter
from origin.services.item_lines import readable_task_q, task_readable_by_q
from origin.services.task_ancestry import CLOSED, DELETED, REJECTED, effective_statuses
from origin.services.write_via import recorded_via

log = logging.getLogger(__name__)

MAX_QUESTION = 300
MAX_OPTIONS = 6
MAX_OPTION = 80
MAX_RECOMMENDATION = 300
MAX_ANSWER_TEXT = 1000
MAX_WHERE = 60
RECENT_DAYS = 14
OPEN_CAP = 50
OPEN_SCAN_CAP = 500
SHOWN_CAP = 20

DESCRIPTION = (
    " With `question` (text, options, your recommendation, `decider_id`, `due_date`), the comment "
    "also asks a person something: it is written out for them and the decider is notified. Do not "
    "wait on Genos for the answer: the person may give it anywhere, so when you hear it, record it "
    "with `record_question_answer`."
)


# The `question` argument of `add_comment` (MCP only, while the switch is on).
QUESTION_ARG = {
    "type": "object",
    "description": "Ask a person something. They may answer anywhere.",
    "properties": {
        "text": {
            "type": "string",
            "description": f"The question, one or two sentences, at most {MAX_QUESTION} characters.",
        },
        "options": {
            "type": "array",
            "items": {"type": "string"},
            "description": f"At most {MAX_OPTIONS} choices, each at most {MAX_OPTION} characters.",
        },
        "recommendation": {
            "type": "string",
            "description": f"What you would choose, and why, at most {MAX_RECOMMENDATION} characters.",
        },
        "decider_id": {
            "type": "string",
            "description": "User id of the member who decides. Default: the task's assignee.",
        },
        "due_date": {"type": "string", "description": "Answer by, YYYY-MM-DD."},
    },
    "required": ["text"],
}


# What an app is told when a person clicked the recommended choice and typed nothing (MIP-4278).
TOOK_NOTE = (
    "They chose the option recommended and typed no reason. In a decision note, say they took the "
    "recommendation and give its reason as the recommendation's, not as their own words."
)
# What may follow the recommended option's words, so that "March is too early" recommends nothing.
_AFTER_OPTION = r"(?:$|\s*[.:,;。、：，；(（—–]|\s+-\s|\s+because\b)"


# Where a recommendation's first clause ends. A comma does not: "Yes, merge only the first" is one
# clause. Nor does a dot or colon between digits ("1.5").
_CLAUSE_END = re.compile(r"[.:](?!\d)|[;。：；(（—–]|\s+-\s")
# After that clause, words that take it back or ask for more than the option says.
_HEDGE = re.compile(
    r"(?i)[\s.,]*(?:(?:but|only|if|with|after|once|when|unless|and|or|then|later|except|provided"
    r"|however|never|not (?:yet|now)|no(?=\s*(?:[.:,;]|$)))\b|でも|ただし|ただ、|しかし|\()"
)
# A "Yes" that changes something, so a bare "Yes" does not mean it.
_YES_BUT = re.compile(r"yes\W+but\b")
_WITH_CHANGES = re.compile(r"\bwith (?:my )?(?:changes|edits)\b")
_BRACKET_LABEL = r"^\(\s*(\w{1,3})\s*\)"
# Later in that first sentence, words that say something else than the option: "all except the
# last", "wait for counsel", "the second one only", "next week", "take B".
_TAKEN_BACK = re.compile(
    r"(?i)^\W*(?:not|wait)\b|\b(?:instead|all (?:but|except)|tomorrow|next (?:week|month))\b"
    r"|\bonly\W*$|(?-i:\b(?:[Tt]ake|[Pp]ick|[Cc]hoose) \(?[A-Z]\b)|ただし|以外"
)
_SENTENCE_END = re.compile(r"[!?。！？]|\.(?!\d)")


def _named_by_first_clause(options: list[str], recommendation: str) -> str | None:
    """The one option that the recommendation's first words begin: "Yes: ..." for "Yes, merge it",
    "A. ..." for "A: ...", "Accept it: ..." for "Yes, accept it and close"."""
    # "(a): ..." names the option labelled "(a)"; "(a) and (b)" names none.
    text = re.sub(_BRACKET_LABEL + r"(?=\s*(?:[.:,;。：，、]|$))", r"\1:", recommendation)
    head, *rest = _CLAUSE_END.split(text, maxsplit=1)
    head = head.strip().casefold()
    tail_text = rest[0] if rest else ""
    sentence = _SENTENCE_END.split(tail_text.lstrip(" .。"), maxsplit=1)[0]
    if not head or _HEDGE.match(tail_text) or _TAKEN_BACK.search(sentence):
        return None
    # A single letter or number is a label: only an option labelled with it counts, not "A new ...".
    label = re.fullmatch(r"[a-z]|\d{1,2}", head)
    if label:
        tail = r"\s*[:.)](?!\d)"
    elif head == "no":
        # "No" alone means an option that says no, not "No limit".
        tail = r"\s*(?:$|[.:,;。：，、；(（—–])"
    else:
        tail = r"(?!\w|[.,]\d)"
    begins = re.compile(re.escape(head) + tail)
    found = []
    for option in options:
        words = re.sub(_BRACKET_LABEL, r"\1:", option.strip()).casefold()
        if head == "yes" and (_YES_BUT.match(words) or _WITH_CHANGES.search(words)):
            continue
        # Also past the option's own "Yes, ", never past a "No, ", which would turn it around.
        if begins.match(words) or begins.match(re.sub(r"^yes\s*[,:]\s*", "", words)):
            found.append(option)
    return found[0] if len(found) == 1 else None


def recommended_option(options: list[str], recommendation: str) -> str | None:
    """The option a recommendation names at its start: by its words ("March: ..."), its number
    ("Option 2 ...") or, for one option alone, its first words ("Yes: ..."). None when it is not
    certain, so nothing is claimed about the person."""
    text = (recommendation or "").strip()
    numbered = re.match(r"(?i)option\s*(\d)(?!\d)", text)
    if numbered:
        index = int(numbered.group(1)) - 1
        return options[index] if 0 <= index < len(options) else None
    for option in sorted(options, key=len, reverse=True):
        words = option.strip().rstrip(".。")
        if words and re.match(re.escape(words) + _AFTER_OPTION, text, re.IGNORECASE):
            return option
    return _named_by_first_clause(options, text)


def took_recommendation(q: TaskQuestion) -> bool:
    return bool(q.answer_option) and q.answer_option == recommended_option(
        q.options, q.recommendation
    )


def enabled() -> bool:
    return bool(getattr(settings, "AGENT_QUESTIONS", False))


# --- asking ---------------------------------------------------------------------------------


def _text(value: Any, name: str, limit: int, *, required: bool = False) -> str:
    out = str(value).strip() if value not in (None, "") else ""
    if required and not out:
        raise ToolError(f"`question.{name}` is required.")
    if len(out) > limit:
        raise ToolError(f"`question.{name}` is too long ({len(out)} characters; at most {limit}).")
    return out


def _task_of(args: dict[str, Any]) -> TaskMaster:
    try:
        return TaskMaster.objects.select_related("project").get(task_id=int(args.get("task_id")))
    except (TaskMaster.DoesNotExist, TypeError, ValueError):
        raise ToolError("Task not found.")


def prepare_question(
    args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    """Before `add_comment` runs: check the `question` and write it out after the comment text.

    The checked question replaces the raw one in `mcp_args`, for `save_question` after the write.
    Nothing is written here, so a refused question leaves no comment."""
    raw = mcp_args.get("question")
    if raw is None:
        return args
    if not isinstance(raw, dict):
        raise ToolError("`question` must be an object with at least `text`.")
    task = _task_of(args)
    if str(task.team_id or "") != ctx.team_id or task.is_deleted:
        raise ToolError(shared_write.task_words(task, ctx) or "Task not found.")
    text = _text(raw.get("text"), "text", MAX_QUESTION, required=True)
    options_raw = raw.get("options") or []
    if not isinstance(options_raw, list) or len(options_raw) > MAX_OPTIONS:
        raise ToolError(f"`question.options` is a list of at most {MAX_OPTIONS} short choices.")
    options = [_text(o, "options", MAX_OPTION, required=True) for o in options_raw]
    if len({o.lower() for o in options}) != len(options):
        raise ToolError("`question.options` has the same choice twice.")
    recommendation = _text(raw.get("recommendation"), "recommendation", MAX_RECOMMENDATION)
    decider_id = str(raw.get("decider_id") or task.assignee_id or "")
    if not decider_id:
        raise ToolError(
            "The task has no assignee: pass `question.decider_id`, the member who decides."
        )
    member = (
        ProjectMembers.objects.filter(project_id=task.project_id, attendee_id=decider_id)
        .select_related("attendee")
        .first()
    )
    if member is None or member.attendee is None:
        raise ToolError("`question.decider_id` must be a member of the task's project.")
    due = None
    if raw.get("due_date") not in (None, ""):
        try:
            due = date.fromisoformat(str(raw["due_date"])[:10])
        except ValueError:
            raise ToolError("`question.due_date` must be a date, YYYY-MM-DD.")
    clean = {
        "text": text,
        "options": options,
        "recommendation": recommendation,
        "decider_id": decider_id,
        "due_date": due.isoformat() if due else None,
    }
    mcp_args["question"] = clean
    body = (args.get("body_text") or "").strip()
    lines = [
        f"**Question for [@{member.attendee.username}](user:{decider_id}):** {text}",
        *[f"{i}. {o}" for i, o in enumerate(options, 1)],
    ]
    if recommendation:
        lines.append(f"**Recommended:** {recommendation}")
    if due:
        lines.append(f"**Answer by:** {due.isoformat()}")
    lines.append("_Answer here, in chat, or tell your AI app: it records the answer._")
    return {**args, "body_text": (body + "\n\n" if body else "") + "\n".join(lines)}


def save_question(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    """After `add_comment` ran: file the question row for the comment it posted."""
    clean = mcp_args.get("question")
    if not isinstance(clean, dict) or not payload.get("comment_id"):
        return payload
    task = _task_of(args)
    try:
        TaskQuestion.objects.create(
            team_id=ctx.team_id,
            task=task,
            comment_id=payload["comment_id"],
            asked_by_id=ctx.user_id,
            decider_id=clean["decider_id"],
            question=clean["text"],
            options=clean["options"],
            recommendation=clean["recommendation"],
            due_date=date.fromisoformat(clean["due_date"]) if clean["due_date"] else None,
            ask_via=recorded_via(),
        )
    except Exception:  # noqa: BLE001 - the comment is posted; it reads as a plain comment
        log.warning("MIP-3285: could not file the question row", exc_info=True)
        return {**payload, "question": "not recorded: the comment is posted as plain text"}
    return {**payload, "question": "recorded; answer it with record_question_answer"}


# --- answering ------------------------------------------------------------------------------


def _readable_task(raw_task_id: Any, ctx: ToolContext) -> TaskMaster:
    try:
        task = TaskMaster.objects.select_related("project").get(task_id=int(raw_task_id))
    except (TaskMaster.DoesNotExist, TypeError, ValueError):
        raise ToolError("Task not found.")
    if str(task.team_id or "") != ctx.team_id or task_is_gone(task) or task.is_deleted:
        raise ToolError(shared_write.task_words(task, ctx) or "Task not found.")
    allowed = task_acl_user_ids(task.project_id, task.assignee_id, task.reporter_id)
    if ctx.user_id not in allowed:
        raise task_access.unreadable(task, ctx, "Not authorized to answer on this task.")
    return task


def record_answer(
    ctx: ToolContext,
    *,
    task_id: Any,
    question_comment_id: Any,
    choice: Any = None,
    answer_text: Any = None,
    answered_where: Any = None,
    answered_by: Any = None,
    reply_comment_id: Any = None,
) -> dict[str, Any]:
    """`record_question_answer`: the answer, wherever the person gave it."""
    from origin.search_engine.agent.tools.add_comment import _run as add_comment  # noqa: PLC0415
    from origin.search_engine.agent.tools.add_comment import _wrap_blocknote  # noqa: PLC0415

    task = _readable_task(task_id, ctx)
    try:
        comment_id = int(question_comment_id)
    except (TypeError, ValueError):
        raise ToolError("`question_comment_id` is the comment that holds the question.")
    q = (
        TaskQuestion.objects.select_related("decider", "answered_by")
        .filter(task_id=task.task_id, comment_id=comment_id)
        .first()
    )
    if q is None:
        raise ToolError("That comment is not a question.")
    if q.answered_at:
        who = q.answered_by.username if q.answered_by else "someone"
        raise ToolError(
            f"Already answered by {who} on {q.answered_at.date().isoformat()}: "
            f"{q.answer_option or q.answer_text}."
        )

    choice = _text(choice, "choice", MAX_OPTION)
    answer_text = _text(answer_text, "answer_text", MAX_ANSWER_TEXT)
    where = _text(answered_where, "answered_where", MAX_WHERE)
    reply_id = reply_comment_id
    answered_by = str(answered_by or ctx.user_id)
    if choice:
        match = next((o for o in q.options if o.lower() == choice.lower()), None)
        if match is None:
            raise ToolError(f"`choice` must be one of: {'; '.join(q.options) or '(no options)'}.")
        choice = match
    if reply_id not in (None, ""):
        reply = TaskComments.objects.filter(
            task_id=task.task_id, comment_id=reply_id, is_deleted=False
        ).first()
        if reply is None or reply.comment_id <= q.comment_id:
            raise ToolError("`reply_comment_id` must be a later comment on the same task.")
        if str(reply.sender_id) != str(q.decider_id):
            raise ToolError("`reply_comment_id` must be a comment by the person who decides.")
        answered_by = str(q.decider_id)
        answer_text = answer_text or extract_text(reply.comment_body)[:MAX_ANSWER_TEXT]
        where = where or "task comment"
    else:
        reply = None
    if not choice and not answer_text:
        raise ToolError("Give `choice`, `answer_text` or `reply_comment_id`.")
    if answered_by not in task_acl_user_ids(task.project_id, task.assignee_id, task.reporter_id):
        raise ToolError("`answered_by` must be someone who can open the task.")

    # Before anything is stored: the comment below makes the same check, and would come too late.
    said = f"{choice}\n\n{answer_text}\n\n{where}"
    content_filter.check_for_tool(partial(_wrap_blocknote, said, ctx), ctx.team_id)

    with transaction.atomic():
        changed = TaskQuestion.objects.filter(pk=q.pk, answered_at__isnull=True).update(
            answered_at=timezone.now(),
            answer_option=choice,
            answer_text=answer_text,
            answered_by_id=answered_by,
            answered_where=where,
            answer_via=recorded_via(),
            answer_recorded_by_id=ctx.user_id,
            answer_comment_id=reply.comment_id if reply else None,
        )
    if not changed:
        raise ToolError("Already answered a moment ago: read the task again.")
    posted = None
    if reply is None:
        what = choice or answer_text
        by_name = task_acl_names(answered_by)
        suffix = f" ({where})" if where else ""
        posted = add_comment(
            {
                "task_id": task.task_id,
                "body_text": (
                    f"**Answer** to comment #{q.comment_id} from {by_name}{suffix}: "
                    f"{what}" + (f"\n\n{answer_text}" if choice and answer_text else "")
                ),
            },
            ctx,
        )
    return {
        "task_id": task.task_id,
        "question_comment_id": q.comment_id,
        "answered": choice or answer_text,
        "answer_comment_id": reply.comment_id if reply else posted["comment_id"],
        "__summary__": f"Recorded the answer to question #{q.comment_id} on {task.display_id}.",
    }


def task_acl_names(user_id: str) -> str:
    from origin.models.common.user_models import CustomUser  # noqa: PLC0415

    name = CustomUser.objects.filter(id=user_id).values_list("username", flat=True).first()
    return name or "a member"


# --- reading --------------------------------------------------------------------------------


STATE_CLOSED_WITH_TASK = "closed_with_task"
_FINISHED = (CLOSED, REJECTED, DELETED)


def closed_task_ids(task_ids, team_id) -> set[int]:
    """Which of these tasks read as Closed, Rejected or Deleted, through their ancestors too (the
    `effective_status` rule of `get_task`): two queries for any number of tasks."""
    return {
        task_id
        for task_id, e in effective_statuses(set(task_ids), team_id).items()
        if e.status in _FINISHED
    }


def _row(
    q: TaskQuestion, ctx: ToolContext, project_id: int | None, closed: bool = False
) -> dict[str, Any]:
    from origin.views.public.mcp.via_privacy import via_for_viewer  # noqa: PLC0415

    out: dict[str, Any] = {
        "comment_id": q.comment_id,
        "question": wrap_workspace_content(q.question),
        "options": [wrap_workspace_content(o) for o in q.options],
        "decider_id": str(q.decider_id),
        "asked_by": str(q.asked_by_id) if q.asked_by_id else None,
        "asked_at": q.created_at.isoformat(),
        "status": ("answered" if q.answered_at else STATE_CLOSED_WITH_TASK if closed else "open"),
    }
    if q.recommendation:
        out["recommendation"] = wrap_workspace_content(q.recommendation)
    if q.due_date:
        out["due_date"] = q.due_date.isoformat()
    if q.ask_via:
        out["asked_via"] = via_for_viewer(q.ask_via, q.asked_by_id, ctx.user_id)
    if q.answered_at:
        out["answer"] = {
            "choice": q.answer_option or None,
            "text": wrap_workspace_content(q.answer_text) if q.answer_text else None,
            "by": str(q.answered_by_id) if q.answered_by_id else None,
            "where": q.answered_where or None,
            "at": q.answered_at.isoformat(),
            "via": via_for_viewer(q.answer_via, q.answer_recorded_by_id, ctx.user_id),
            "comment_id": q.answer_comment_id,
        }
        if took_recommendation(q):
            out["answer"]["took_recommendation"] = True
            if not q.answer_text:
                out["answer"]["note"] = TOOK_NOTE
    return out


def _live(qs):
    """Questions whose comment is still there."""
    return qs.filter(
        Exists(
            TaskComments.objects.filter(
                task_id=OuterRef("task_id"), comment_id=OuterRef("comment_id"), is_deleted=False
            )
        )
    )


def task_question_fields(task_id: int, ctx: ToolContext) -> dict[str, Any]:
    """Open questions and those answered in the last two weeks, for `get_task` (one query)."""
    since = timezone.now() - timedelta(days=RECENT_DAYS)
    rows = list(
        _live(TaskQuestion.objects.filter(task_id=task_id))
        .filter(Q(answered_at__isnull=True) | Q(answered_at__gte=since))
        .order_by("created_at")[: SHOWN_CAP + 1]
    )
    if not rows:
        return {}
    closed = (
        closed_task_ids([task_id], ctx.team_id) if any(not q.answered_at for q in rows) else set()
    )
    return {
        "questions": [_row(q, ctx, None, task_id in closed) for q in rows[:SHOWN_CAP]],
        **({"questions_capped": True} if len(rows) > SHOWN_CAP else {}),
    }


def with_task_questions(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    """`get_task` augment: one line in its chain; nothing while the switch is off."""
    task_id = payload.get("task_id")
    if not enabled() or not isinstance(task_id, int) or isinstance(task_id, bool):
        return payload
    return {**payload, **task_question_fields(task_id, ctx)}


TASK_READ_CAP = 200


def questions_on_task(
    task: TaskMaster, limit: int = TASK_READ_CAP
) -> tuple[list[TaskQuestion], bool]:
    """Every question on one task whose comment is still there, oldest first, with whether the task
    reads as closed (MIP-3352). For the task's comment list, so no time window: an answer given a
    month ago still shows as answered. The newest `limit` when there are more. The closed check
    (two queries) runs only when a question is still unanswered."""
    rows = list(
        _live(TaskQuestion.objects.filter(task_id=task.task_id))
        .select_related("decider", "asked_by", "answered_by")
        .order_by("-comment_id")[:limit]
    )
    rows.reverse()
    closed = (
        task.task_id in closed_task_ids([task.task_id], task.team_id)
        if any(not q.answered_at for q in rows)
        else False
    )
    return rows, closed


def _decider_qs(ctx: ToolContext):
    return _live(TaskQuestion.objects.filter(team_id=ctx.team_id, decider_id=ctx.user_id)).filter(
        readable_task_q(ctx, "task__")
    )


def open_for_decider(ctx: ToolContext, limit: int = OPEN_CAP) -> list[TaskQuestion]:
    """The caller's open questions on tasks they can read: due date first, then oldest. A question
    whose task reads as closed does not wait any more (MIP-3348): it is left out here and shows in
    `recently_answered_for_decider` as closed with the task."""
    from django.db.models import F  # noqa: PLC0415

    rows = list(
        _decider_qs(ctx)
        .filter(answered_at__isnull=True)
        .select_related("task__project", "asked_by")
        .order_by(F("due_date").asc(nulls_last=True), "created_at")[:OPEN_SCAN_CAP]
    )
    closed = closed_task_ids({q.task_id for q in rows}, ctx.team_id)
    return [q for q in rows if q.task_id not in closed][:limit]


def open_counts(decider_ids, team_id) -> dict[str, int]:
    """`{decider id: len(open_for_decider(...))}` for many people of one team, without the rows:
    one query, and `closed_task_ids`' two when there are any questions."""
    from django.db.models import F  # noqa: PLC0415

    tasks: dict[str, list[int]] = {}
    for decider_id, task_id in (
        _live(
            TaskQuestion.objects.filter(
                team_id=team_id, decider_id__in=list(decider_ids), answered_at__isnull=True
            )
        )
        .filter(task_readable_by_q(team_id, "decider_id", "task__"))
        .order_by(F("due_date").asc(nulls_last=True), "created_at")
        .values_list("decider_id", "task_id")
    ):
        held = tasks.setdefault(str(decider_id), [])
        if len(held) < OPEN_SCAN_CAP:
            held.append(task_id)
    if not tasks:
        return {}
    closed = closed_task_ids({t for held in tasks.values() for t in held}, team_id)
    return {
        decider: min(sum(t not in closed for t in held), OPEN_CAP)
        for decider, held in tasks.items()
    }


def closed_when(q: TaskQuestion) -> Any:
    """When a question closed with its task: the task's last change (the close is usually it)."""
    return q.task.ts_updated_at


def recently_answered_for_decider(ctx: ToolContext, limit: int = SHOWN_CAP) -> list[TaskQuestion]:
    """The caller's questions answered in the last two weeks, wherever they were answered (the
    app's Requests tab keeps them as a quiet line): newest answer first, tasks the caller can read.
    Unanswered questions whose task closed in the last two weeks come with them, newest first
    (`closed_with_task`; they have no answer, `closed_when` says when)."""
    since = timezone.now() - timedelta(days=RECENT_DAYS)
    answered = list(
        _decider_qs(ctx)
        .filter(answered_at__gte=since)
        .select_related("task__project", "asked_by", "answered_by")
        .order_by("-answered_at")[:limit]
    )
    unanswered = list(
        _decider_qs(ctx)
        .filter(answered_at__isnull=True, task__ts_updated_at__gte=since)
        .select_related("task__project", "asked_by")
        .order_by("-task__ts_updated_at")[:OPEN_SCAN_CAP]
    )
    closed = closed_task_ids({q.task_id for q in unanswered}, ctx.team_id)
    merged = answered + [q for q in unanswered if q.task_id in closed]
    merged.sort(key=lambda q: q.answered_at or closed_when(q), reverse=True)
    return merged[:limit]


def with_questions_for_you(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    """`list_my_waiting_comments` augment: open questions the caller decides, even when they have
    already replied or reacted (the answer is what closes a question)."""
    if not enabled():
        return payload
    rows = open_for_decider(ctx)
    if not rows:
        return payload
    return {
        **payload,
        "questions_for_you": [
            {
                "task": q.task.display_id,
                "url": app_links.task_url(q.task.project_id, q.task_id, q.comment_id),
                "asked_by": q.asked_by.username if q.asked_by else None,
                **_row(q, ctx, q.task.project_id),
            }
            for q in rows
        ],
    }
