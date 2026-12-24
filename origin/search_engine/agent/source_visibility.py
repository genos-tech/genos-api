"""Decide the shareable audience of a collected Spotlight answer.

A completed `AgentRun` becomes a `spotlight_answer` chunk stored visible to
exactly the INTERSECTION of its sources' ACLs — the set of users who could
have seen *all* of the answer's evidence. That set may be just the asker
(personal todos, single-member projects): the answer then resurfaces only in
the asker's own typeahead.

This is the "Source-audience" privacy rule:
  * Leak-proof: a viewer never sees an answer derived from content they can't
    access (the answer body itself can quote a source, not just the chips).
  * Fail-closed: a source we can't classify (or whose row is gone, or soft
    deleted, or in a deleted project) drops the whole run rather than risk
    over-sharing.
  * Current: every audience is read from the rows as they are now, so the same
    rule answers at collection time and when the answer is shown.
  * Mentions count (MIP-980): an @/# mention puts the object's title in the
    prompt, so `audit_run` audits the run's persisted mentions like sources.
  * Every tool is listed (MIP-3080): the audience is computed from sources, so a
    run is collected only if each tool it called is covered by its sources or
    returns nothing private. An unlisted tool withholds the run, and so does a
    failed call (its error text can name things no source covers). Each call of
    a source-covered tool must also have added a source of its own.
  * Anonymous: collected answers carry no asker identity — teammates inside
    the audience see the question + answer, never who asked.

It reuses the membership helpers in `agent/acl.py` — the same rules the
chunkers use to populate `acl_user_ids` at index time — so the audience of a
collected answer is always a subset of every source's own audience.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from django.db.models import Q

from origin.models.chat.unified_models import Channel, Message
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine.agent.acl import (
    chat_acl_user_ids,
    chat_note_acl_user_ids,
    personal_note_acl_user_ids,
    task_acl_user_ids,
    task_note_acl_user_ids,
)
from origin.search_engine.chunkers.base import (
    CHAT_TYPE_LABEL,
    CHAT_TYPE_PM,
    NOTE_TYPE_CHAT,
    NOTE_TYPE_PERSONAL,
    NOTE_TYPE_TASK,
)
from origin.services.live_projects import live_project_ids
from origin.services.slack_import import BANNER_PREFIX
from origin.services.undelivered import differs_by_reader_q

# Minimum audience for a collected answer. The asker is always inside the
# intersection (the agent only ever retrieves content the asker is allowed to
# see), so `1` means "at least the asker themselves": an audience-of-one
# answer is still collected and resurfaces in the asker's OWN typeahead as a
# "Previous answer" — valuable in solo/small-team workspaces where almost no
# source set is visible to a second person. (Was 2 — "shared or nothing" —
# which collected ~nothing in single-member projects; relaxed 2026-07-18.)
# The per-user `conversation` lane remains the agent-side memory; this lane
# is the search-side one.
_MIN_SHARE_AUDIENCE = 1

# Every tool the app can run is in exactly one of the three sets below; a test
# fails until a new one is added. A name in neither of the first two (an unknown
# one included) keeps the run out of the team lane.

# Everything private in the result belongs to an object the tool emits a source
# for (`controller._sources_from_tool_result`), so the audience covers it. Add a
# tool only after checking that for every field and row of its result.
SOURCE_COVERED_TOOLS = frozenset(
    {
        "search_knowledge_base",
        "fetch_task",
        "fetch_chat_thread",
        "fetch_note",
        "list_tasks",
        "get_stale_tasks",
        "list_projects",
        "list_my_chats",
        "list_today_todos",
        "list_uncompleted_todos",
    }
)
# The result holds nothing private, so it narrows no audience.
PUBLIC_RESULT_TOOLS = frozenset({"search_web", "get_genos_help"})
# Everything else: no source, a source for only part of the result, not checked
# yet, or a write.
UNSHARED_TOOLS = frozenset(
    {
        # reads
        "search_past_conversations",
        "list_note_folders",
        "list_note_access",
        "fetch_note_history",
        "get_team_members",
        "get_current_user",
        "get_project_summary",
        "list_project_members",
        "list_channel_members",
        "list_project_tags",
        "get_task_throughput_stats",
        "get_top_task_closers",
        "get_project_activity_ranking",
        "get_workload_distribution",
        "get_team_task_summary",
        "list_milestones",
        "get_milestone_summary",
        "get_milestone_assignee_counts",
        "list_sprints",
        "get_sprint_summary",
        "get_task_blockers",
        "get_task_history",
        "list_task_dependencies",
        "find_task_by_delivery",
        "fetch_pr",
        "list_pr_comments",
        "list_pr_files",
        "list_pr_reviews",
        "list_pr_commits",
        "list_calendars",
        "list_calendar_events",
        "get_calendar_event",
        "get_timeline",
        "get_my_task_summary",
        "get_my_focus_tasks",
        "get_my_schedule",
        "list_my_milestones",
        "list_my_inbox",
        "list_my_mentions",
        "list_my_unread",
        "list_my_waiting_comments",
        "get_my_blockers",
        "get_my_throughput",
        # writes
        "create_task",
        "update_task",
        "assign_task",
        "create_task_plan",
        "update_tasks_bulk",
        "update_task_dependencies",
        "add_comment",
        "update_comment",
        "delete_comment",
        "restore_task_body",
        "add_task_delivery",
        "remove_task_delivery",
        "delete_task_attachment",
        "create_note",
        "update_note",
        "edit_note_block",
        "comment_on_note",
        "delete_note",
        "delete_note_folder",
        "manage_note_folder",
        "manage_note_sharing",
        "favorite_note",
        "restore_note_version",
        "create_todo_item",
        "update_todo_item",
        "delete_todo_item",
        "create_calendar_event",
        "update_calendar_event",
        "delete_calendar_event",
        "manage_milestone",
        "delete_milestone",
        "manage_sprint",
        "delete_sprint",
        "manage_project",
        "manage_project_members",
        "manage_project_labels",
        "add_project_tag",
        "approve_join_request",
        "decline_join_request",
        "delete_project",
        "send_chat_message",
        "edit_chat_message",
        "delete_chat_message",
    }
)
# A step with no tool name is a model turn that only wrote text.
SHAREABLE_STEP_NAMES = SOURCE_COVERED_TOOLS | PUBLIC_RESULT_TOOLS | {""}


_CHAT_CODE_BY_LABEL = {label: code for code, label in CHAT_TYPE_LABEL.items()}
_NOTE_CODE_BY_LABEL = {
    "personal": NOTE_TYPE_PERSONAL,
    "task": NOTE_TYPE_TASK,
    "chat": NOTE_TYPE_CHAT,
}


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _in_deleted_project(project_id) -> bool:
    """Everything under a soft-deleted project is as gone as the project (MIP-1621)."""
    pid = _int_or_none(project_id)
    return pid is not None and not live_project_ids([pid])


def _in_deleted_project_chat(chat_type_code: int, channel_id) -> bool:
    """`_in_deleted_project` for a project chat. `channel_id` is a known channel of that kind."""
    if chat_type_code != CHAT_TYPE_PM or not channel_id:
        return False
    return Channel.objects.filter(id=channel_id, project__is_deleted=True).exists()


def _project_member_ids(project_id: int) -> Optional[set[str]]:
    if _in_deleted_project(project_id):
        return None
    return {
        str(uid)
        for uid in ProjectMembers.objects.filter(project_id=project_id).values_list(
            "attendee_id", flat=True
        )
        if uid
    }


def _task_audience(task_id: int) -> Optional[set[str]]:
    row = (
        TaskMaster.objects.filter(task_id=task_id)
        .values("project_id", "assignee_id", "reporter_id", "is_deleted")
        .first()
    )
    if row is None or row["is_deleted"] or _in_deleted_project(row["project_id"]):
        return None
    return task_acl_user_ids(row["project_id"], row["assignee_id"], row["reporter_id"])


def source_acl_user_ids(
    source: dict[str, Any], asker_id: Optional[str] = None
) -> Optional[set[str]]:
    """Users allowed to read one reconstructed source, or `None` if we can't
    resolve it (the caller fails closed on `None`).

    Mirrors the per-entity ACL the chunkers store. chat / task / milestone /
    project / note sources resolve from their rows; `todo` resolves to exactly
    the asker (todos are personal, and the agent only reads the asker's own —
    so a todo-citing answer is collectible but visible only to its asker).
    The per-user `conversation` memory lane and anything unrecognised return
    `None` so the answer they helped build is never shared.
    """
    etype = source.get("entity_type")

    if etype == "todo":
        # No owner rides on the reconstructed source; the agent's todo tools
        # only ever read the asker's own items, so the audience is the asker.
        return {asker_id} if asker_id else None

    if etype == "milestone":
        # Milestones are project-scoped. Their index ACL is project members +
        # assignees + reporter; resolving members-only here keeps the answer's
        # audience a SUBSET of the milestone chunk's own audience (never
        # over-shares). The project is the one the milestone is in NOW. A source
        # without a milestone id falls back to its project, then to the backing
        # task's ACL.
        pid = _int_or_none(source.get("project_id"))
        mid = _int_or_none(str(source.get("entity_id") or "").removeprefix("milestone:"))
        if mid is not None:
            row = (
                MilestoneMaster.objects.filter(milestone_id=mid)
                .values("project_id", "is_deleted")
                .first()
            )
            if row is None or row["is_deleted"]:
                return None
            pid = row["project_id"]
        if pid is not None:
            return _project_member_ids(pid)
        tid = _int_or_none(source.get("task_id"))
        return None if tid is None else _task_audience(tid)

    if etype == "chat":
        code = _CHAT_CODE_BY_LABEL.get(source.get("chat_type"))
        chat_id = source.get("chat_id")
        if code is None or not chat_id:
            return None
        members = chat_acl_user_ids(code, chat_id)
        # `members` first: it answers a malformed id before the query below sees it.
        if members and _in_deleted_project_chat(code, chat_id):
            return None
        return members

    if etype == "task":
        tid = _int_or_none(source.get("task_id"))
        return None if tid is None else _task_audience(tid)

    if etype == "project":
        pid = _int_or_none(source.get("project_id"))
        return None if pid is None else _project_member_ids(pid)

    if etype == "note":
        nid = _int_or_none(source.get("note_id"))
        code = _NOTE_CODE_BY_LABEL.get(source.get("note_type"))
        if nid is None or code is None:
            return None
        if code == NOTE_TYPE_PERSONAL:
            row = PersonalNoteMaster.objects.filter(note_id=nid).values("owner_id").first()
            if row is None:
                return None
            return personal_note_acl_user_ids(owner_id=row["owner_id"], note_id=nid)
        if code == NOTE_TYPE_TASK:
            row = (
                TaskNoteMaster.objects.filter(note_id=nid).values("owner_id", "project_id").first()
            )
            if row is None or _in_deleted_project(row["project_id"]):
                return None
            return task_note_acl_user_ids(
                owner_id=row["owner_id"], project_id=row["project_id"], note_id=nid
            )
        # NOTE_TYPE_CHAT
        row = (
            ChatNoteMaster.objects.filter(note_id=nid)
            .values("owner_id", "channel_id", "chat_type")
            .first()
        )
        if row is None or _in_deleted_project_chat(row["chat_type"], row["channel_id"]):
            return None
        return chat_note_acl_user_ids(
            owner_id=row["owner_id"],
            chat_type_code=row["chat_type"],
            channel_id=row["channel_id"],
            note_id=nid,
        )

    if etype == "calendar_event":
        # MIP-1059, decided and pinned (`test_calendar_event_source`): an event is the member's own
        # Google data (its title, guests and notes are a third party's too), and a collected answer is
        # indexed text shown to teammates. An answer built on one is NEVER collected, not even for its
        # asker alone as a to-do's is: nothing about a calendar needs to resurface in a typeahead.
        return None

    if etype == "selection":
        # MIP-1058, pinned in `test_agent_ask_refs_audit`: a passage the member selected on screen is text their
        # browser sent, so nothing says which chat, note or task it came from or who may read that. An answer
        # that may quote it is NEVER collected, as one built on a calendar event is not.
        return None

    if etype == "team_directory":
        # Not a chip: what a @user / @group mention stands for (MIP-980). A
        # person's name and a mention group are team-visible, but a guest has
        # no `TeamMembers` row and is refused the roster / mention groups
        # (`views/utils/scope_guards.is_guest`), so the audience is the team's
        # members. No narrowing among them.
        team_id = str(source.get("team_id") or "")
        return _team_member_ids(team_id) if team_id else None

    # conversation / web / anything new → not shareable. Fail closed.
    return None


_TEAM_SENTINEL_PREFIX = "team:"


def _team_member_ids(team_id: str) -> set[str]:
    """Every member of a team, the owner included: the owner is identified by
    `TeamMaster.owner` and may have no `TeamMembers` row."""
    ids = {
        str(uid)
        for uid in TeamMembers.objects.filter(team=team_id, is_deleted=False).values_list(
            "attendee_id", flat=True
        )
        if uid
    }
    owner = TeamMaster.objects.filter(team_id=team_id).values_list("owner_id", flat=True).first()
    if owner:
        ids.add(str(owner))
    return ids


def _intersect_audiences(a: set[str], b: set[str]) -> set[str]:
    """Who is in both audiences, reading a `team:<id>` sentinel as its members.

    A note in a public Team Notes folder contributes one sentinel instead of a
    user id per member (see `personal_note_acl_user_ids`), so a plain `a & b`
    drops a teammate who can read that note and is named on the other side
    (MIP-869). The sentinel itself survives only when both sides hold it, which
    keeps an answer built purely on public notes to one entry on its chunk.
    """
    both = a & b
    for side, other in ((a, b), (b, a)):
        for principal in side - other:
            if not principal.startswith(_TEAM_SENTINEL_PREFIX):
                continue
            members = _team_member_ids(principal[len(_TEAM_SENTINEL_PREFIX) :])
            both |= {user for user in other if user in members}
    return both


def _audience_of(
    source: dict[str, Any], asker_id: Optional[str], audiences: Optional[dict]
) -> Optional[set[str]]:
    """`source_acl_user_ids`, looked up once per distinct source when the caller passes a dict
    for it. The key is the source's ids and flags, which is all the rule reads (it has to work
    on what is kept after retention). The dict must not outlive the request: access changes."""
    if audiences is None:
        return source_acl_user_ids(source, asker_id)
    from origin.search_engine.agent.controller import id_only_source  # noqa: PLC0415

    key = (asker_id, *sorted(id_only_source(source).items()))
    if key not in audiences:
        audiences[key] = source_acl_user_ids(source, asker_id)
    return audiences[key]


def shareable_acl_for_sources(
    sources: list[dict[str, Any]],
    asker_id: Optional[str] = None,
    *,
    audiences: Optional[dict] = None,
) -> Optional[list[str]]:
    """The sorted users who may see an answer built from `sources`, or `None`
    if the answer must NOT be collected.

    Returns `None` when there are no internal sources, when any source can't be
    classified (fail-closed), or when the intersection of all source ACLs is
    below `_MIN_SHARE_AUDIENCE`. The chunker passes the same reconstructed
    source list it stores as provenance, so the audience is always a subset of
    every chip's own audience. `asker_id` (the run's user) resolves personal
    sources (todos) — a todo-citing answer collapses the audience to the asker.
    """
    if not sources:
        return None

    intersection: Optional[set[str]] = None
    for src in sources:
        acl = _audience_of(src, asker_id, audiences)
        if acl is None:
            return None  # unclassifiable source → fail closed
        intersection = acl if intersection is None else _intersect_audiences(intersection, acl)
        if not intersection:
            return None  # already disjoint → no one could see all sources

    if intersection is None or len(intersection) < _MIN_SHARE_AUDIENCE:
        return None
    return sorted(intersection)


def _uuid_or_none(value: Any) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def removed_since(sources: list[dict[str, Any]], since: Optional[datetime]) -> bool:
    """True if a chat message or task comment within `sources` was removed at or after `since`,
    or if that cannot be told. A thread is checked by its root, a chat without a thread as a
    whole. A Slack import undo counts for every thread of its chat. Notes are not checked. At most
    four queries per call."""
    if since is None:
        return True
    channels: set[uuid.UUID] = set()
    roots: set[uuid.UUID] = set()
    tasks: set[int] = set()
    for source in sources:
        etype = source.get("entity_type")
        if etype == "chat":
            root = _uuid_or_none(source.get("thread_id"))
            if root is not None:
                roots.add(root)
                continue
            channel = _uuid_or_none(source.get("chat_id"))
            if channel is None:
                return True
            channels.add(channel)
        elif etype in ("task", "milestone"):
            tid = _int_or_none(source.get("task_id"))
            if tid is not None:
                tasks.add(tid)
    if roots and Message.all_rows.filter(pk__in=roots).count() != len(roots):
        return True
    if channels or roots:
        # `ts_updated_at` is stamped by the same save and is the indexed column.
        if (
            Message.all_rows.filter(
                # Or one that not everyone in the chat reads the same (MIP-3628).
                Q(deleted_at__gte=since, ts_updated_at__gte=since) | differs_by_reader_q()
            )
            .filter(Q(channel_id__in=channels) | Q(pk__in=roots) | Q(thread_root_id__in=roots))
            .exists()
        ):
            return True
        # An import undo leaves no tombstone: its mark is on the chat's import banner.
        thread_channels = Message.objects.filter(pk__in=roots).values("channel_id")
        if Message.objects.filter(
            Q(channel_id__in=channels) | Q(channel_id__in=thread_channels),
            correlation_id__startswith=BANNER_PREFIX,
            metadata__slackImport__undone_at__isnull=False,
            ts_updated_at__gte=since,
        ).exists():
            return True
    return bool(tasks) and (
        TaskComments.objects.filter(
            task_id__in=tasks, is_deleted=True, ts_updated_at__gte=since
        ).exists()
    )


def _may_exceed_sources(steps, sources: list[dict[str, Any]]) -> bool:
    """True if some step may have put text in front of the model that the audience of `sources`
    does not cover, or if that cannot be told."""
    for step in steps:
        if step.tool_name not in SHAREABLE_STEP_NAMES or step.error:
            return True
        if step.tool_name != "search_knowledge_base":
            continue
        # A note match can say where the note lives (`context_path`), which has narrower readers
        # than the note. Output blanked by retention no longer says whether it did.
        if step.result_json is None:
            if any(source.get("entity_type") == "note" for source in sources):
                return True
        elif any(match.get("context_path") for match in step.result_json.get("matches") or []):
            return True
    return False


def every_read_added_a_source(steps, kept: Optional[dict]) -> bool:
    """True if each call of a source-covered tool added at least one source. A call that added
    none leaves its part of the run with nothing to take an audience from, so the run is not
    shared. A step whose output retention blanked counts only if retention recorded this answer
    in `kept` (`AgentRun.kept_sources`) before blanking it."""
    from origin.search_engine.agent.controller import _sources_from_steps  # noqa: PLC0415

    recorded = bool((kept or {}).get("every_read_sourced"))
    for step in steps:
        if step.tool_name not in SOURCE_COVERED_TOOLS:
            continue
        if step.result_json is None:
            if not recorded:
                return False
        elif not _sources_from_steps([step]):
            return False
    return True


def _full_task_read_sources(steps, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extra audit entries for a run that read a task in full: `fetch_task` also returns fields
    only project members see (custom fields, the sprint's name), so the audience is narrowed to
    the members of the projects of the tasks among `sources`."""
    if not any(step.tool_name == "fetch_task" for step in steps):
        return []
    task_ids = {_int_or_none(s.get("task_id")) for s in sources if s.get("entity_type") == "task"}
    task_ids.discard(None)
    project_ids = (
        TaskMaster.objects.filter(task_id__in=task_ids, project_id__isnull=False)
        .values_list("project_id", flat=True)
        .distinct()
    )
    return [{"entity_type": "project", "project_id": pid} for pid in project_ids]


def audit_run(
    run, *, audiences: Optional[dict] = None
) -> tuple[list[dict[str, Any]], Optional[list[str]]]:
    """`(sources, audience)` of a run: the sources its tools read, and the
    sorted users who may see an answer built on them, or `None` when it must
    NOT be collected. The one place the rule is applied to a run
    (`shared_answers.judge_run` and `shareable_acl_for_run` both call it).

    The audience is audited over the tool sources AND the run's persisted
    @/# mentions (MIP-980): a mention puts the object's title in the prompt, so
    the answer can repeat it without the run ever reading it. The mentions are
    audited, not displayed -- the returned sources (stored as the chunk's
    provenance) are the tool sources only, so a chunk whose audience a mention
    does not change is unchanged.

    `None` audience when:
      * a step may exceed the sources (`_may_exceed_sources`: a tool outside
        `SHAREABLE_STEP_NAMES`, a failed call, a note's location path);
      * a call of a source-covered tool added no source (`every_read_added_a_source`);
      * no tool source was read: a mention alone never makes a run collectable;
      * a mention cannot be classified (unknown kind, missing id): fail closed;
      * the intersection is empty (`shareable_acl_for_sources`);
      * a message or task comment in what was audited was removed since the run started
        (`removed_since`).
    """
    # Lazy import: `controller` pulls in the LLM client stack — keep it off the
    # module-import path so importing this helper is cheap and free of
    # circular-import risk via the ingestion graph.
    from origin.search_engine.agent.controller import (  # noqa: PLC0415
        _hydrate_task_display_ids,
        reconstruct_sources_for_run,
    )
    from origin.search_engine.agent.mentions import mention_audit_sources  # noqa: PLC0415

    sources = _hydrate_task_display_ids(reconstruct_sources_for_run(run))
    if not sources:
        return sources, None
    steps = list(run.steps.all())
    if _may_exceed_sources(steps, sources) or not every_read_added_a_source(
        steps, run.kept_sources
    ):
        return sources, None
    mention_sources = mention_audit_sources(run.mentions, team_id=str(run.team_id or ""))
    if mention_sources is None:
        return sources, None
    asker_id = str(run.user_id) if run.user_id else None
    audited = sources + mention_sources + _full_task_read_sources(steps, sources)
    acl = shareable_acl_for_sources(audited, asker_id=asker_id, audiences=audiences)
    if acl is not None and removed_since(audited, run.started_at):
        acl = None
    return sources, acl


def shareable_acl_for_run(run) -> Optional[list[str]]:
    """Convenience wrapper: a run's shareable audience (or `None`), mentions
    included. Useful for one-off checks / unit tests."""
    return audit_run(run)[1]
