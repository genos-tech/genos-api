"""Job `what_to_do_today` (MIP-1148): the member's day laid out from what is already saved.

It is the briefing (`services.briefing`) read as a list a person can act on: the same
sections, the same access rules, so "what should I do today" says the same thing in the
app, in Claude and in the morning report. No model unless the member keeps the AI sentences on (below), and nothing is written. It
does NOT move the member's "since your last briefing" marker (it asks for a fixed look-back
window, never `since_last`), so a scheduled report does not use up what their own Claude
would have told them.

## It does not repeat itself (MIP-1211, `services/report_memory.py`)

A task row whose state did not change since the member's last (opened) report of this job is held
back and counted ("4 unchanged since your last report"), unless a hard rule says it is worth
reporting every time (due within 2 days, in an active sprint with a due date, newly blocked,
newly overdue, changed by somebody else, one of the top tasks). The member's own answer ("On it",
"Not important") beats the rules until the task changes. Calendar, to-dos, "Waiting on you" and
"Changed" are never held back. With no memory (the first report, nothing opened) nothing is.

## The AI sentences (MIP-1210)

When a task in the report has comments or changes that explain its state, one plain sentence
about it goes in the item's `detail` ("Blocked: waiting for the vendor's reply, asked again on
7 Nov"). One batched model call per report, on the model the schedule's effort level names,
cached per task until the task changes, at most `report_ai.sentences.MAX_SENTENCES` of them, and
only for tasks the member can open. The parameter `ai_sentences` turns it on: it is OFF unless
the member opts in per schedule (MIP-1969), because it is the paid part of a report and spends
the owner's AI credits (the cost is on the item and the item has its one-click off). A run that could not or need not ask the model
(switch off, nothing worth asking, the model unreachable from the process that runs the tick, all
cached) is the plain report, filed with no cost block, and never fails.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.utils import timezone

from origin.search_engine.agent.tools.base import ToolContext
from origin.services import briefing, report_ai, report_memory, report_words
from origin.services.report_words import Words
from origin.services.schedule_jobs import (
    AI_EFFORT_KEY,
    Job,
    Report,
    ReportSection,
    register_job,
)
from origin.services.schedule_jobs.report_kit import (
    Links,
    ai_sentences_on,
    arrange,
    by_words,
    clip,
    dedupe_tasks,
    event_words,
    in_order,
    item,
    more,
    plain,
)

DEFAULT_CHANGED_HOURS = 24
# The AI part's effort when the schedule names none: the cheapest rung (the sentence is a short
# fact read off a few comments, the "flash-lite class" the task asked for). A job declares its own
# default; this one is `low` until a real-call comparison says the next rung is worth its price.
EFFORT_DEFAULT = "low"


# What each section is, for the card (MIP-1208): its heading is the words of `h_<key>`
# (`report_words`), in the owner's language.

# Sections whose order is the content: not grouped by project.
_KEEP_ORDER = ("start_with",)

# A task is listed once (MIP-1417): the first of these sections that holds it keeps the row. The
# briefing's sections overlap (an overdue task that someone commented on is in "Start with",
# "Overdue" and "Changed"), and a report that lists it three times reads three times as long.
_ONE_LINE_PER_TASK = (
    "start_with",
    "overdue",
    "due_today",
    "waiting_on_you",
    "changed",
    "waiting_on_others",
    "gone_quiet",
)

# What the briefing says about why it ranks a task, minus what the row's own marks already show
# (the days late, the due date and the priority are chips on the card): saying them again under the
# row is noise.
_SHOWN_AS_CHIPS = ("overdue by ", "due today", "due tomorrow", "priority ")
_CHIP_CODES = ("overdue", "due_today", "due_tomorrow", "priority")


def _extra_reasons(words: Words, row: dict[str, Any]) -> list[str]:
    reasons = row.get("reasons") or []
    if words.english:
        return [r for r in reasons if not r.startswith(_SHOWN_AS_CHIPS)]
    codes = row.get("reason_codes") or []
    return [_reason_words(words, c) for c in codes if c["code"] not in _CHIP_CODES]


def _reason_words(words: Words, code: dict[str, Any]) -> str:
    """One of the briefing's `reason_codes` in words."""
    kind = code["code"]
    if kind == "people":
        return words("r_people", n=code["count"])
    if kind == "activity":
        parts = [words(f"r_{key}", n=code[key]) for key in ("comments", "changes") if code.get(key)]
        since = datetime.fromisoformat(code["since"]).astimezone(code["zone"])
        return words(
            "r_activity", parts=words("r_and").join(parts), time=since.strftime("%m-%d %H:%M")
        )
    if kind == "importance":
        parts = [
            words(key, n=code[field])
            for field, key in (
                ("others", "r_from_others"),
                ("mine", "r_mine"),
                ("chat", "r_chat"),
                ("notes", "r_notes"),
                ("prs", "r_prs"),
            )
            if code.get(field)
        ]
        parts.append(words("r_days", n=code["days"]))
        if code.get("trend"):
            parts.append(words(f"r_{code['trend']}"))
        return words("list_join").join(parts)
    return words(f"r_{kind}") if words.has(f"r_{kind}") else str(kind)


def _task_text(words: Words, row: dict[str, Any]) -> str:
    text = (
        f"{row.get('display_id') or words('task_word')} · "
        f"{plain(row.get('title')) or words('untitled')}"
    )
    details = []
    days = row.get("days_until_due")
    if isinstance(days, int):
        if days < 0:
            details.append(words("days_late", n=-days))
        elif days == 0:
            details.append(words("r_due_today"))
        else:
            details.append(words("due_in", n=days))
    if row.get("priority"):
        details.append(str(words.value("priority", row["priority"])))
    if row.get("status"):
        details.append(str(words.value("status", row["status"])))
    return f"{text} ({words('list_join').join(details)})" if details else text


def _clock(value: Any, zone: ZoneInfo) -> str:
    try:
        return (
            datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            .astimezone(zone)
            .strftime("%H:%M")
        )
    except ValueError:
        return ""


def _calendar_items(words: Words, calendar: dict[str, Any], zone: ZoneInfo) -> list[dict[str, Any]]:
    out = []
    for event in calendar.get("events") or []:
        title = plain(event.get("summary")) or words("busy")
        when = words("all_day") if event.get("all_day") else _clock(event.get("start"), zone)
        link = event.get("html_link")
        out.append(
            item(
                f"{when} · {title}" if when else title,
                link if isinstance(link, str) and link.startswith("https://") else None,
                "event",
            )
        )
    return out


def _mention_item(words: Words, entry: dict[str, Any], links: Links) -> dict[str, Any]:
    who = plain(entry.get("from")) or words("someone")
    snippet = plain(entry.get("text"))
    source = entry.get("source")

    def quoted(line: str) -> str:
        return words("with_quote", line=line, text=snippet) if snippet else line

    if source == "chat":
        where = plain(entry.get("chat_title")) or words("a_chat")
        link = links.chat(entry.get("chat_type"), entry.get("chat_id"), entry.get("thread_id"))
    elif source in ("task", "task_comment"):
        where = f"{entry.get('display_id') or words('a_task')} {plain(entry.get('title'))}".strip()
        return links.task_item(
            quoted(words("mentioned_in", who=who, where=where)),
            entry.get("task_id"),
            quoted(words("mentioned", who=who)),
        )
    elif source == "note":
        where = plain(entry.get("title")) or words("a_note")
        link = links.note(entry.get("note_type"), entry.get("note_id"))
    else:
        where, link = "Genos", None
    return item(quoted(words("mentioned_in", who=who, where=where)), link, "mention")


def _changed_item(words: Words, row: dict[str, Any], links: Links) -> dict[str, Any]:
    kind = row.get("type")
    title = plain(row.get("title")) or words("untitled")
    if kind == "task":
        label, link = f"{row.get('display_id') or words('task_word')} · {title}", None
    elif kind == "note":
        label = words("change_note", title=title)
        link = links.note(row.get("note_type"), row.get("note_id"))
    else:
        label = words("change_thread", title=title)
        link = links.chat(row.get("chat_type"), row.get("chat_id"), row.get("thread_id"))
    events = row.get("events") or []
    latest = events[-1] if events else {}
    said = by_words(words, event_words(words, latest), plain(latest.get("by")) or "someone")
    if (row.get("events_total") or 0) > 1:
        said = words("more_times", said=said, n=row["events_total"] - 1)
    text = f"{label}: {said}"
    if kind == "task":
        return links.task_item(text, row.get("task_id"), said)
    return item(text, link, "note" if kind == "note" else "chat")


def _request_text(words: Words, request: dict[str, Any]) -> str:
    kind = request.get("type")
    named = f"req_{kind}"
    if not kind:
        kind = words("request")
    elif not words.english and words.has(named):
        kind = words(named)
    text = words("request_from", kind=kind, who=plain(request.get("from")) or words("someone"))
    if request.get("text"):
        return words("with_quote", line=text, text=plain(request.get("text")))
    return text


def run(ctx: ToolContext, params: dict[str, Any]) -> Report:
    now = timezone.now()
    hours = int(params.get("changed_hours", DEFAULT_CHANGED_HOURS))
    words = report_words.owner(ctx.user_id)
    data = briefing.build_briefing(
        ctx,
        since=(now - timedelta(hours=hours)).isoformat(),
        project_id=params.get("project_id"),
        now=now,
        structured=not words.english,
    )
    zone = ZoneInfo(data["window"]["time_zone"])
    agenda, waiting, others = data["agenda"], data["waiting_on_me"], data["waiting_on_others"]
    changed = data["changed_for_me"]

    links = Links(ctx)
    waiting_on_notes = [m for m in waiting["mentions"] if m.get("source") == "note"]
    links.preload(
        tasks=[
            *(t["task_id"] for t in data["suggested_next"]),
            *(t["task_id"] for t in agenda["overdue"]),
            *(t["task_id"] for t in agenda["due_today"]),
            *(t["task_id"] for t in data["stale_mine"]),
            *(t["task_id"] for t in others["blocked_tasks"]),
            *(t["task_id"] for t in others["delegated"]),
            *(c["task_id"] for c in changed["items"] if c["type"] == "task"),
            *(m.get("task_id") for m in waiting["mentions"]),
        ],
        task_notes=[
            *(m["note_id"] for m in waiting_on_notes if m.get("note_type") == "task"),
            *(c["note_id"] for c in changed["items"] if c.get("note_type") == "task"),
        ],
    )

    today = date.fromisoformat(agenda["local_date"])

    # Which task rows are worth listing again (MIP-1211): decided once per task, before any row
    # is built, so a held-back task is in no section.
    verdict = report_memory.judge(
        ctx,
        "what_to_do_today",
        [
            *(t["task_id"] for t in data["suggested_next"]),
            *(t["task_id"] for t in agenda["overdue"]),
            *(t["task_id"] for t in agenda["due_today"]),
            *(t["task_id"] for t in others["blocked_tasks"]),
            *(t["task_id"] for t in others["delegated"]),
            *(t["task_id"] for t in data["stale_mine"]),
        ],
        links.facts,
        today=today,
        now=now,
        start_with={t["task_id"] for t in data["suggested_next"]},
        changed={c["task_id"] for c in changed["items"] if c["type"] == "task"},
    )
    links.why = verdict.why
    links.can_answer = verdict.can_answer

    def kept(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [r for r in rows if r["task_id"] not in verdict.held]

    def held_in(rows: list[dict[str, Any]]) -> int:
        return len(rows) - len(kept(rows))

    def tasks(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [links.task_item(_task_text(words, r), r["task_id"]) for r in kept(rows)]

    # One sentence of context for the tasks the report lists, in the order the report values them.
    ai = report_ai.Sentences()
    if ai_sentences_on(params):
        ai = report_ai.sentences_for(
            ctx,
            [
                t for t in _listed_task_ids(data) if t not in verdict.held
            ],  # held rows cost no tokens
            effort=params.get(AI_EFFORT_KEY),
            default_effort=EFFORT_DEFAULT,
            now=now,
            today_iso=agenda["local_date"],
        )
        links.ai_sentences = dict(ai.by_task)

    sections: list[ReportSection] = []

    def add(
        key: str,
        items: list[dict[str, Any]],
        total: int | None = None,
        noun: str = "",
        **heading: object,
    ) -> None:
        if not items:
            return
        # Tasks grouped by project and sorted inside each group (MIP-1207); anything else keeps
        # its order. "Start with" keeps the briefing's rank order instead (MIP-1236): the
        # ranking is the point of that section. The "and N more" line is added after, so it
        # stays last.
        shown = (in_order if key in _KEEP_ORDER else arrange)(list(items), today)
        if total is not None and total > len(shown):
            shown.append(more(total - len(shown), noun, words))
        name = "h_changed_hours" if key == "changed" else f"h_{key}"
        sections.append({"heading": words(name, **heading), "items": shown, "key": key})

    zoned = [
        {**t, "reason_codes": [{**c, "zone": zone} for c in t.get("reason_codes") or []]}
        for t in data["suggested_next"]
    ]
    start = [
        links.task_item(
            f"{_task_text(words, t)}: {'; '.join(extra)}" if extra else _task_text(words, t),
            t["task_id"],
            "; ".join(extra),
        )
        for t in kept(zoned)
        for extra in [_extra_reasons(words, t)]
    ]
    add("start_with", start)
    add(
        "overdue",
        tasks(agenda["overdue"]),
        agenda["overdue_count"] - held_in(agenda["overdue"]),
        "overdue tasks",
    )
    add(
        "due_today",
        tasks(agenda["due_today"]),
        agenda["due_today_count"] - held_in(agenda["due_today"]),
        "tasks due today",
    )

    todo_date = agenda["local_date"]
    add(
        "todos_today",
        [
            item(
                plain(t.get("title")) or words("untitled"),
                links.todo(todo_date, t.get("item_id")),
                "todo",
            )
            for t in agenda["todos_today"]
            if not t.get("is_completed")
        ],
    )
    add(
        "todos_earlier",
        [
            item(
                words(
                    "from_date",
                    text=plain(t.get("title")) or words("untitled"),
                    date=t.get("local_date"),
                ),
                links.todo(t.get("local_date"), t.get("item_id")),
                "todo",
            )
            for t in agenda["todos_unfinished_earlier"]
        ],
    )
    calendar = agenda["calendar"]
    notice: ReportSection | None = None
    if calendar.get("events") is None and calendar.get("note"):
        # A member who never connected Google has nothing to be told every morning (the briefing's
        # sentence is written for an AI client: "Direct them to Settings"). A calendar that
        # SHOULD be there and could not be read is not "no meetings", and the member must know:
        # one short line in plain words, never the tool's own message.
        note = str(calendar["note"])
        if "is not connected" not in note:
            # Connected but Calendar access was never granted is a state the member can fix, so
            # the line says where; anything else is "could not be read".
            line = words(
                "cal_no_access" if "access hasn't been granted" in note else "cal_unreadable"
            )
            add("calendar", [item(line)])
            notice = sections[-1]
    else:
        add("calendar", _calendar_items(words, calendar, zone))

    requests = [
        item(
            _request_text(words, r),
            kind="request",
        )
        for r in waiting["requests"]
    ]
    waiting_items = requests + [_mention_item(words, m, links) for m in waiting["mentions"]]
    # The briefing lists at most MAX_LIST of each and does not count the rest, so a full
    # list may be a partial one: say so instead of letting the overflow go unseen.
    waiting_capped = (
        len(waiting["requests"]) >= briefing.MAX_LIST
        or len(waiting["mentions"]) >= briefing.MAX_LIST
    )
    if waiting_capped:
        waiting_items.append(item(words("there_may_be_more")))
    add("waiting_on_you", waiting_items)

    add(
        "changed",
        [_changed_item(words, c, links) for c in changed["items"]],
        changed["total"],
        "changed items",
        n=hours,
    )

    def waiting_for(row: dict[str, Any]) -> str:
        names = words("list_join").join(
            f"{e['display_id']} ({plain(e.get('assignee')) or words('nobody_yet')})"
            for e in row.get("waiting_for") or []
        )
        return words("waiting_for", names=names)

    blocked = [
        links.task_item(
            f"{t.get('display_id')} · {plain(t.get('title'))}: {waiting_for(t)}",
            t["task_id"],
            waiting_for(t),
        )
        for t in kept(others["blocked_tasks"])
    ]

    # Tasks the member made and handed to someone else (MIP-1538): the briefing's `delegated`,
    # capped at `MAX_LIST` and counted past it. The two never overlap: a blocked task is one the
    # member holds, a handed-over one is held by somebody else.
    def with_person(row: dict[str, Any]) -> str:
        return words("with_person", name=plain(row.get("assignee")) or words("someone"))

    handed_over = [
        links.task_item(
            f"{t.get('display_id')} · {plain(t.get('title'))}: {with_person(t)}"
            + (f" ({words.value('status', t['status'])})" if t.get("status") else ""),
            t["task_id"],
            with_person(t),
        )
        for t in kept(others["delegated"])
    ]
    # `delegated_total` is the briefing's own count (a floor past its pool); what is not shown is
    # what it counted beyond the rows it listed, less the ones held back as unchanged.
    unlisted = max(0, others["delegated_total"] - len(others["delegated"]))
    add(
        "waiting_on_others",
        blocked + handed_over,
        len(blocked) + len(handed_over) + unlisted,
        "handed-over tasks",
    )
    add(
        "gone_quiet",
        [
            links.task_item(
                f"{_task_text(words, t)}: {words('untouched', n=t['days_idle'])}",
                t["task_id"],
                words("untouched", n=t["days_idle"]),
            )
            for t in kept(data["stale_mine"])
        ],
    )

    waiting_n = len(waiting["requests"]) + len(waiting["mentions"])
    said = [
        words(key, n=f"{n}+" if key == "n_waiting" and waiting_capped else n)
        for n, key in (
            (agenda["overdue_count"], "n_overdue"),
            (agenda["due_today_count"], "n_due_today"),
            (waiting_n, "n_waiting"),
        )
        if n
    ]
    summary = words("list_join").join(said) + words("full_stop") if said else words("nothing_due")
    if verdict.same:
        summary += f" {words('unchanged', n=verdict.same)}"
    if verdict.quieted:
        summary += f" {words('quieted', n=verdict.quieted)}"
    if ai_sentences_on(params) and ai.skipped == report_ai.llm.SKIP_NO_CREDITS:
        summary += f" {words('notes_left_credits')}"
    if ai_sentences_on(params) and ai.skipped == report_ai.llm.SKIP_MONTHLY_LIMIT:
        summary += f" {words('notes_left_limit')}"
    sections = dedupe_tasks(sections, _ONE_LINE_PER_TASK)
    # A headline chip is named by the section it counts (the card reads the name off the section's
    # heading). When every task of a section is already listed under "Start with", the section is
    # gone and its chip would be a bare number, so it goes too: the summary line still says it.
    listed = {s.get("key") for s in sections}
    report: Report = {
        "title": words("today_title", date=agenda["local_date"]),
        "summary": clip(summary),
        "sections": sections,
        # Nothing to act on: no section, or only the line saying the calendar could not be read.
        "quiet": all(s is notice for s in sections),
        "stats": [
            {"key": key, "count": n}
            for key, n in (
                ("overdue", agenda["overdue_count"]),
                ("due_today", agenda["due_today_count"]),
                ("waiting_on_you", len(waiting["requests"]) + len(waiting["mentions"])),
                (
                    "waiting_on_others",
                    len(others["blocked_tasks"]) + others["delegated_total"],
                ),
                ("gone_quiet", len(data["stale_mine"])),
                (report_memory.STAT_STILL_SAME, verdict.same),
                (report_memory.STAT_QUIETED, verdict.quieted),
            )
            if n
            and (
                key in (report_memory.STAT_STILL_SAME, report_memory.STAT_QUIETED) or key in listed
            )
        ],
        "seen": verdict.seen,
    }
    if ai_sentences_on(params):
        if ai.request_id:
            report["ai_request_id"] = ai.request_id
        else:
            report["ai_skipped"] = ai.skipped or "cached"
    return report


def _listed_task_ids(data: dict[str, Any]) -> list[int]:
    """The tasks the report lists, most important first and each once: what to start with,
    overdue, due today, waiting on you, changed, waiting on others, gone quiet."""
    agenda, waiting, others = data["agenda"], data["waiting_on_me"], data["waiting_on_others"]
    ordered = [
        *(t["task_id"] for t in data["suggested_next"]),
        *(t["task_id"] for t in agenda["overdue"]),
        *(t["task_id"] for t in agenda["due_today"]),
        *(
            m.get("task_id")
            for m in waiting["mentions"]
            if m.get("source") in ("task", "task_comment")
        ),
        *(c["task_id"] for c in data["changed_for_me"]["items"] if c["type"] == "task"),
        *(t["task_id"] for t in others["blocked_tasks"]),
        *(t["task_id"] for t in data["stale_mine"]),
    ]
    return list(dict.fromkeys(int(t) for t in ordered if t is not None))


register_job(
    Job(
        key="what_to_do_today",
        title="What to do today",
        description=(
            "Your day from what is already in Genos: what to start with, what is overdue or "
            "due today, your to-dos and calendar, what waits on you, what changed lately, "
            "and what has gone quiet."
        ),
        run=run,
        params_schema={
            "properties": {
                "changed_hours": {"type": "integer", "minimum": 1, "maximum": 168},
                "project_id": {"type": "integer", "minimum": 1},
                "ai_sentences": {
                    "type": "boolean",
                    "description": (
                        "One short AI-written sentence under a task when its comments or "
                        "history explain its state. Off by default (it spends the owner's AI "
                        "credits); true turns it on, and the plain report has no AI usage."
                    ),
                },
            }
        },
        uses_ai=True,
        ai_when=ai_sentences_on,
        effort_default=EFFORT_DEFAULT,
    )
)
