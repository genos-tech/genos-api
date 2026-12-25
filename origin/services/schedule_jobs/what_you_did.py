"""Job `what_you_did` (MIP-1148): the member's day looking back, from what is already saved.

The briefing's "what you did" (MIP-1145) as a report: tasks they changed and commented on,
notes they edited, to-dos they finished, messages sent counted per chat (never read), and
the PRs on their tasks. Nothing is asked of the member and nothing is written: a day with
nothing saved says so, it is not filled in. No model, no cost.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from django.utils import timezone

from origin.search_engine.agent.tools.base import ToolContext
from origin.services import briefing, report_words
from origin.services.report_words import Words
from origin.services.schedule_jobs import Job, Report, ReportSection, register_job
from origin.services.schedule_jobs.report_kit import (
    Links,
    arrange,
    clip,
    dedupe_tasks,
    event_words,
    item,
    plain,
)
from origin.services.user_time import zone_for_user_id

# A report has more room than the briefing, which is sized for a model's context.
MAX_ITEMS = 15
MAX_EVENTS = 4


def _events_text(words: Words, events: list[dict[str, Any]], total: int) -> str:
    parts = []
    for e in events:
        said = event_words(words, e)
        by = e.get("by") if e.get("automated") else None
        if by == "system":
            by = words("system")
        parts.append(f"{e.get('at', '')} {said}{f' ({by})' if by else ''}".strip())
    text = "; ".join(parts)
    if total > len(events):
        return words("and_earlier", text=text, n=total - len(events))
    return text


def _looked_item(words: Words, entry: dict[str, Any], links: Links):
    """One line: what the member's AI app opened or changed, and which app, with a link."""
    kind = entry["type"]
    title = plain(entry["title"]) or (
        words("untitled_note") if kind == "note" else words("untitled_cap")
    )
    app = plain(entry["app"])
    app_text = words("your_ai_app") if app == "api_key" else app
    said = "looked_changed" if entry["kind"] == "changed" else "looked_opened"
    if kind == "task":
        return links.task_item(
            words(said, title=f"{entry['display_id']} · {title}", app=app_text, at=entry["at"]),
            entry["task_id"],
        )
    if kind == "note":
        link = links.note(entry["note_type"], entry["note_id"])
    elif kind == "milestone":
        link = links.milestone(entry["project_id"], entry["milestone_id"])
    else:
        link = links.project(entry["project_id"])
    return item(
        words(said, title=title, app=app_text, at=entry["at"]),
        link,
        kind if kind in ("note", "milestone", "project") else None,
    )


def run(ctx: ToolContext, params: dict[str, Any]) -> Report:
    day = params.get("day", "today")
    zone = zone_for_user_id(ctx.user_id)
    words = report_words.owner(ctx.user_id)
    did = briefing.did_on_day(
        ctx,
        day,
        timezone.now(),
        zone,
        MAX_ITEMS,
        MAX_EVENTS,
        briefing.DID_LOOKED,
        structured=not words.english,
    )
    looked = did.get("looked_at", [])

    today = date.fromisoformat(did["local_date"])
    links = Links(ctx)
    shown = did["items"] + looked
    links.preload(
        tasks=[i["task_id"] for i in shown if i["type"] == "task"],
        task_notes=[
            i["note_id"] for i in shown if i["type"] == "note" and i["note_type"] == "task"
        ],
    )
    sections: list[ReportSection] = []
    tasks = [i for i in did["items"] if i["type"] == "task"]
    if tasks:
        sections.append(
            {
                "heading": words("h_tasks"),
                "key": "tasks",
                "items": arrange(
                    [
                        links.task_item(
                            f"{t['display_id']} · {plain(t['title'])}: "
                            f"{_events_text(words, t['events'], t['events_total'])}",
                            t["task_id"],
                            _events_text(words, t["events"], t["events_total"]),
                        )
                        for t in tasks
                    ],
                    today,
                ),
            }
        )
    notes = [i for i in did["items"] if i["type"] == "note"]
    if notes:
        sections.append(
            {
                "heading": words("h_notes"),
                "key": "notes",
                "items": [
                    item(
                        f"{plain(n['title']) or words('untitled_note')}: "
                        f"{_events_text(words, n['events'], n['events_total'])}",
                        links.note(n["note_type"], n["note_id"]),
                        "note",
                    )
                    for n in notes
                ],
            }
        )
    if did["todos_done"]:
        sections.append(
            {
                "heading": words("h_todos_done"),
                "key": "todos_done",
                "items": [
                    item(
                        plain(t["title"]) or words("untitled"),
                        links.todo(did["local_date"], t["item_id"]),
                        "todo",
                    )
                    for t in did["todos_done"]
                ],
            }
        )
    if did["chats"]:
        sections.append(
            {
                "heading": words("h_messages"),
                "key": "messages",
                "items": [
                    item(
                        words(
                            "chat_messages",
                            title=plain(c["title"]) or words("a_chat"),
                            n=c["messages"],
                        ),
                        links.chat(c["chat_type"], c["chat_id"]),
                        "chat",
                    )
                    for c in did["chats"]
                ],
            }
        )

    if looked:
        sections.append(
            {
                "heading": words("h_looked_at"),
                "key": "looked_at",
                "items": arrange([_looked_item(words, i, links) for i in looked], today),
            }
        )

    # A task the member changed and also opened with their AI app is one line, in "Tasks" (MIP-1417).
    sections = dedupe_tasks(sections, ("tasks",))
    # What is counted is what is listed: the AI app's rows that are left after that.
    looked_n = sum(len(s["items"]) for s in sections if s.get("key") == "looked_at")
    totals = did["totals"]
    facts = [
        (totals["items"], "f_items"),
        (totals["comments"], "f_comments"),
        (totals["todos_done"], "f_todos_done"),
        (totals["messages"], "f_messages"),
        (looked_n, "f_looked"),
    ]
    said = [words(key, n=n) for n, key in facts if n]
    day_word = words(f"day_{day}")
    summary = (
        words("facts_summary", facts=words("list_join").join(said))
        if said
        else words("did_nothing", day=day_word)
    )
    return {
        "title": words("did_title", day=day_word, date=did["local_date"]),
        "summary": clip(summary),
        "sections": sections,
        "quiet": not sections,
        "stats": [
            {"key": key, "count": n}
            for key, n in (
                ("items", totals["items"]),
                ("comments", totals["comments"]),
                ("todos_done", totals["todos_done"]),
                ("messages", totals["messages"]),
                ("looked_at", looked_n),
            )
            if n
        ],
    }


register_job(
    Job(
        key="what_you_did",
        title="What you did",
        description=(
            "What you did today or yesterday, from what Genos already saved: tasks you "
            "changed and commented on, notes you edited, to-dos you finished, and how many "
            "messages you sent in which chats. Nothing to type in."
        ),
        run=run,
        params_schema={"properties": {"day": {"type": "string", "enum": ["today", "yesterday"]}}},
    )
)
