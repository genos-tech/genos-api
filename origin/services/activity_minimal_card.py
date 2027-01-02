"""The card a teammate who cannot open a task gets of an @mention of them in it (MIP-1593).

A direct @mention of a team member who is not on the project is kept: it is how they find out
the thing exists, and the sender is told to add them (`nonMemberMentions`, MIP-1579). What they
are shown of the task is this module's rule. The stored row keeps everything (the title the
sockets service files, the project's name, the display id), because it is judged again whenever
it is read: the activity feed, `list_my_unread` and the briefing hold it to `can_access_task`'s
rule and give a reader who cannot open the task nothing of it (MIP-1560). The three places that
rendered it WITHOUT that judgement are the ones that call this:

  * the live `activity.created` payload (the writer's response, relayed by genos-sockets),
  * the web push,
  * the notification email and the daily digest's line (they share the push's spec).

For such a recipient they show a minimal card: who mentioned them, that it was in a task they
cannot open, the mentioned comment's own text (the sender wrote it to them), and no task title,
project name, task id, display id or status; the push and the email carry no link into the project.
(The live row keeps the project chat's and the messages' opaque ids: they open nothing for them.)

Who can open the task is `can_access_task`'s rule, in batch form: the project's member or owner,
the assignee, the reporter. It is asked once for all the rows of a write, never per row.

Rows covered: an @mention whose host is a task body (surface 5, `meta.taskId`), a task comment
(the project-chat mirror, `message.task_id`) or a NOTE (surfaces 6, 7 and 8, `meta.noteId`,
MIP-1598, MIP-1599). A note is judged by the NOTE's rule (`note_role.get_effective_role`, in batch
form `note_reader_pairs`), not the task's: the assignee who is not on the project opens the task
and not its note, so a note mention shows them the minimal card, in which the note's title, the
task's display id, the chat's ids and a link naming any of them are gone. The rule per kind of
note: a task note, an explicit grant or a project member row; a personal note, its owner, an
explicit grant or a reader of the team folder it is filed in; a chat note, an explicit grant or
a member of its chat by the chat rule (`chat_note_member_q`).

Two kinds of row of a PROJECT chat are about a task, and follow the task's rule as well as the
chat's (`task_row_ids`):

  * a comment row: an @mention of someone in a task comment, the "X commented" row of a
    participant (MIP-1599) or a reaction on a comment, told to its author (MIP-1609);
  * the "X replied" row of a reply typed under the task's card, which the task's holders are told
    of as they are of a comment (`v3_activity.thread_participant_ids`, MIP-3560).

The recipient may not be able to open the project chat although they can open the TASK (the
assignee or reporter who is not on the project). For them the feed keeps the row
(`task_readable_row_ids`) and links it to the task (`task_links`), only while they can still open
it. Nothing else of the chat is opened by that: not the chat, not its messages. The push and the
email link a comment row to the task for everyone who can open it, at the comment (`notice_links`,
MIP-4127), as the web app's own message does. A row of any other kind of chat follows that chat's
rule, whatever its message names.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable, NamedTuple

from django.db.models import Case, F, Q, When, Window
from django.db.models.functions import RowNumber

from origin.models.chat.unified_models import Activity, ActivityType, Channel, ChannelKind, Message
from origin.services import notice_titles
from origin.services.v3_activity import (
    SURFACE_CHAT_NOTE,
    SURFACE_PERSONAL_NOTE,
    SURFACE_TASK_BODY,
    SURFACE_TASK_NOTE,
)

logger = logging.getLogger(__name__)

# The push's and the email's link for a card with nothing to open: the task workspace's root,
# the fallback `webpush_dispatch._task_url` already uses when a row names no task.
MINIMAL_URL = "/workspace/tasks"

# The same for a note: the notes workspace's root, the fallback `webpush_dispatch._note_url` uses.
MINIMAL_NOTE_URL = "/workspace/notes"

# What the live row says in place of the task's title (or the note's).
MINIMAL_FIRST_LINE = "Mentioned in a task you can't open"
MINIMAL_NOTE_FIRST_LINE = "Mentioned in a note you can't open"

# What a message embedded in an activity row (`MessageSerializer`) says of its task. What stays
# is opaque: the chat's and the messages' ids, `seq`, the comment's number on its task
# (`metadata.taskCommentId`). None of those opens anything for them (the chat, the message and
# the task all answer 404) and the app labels the row from them, so they are not blanked.
_TASK_KEYS_OF_A_MESSAGE = ("taskId", "displayId", "taskStatus", "taskCommentCount")
# What of an activity's `meta` and a message's `metadata` is not about the task.
_KEPT_META = ("tsSent", "isComment", "via", "quiet")


def minimal_title(actor_name: str | None, surface_type: int | None = None) -> str:
    what = "note" if surface_type in NOTE_SURFACES else "task"
    name = notice_titles.actor(actor_name or "Someone")
    return notice_titles.say(f"mentioned_hidden_{what}", actor=name)


def minimal_url(surface_type: int | None) -> str:
    return MINIMAL_NOTE_URL if surface_type in NOTE_SURFACES else MINIMAL_URL


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


_NO_TARGET = object()
_TASK = "task"

# The note surfaces, and the note type each is (`note_role.NOTE_TYPE_*`).
_NOTE_TYPE = {SURFACE_PERSONAL_NOTE: 1, SURFACE_TASK_NOTE: 2, SURFACE_CHAT_NOTE: 3}
NOTE_SURFACES = frozenset(_NOTE_TYPE)


def _channels_of(activities: list) -> dict:
    """`{channel id: (kind, project id)}` of the chats of `activities`. No query for a row whose
    channel is already loaded (every producer builds its rows with it), one for all the rest."""
    out: dict = {}
    for act in activities:
        if act.channel_id and Activity.channel.is_cached(act) and act.channel is not None:
            out[act.channel_id] = (act.channel.kind, act.channel.project_id)
    missing = {a.channel_id for a in activities if a.channel_id} - out.keys()
    if missing:
        for channel_id, kind, project_id in Channel.objects.filter(id__in=missing).values_list(
            "id", "kind", "project_id"
        ):
            out[channel_id] = (kind, project_id)
    return out


def _is_project_chat(channels: dict, act) -> bool:
    return channels.get(act.channel_id, (None, None))[0] == ChannelKind.PM


def _target_of(act) -> Any:
    """What an @mention row is about, as `(kind, id)` (`kind` is "task", or a note type: 1
    personal, 2 task note, 3 chat note), the id None
    when its host names none that parses (the row is then judged unreadable, as the feed does),
    or `_NO_TARGET` for a row this does not cover. A message row is covered only in a project
    chat, which the caller checks."""
    if getattr(act, "activity_type", None) != ActivityType.MENTION:
        return _NO_TARGET
    if act.surface_type is not None:
        meta = act.meta if isinstance(act.meta, dict) else {}
        if act.surface_type == SURFACE_TASK_BODY:
            return (_TASK, _as_int(meta.get("taskId")))
        if act.surface_type in _NOTE_TYPE:
            return (_NOTE_TYPE[act.surface_type], _as_int(meta.get("noteId")))
        return _NO_TARGET
    if not act.message_id:
        return _NO_TARGET
    task_id = getattr(act.message, "task_id", None)
    return _NO_TARGET if task_id is None else (_TASK, _as_int(task_id))


def _candidates(activities: Iterable[Any]) -> dict[Any, tuple[str, Any, int | None]]:
    """`{activity id: (recipient id, kind, task or note id)}` for the rows this covers. No query
    for a row whose message is already loaded (every producer builds its rows with it)."""
    found = [(a, _target_of(a)) for a in activities if a is not None]
    found = [(a, target) for a, target in found if target is not _NO_TARGET]
    channels = _channels_of([a for a, _ in found if a.surface_type is None])
    return {
        act.id: (str(act.recipient_id), target[0], target[1])
        for act, target in found
        if act.surface_type is not None or _is_project_chat(channels, act)
    }


def task_reader_pairs(
    recipient_ids: Iterable[Any], task_ids: Iterable[Any]
) -> set[tuple[str, int]]:
    """The `(recipient id, task id)` pairs `can_access_task` says yes to: the project's member
    or owner, the assignee or the reporter while still on the task's team (MIP-1592: the
    project's team, else the task's own), and the task is not soft-deleted (MIP-1566) nor in a
    soft-deleted project (MIP-1621). Three
    queries, five when a holder who is not on the project is among the pairs, however many
    recipients and tasks.

    The ONE place this rule is written for the mention card, the activity feed's gate, the
    comment-mention row (MIP-1598) and the Pace chart's and burndown's id lists (MIP-2552, MIP-2584);
    `tests/test_mention_followups.py` pins it equal to
    `can_access_task` over every kind of person, so a change to the rule there shows up here."""
    from origin.models.project.prj_models import ProjectMaster, ProjectMembers
    from origin.models.task.task_models import TaskMaster
    from origin.services.live_projects import not_in_gone_project
    from origin.views.utils.scope_guards import active_team_pairs, owner_on_project_team_q

    who = {str(r) for r in recipient_ids if r}
    wanted = {t for t in (_as_int(i) for i in task_ids) if t is not None}
    if not who or not wanted:
        return set()
    tasks = list(
        TaskMaster.objects.filter(
            not_in_gone_project(), task_id__in=wanted, is_deleted=False
        ).values(
            "task_id", "project_id", "assignee_id", "reporter_id", "team_id", "project__team_id"
        )
    )
    projects = {t["project_id"] for t in tasks if t["project_id"] is not None}
    on_project: set[tuple[str, int]] = set()
    if projects:
        on_project = {
            (str(attendee), project)
            for attendee, project in ProjectMembers.objects.filter(
                attendee_id__in=who, project_id__in=projects
            ).values_list("attendee_id", "project_id")
        } | {
            (str(owner), project)
            # The owner only while on the project's team (MIP-2829, as `can_access_task`).
            for owner, project in ProjectMaster.objects.filter(
                owner_id__in=who, project_id__in=projects
            )
            .annotate(_on_team=owner_on_project_team_q())
            .filter(_on_team=True)
            .values_list("owner_id", "project_id")
        }
    # The holders who are not on the project are readers only while they are on the task's team.
    held: list[tuple[str, dict]] = []
    for t in tasks:
        holders = {str(t["assignee_id"]), str(t["reporter_id"])}
        held += [(r, t) for r in who if r in holders and (r, t["project_id"]) not in on_project]
    on_team = active_team_pairs(
        {r for r, _ in held}, {t["project__team_id"] or t["team_id"] for _, t in held}
    )
    out: set[tuple[str, int]] = {
        (r, t["task_id"]) for t in tasks for r in who if (r, t["project_id"]) in on_project
    }
    out |= {
        (r, t["task_id"])
        for r, t in held
        if (r, str(t["project__team_id"] or t["team_id"])) in on_team
    }
    return out


def minimal_card_activity_ids(activities: Iterable[Any]) -> set:
    """The ids, among `activities`, of the task and note @mentions whose recipient cannot open
    the task (the task's rule) or the note (the note's rule).

    A fixed number of queries: none when no row is such a mention, at most five for the task
    rows and, for each type of note present, at most eight (`note_reader_pairs`), however many
    rows, recipients and notes."""
    candidates = _candidates(activities)
    if not candidates:
        return set()
    from origin.views.utils.note_role import note_reader_pairs

    readable: dict[Any, set] = {}
    for kind in {k for _, k, _ in candidates.values()}:
        wanted = [(r, i) for r, k, i in candidates.values() if k == kind]
        who, things = {r for r, _ in wanted}, {i for _, i in wanted}
        readable[kind] = (
            task_reader_pairs(who, things)
            if kind == _TASK
            else note_reader_pairs(who, kind, things)
        )
    return {
        act_id
        for act_id, (recipient, kind, target) in candidates.items()
        if target is None or (recipient, target) not in readable[kind]
    }


# A comment row: the comment is mirrored into the project chat as a reply carrying its number
# (`metadata.taskCommentId`, which only the server writes), the same test `unread_digest` uses for
# "a comment on the task". The rows written for it are the @mention of someone in it, the
# participant's "X commented" (THREAD_REPLY) and a REACTION on it, which is told to the comment's
# author (MIP-1609).
COMMENT_ROW_TYPES = (ActivityType.MENTION, ActivityType.THREAD_REPLY, ActivityType.REACTION)
COMMENT_ROW_Q = Q(
    activity_type__in=COMMENT_ROW_TYPES,
    surface_type__isnull=True,
    channel__kind=ChannelKind.PM,
    message__task_id__isnull=False,
    message__metadata__has_key="taskCommentId",
)
# The "X replied" row of a reply typed under a task's card: the card is the thread's root, and its
# task is one of the chat's own project.
CARD_REPLY_Q = Q(
    activity_type=ActivityType.THREAD_REPLY,
    surface_type__isnull=True,
    channel__kind=ChannelKind.PM,
    message__thread_root__task_id__isnull=False,
    message__thread_root__task__project_id=F("channel__project_id"),
)
TASK_ROW_Q = COMMENT_ROW_Q | CARD_REPLY_Q


def _has_comment_number(message) -> bool:
    metadata = getattr(message, "metadata", None)
    return getattr(message, "task_id", None) is not None and (
        isinstance(metadata, dict) and "taskCommentId" in metadata
    )


def is_comment_row(act) -> bool:
    """One row, as `COMMENT_ROW_Q`."""
    if getattr(act, "activity_type", None) not in COMMENT_ROW_TYPES:
        return False
    if act.surface_type is not None or not act.message_id:
        return False
    return _has_comment_number(act.message) and _is_project_chat(_channels_of([act]), act)


def _may_be_task_row(act) -> bool:
    """Whether a row could follow a task's rule, from what it already holds (no query)."""
    if act is None or getattr(act, "activity_type", None) not in COMMENT_ROW_TYPES:
        return False
    if act.surface_type is not None or not act.message_id:
        return False
    return _has_comment_number(act.message) or (
        act.activity_type == ActivityType.THREAD_REPLY and act.message.thread_root_id is not None
    )


def _tasks_of(rows: list, channels: dict) -> dict:
    """`{activity id: task id}` for rows of project chats that passed `_may_be_task_row`: a
    comment's task, else the task of the card the reply is under (`CARD_REPLY_Q`). One query
    however many replies, none for comments."""
    out = {a.id: _as_int(a.message.task_id) for a in rows if _has_comment_number(a.message)}
    replies = [a for a in rows if a.id not in out]
    if replies:
        cards = {
            card_id: (task_id, project_id)
            for card_id, task_id, project_id in Message.objects.filter(
                id__in={a.message.thread_root_id for a in replies}, task_id__isnull=False
            ).values_list("id", "task_id", "task__project_id")
        }
        for act in replies:
            task_id, project_id = cards.get(act.message.thread_root_id, (None, None))
            if project_id is not None and project_id == channels[act.channel_id][1]:
                out[act.id] = task_id
    return out


def task_row_ids(activities: Iterable[Any]) -> dict:
    """`{activity id: task id}` for the rows, among `activities`, of a chat message that follow
    the task's rule as well as the chat's (`TASK_ROW_Q`, in Python). At most two queries."""
    rows = [a for a in activities if _may_be_task_row(a)]
    channels = _channels_of(rows)
    return _tasks_of([a for a in rows if _is_project_chat(channels, a)], channels)


def task_readable_row_ids(user_ids: list, rows, *, limit: int) -> set:
    """Among the task rows (`TASK_ROW_Q`) in `rows` (a queryset of `Activity` rows of
    `user_ids` in chats their recipient cannot read), the ids whose task the recipient can open:
    the activity feed keeps them (MIP-1598, MIP-1599, MIP-3560). The row is about the task, so
    the task's rule decides, and it is the card's (`task_reader_pairs`). One query for the newest
    `limit` candidates of each recipient and three to five for the rule."""
    candidates = tuple(
        rows.filter(TASK_ROW_Q)
        .annotate(
            row_task_id=Case(
                When(COMMENT_ROW_Q, then=F("message__task_id")),
                default=F("message__thread_root__task_id"),
            ),
            row_place=Window(
                RowNumber(),
                partition_by=F("recipient_id"),
                order_by=[F("ts_created_at").desc(), F("id").desc()],
            ),
        )
        .filter(row_place__lte=limit)
        .values_list("id", "recipient_id", "row_task_id")
    )
    if not candidates:
        return set()
    readable = task_reader_pairs(user_ids, {task for _, _, task in candidates})
    return {act_id for act_id, who, task in candidates if (str(who), _as_int(task)) in readable}


class NoticeLink(NamedTuple):
    """Where a notification about a task row opens. `chat_open`: its reader can open the chat too."""

    url: str
    chat_open: bool


def task_links(activities: Iterable[Any], *, skip: Iterable[Any] = ()) -> dict:
    """`{activity id: link to the task}` for the task rows (`task_row_ids`) whose recipient can
    open the task and not the project chat the row is in (a project chat is read by a project
    member row: the assignee or reporter who is not on the project, or the project's owner with
    no row, cannot open it). The feed links there, not to the chat, which answers 404 for them.

    Only for someone who can open the task NOW (`task_reader_pairs`): a row is stored for good,
    and a person who has since lost the task is given no link into it. `skip`: the ids already
    shown the minimal card (they link to nothing). A fixed number of queries however many rows:
    none when no row could be a task row, one when every recipient is on the chat's project."""
    return {i: url for i, (url, _) in _links_of(activities, skip, members=False).items()}


def notice_links(activities: Iterable[Any], *, skip: Iterable[Any] = ()) -> dict:
    """`{activity id: NoticeLink}` for the push and the email: the rows of `task_links`, and every
    comment row whose recipient is in the project chat and can open the task (MIP-4127). A comment
    row's link is the task at that comment. A project member's row of a reply typed under a card
    has none: the reply is read in the chat.

    The rule and the arguments are `task_links`'. Two queries when every recipient is on the
    project that both the chat and the task are in."""
    activities = [a for a in activities if a is not None]
    links = _links_of(activities, skip, members=True)
    comments = {
        a.id: a.message.metadata["taskCommentId"]
        for a in activities
        if a.id in links and _has_comment_number(a.message)
    }
    return {
        i: NoticeLink(f"{url}/comment/{comments[i]}" if comments.get(i) else url, chat_open)
        for i, (url, chat_open) in links.items()
    }


def _links_of(activities: Iterable[Any], skip: Iterable[Any], *, members: bool) -> dict:
    """`{activity id: (link to the task, whether the recipient is in the project chat)}`. `members`:
    also the comment rows of the people who are in it."""
    from origin.models.project.prj_models import ProjectMembers
    from origin.models.task.task_models import TaskMaster
    from origin.services.live_projects import not_in_gone_project

    skip = set(skip)
    rows = [a for a in activities if _may_be_task_row(a) and a.id not in skip]
    if not rows:
        return {}
    channels = _channels_of(rows)
    rows = [a for a in rows if _is_project_chat(channels, a)]
    if not rows:
        return {}
    pairs = {
        (str(attendee), project)
        for attendee, project in ProjectMembers.objects.filter(
            attendee_id__in={a.recipient_id for a in rows},
            project_id__in={channels[a.channel_id][1] for a in rows},
        ).values_list("attendee_id", "project_id")
    }
    in_chat = {a.id for a in rows if (str(a.recipient_id), channels[a.channel_id][1]) in pairs}
    rows = [a for a in rows if a.id not in in_chat or (members and _has_comment_number(a.message))]
    if not rows:
        return {}
    tasks_of = _tasks_of(rows, channels)
    if not tasks_of:
        return {}
    projects = dict(
        TaskMaster.objects.filter(
            not_in_gone_project(), task_id__in=set(tasks_of.values()), is_deleted=False
        ).values_list("task_id", "project_id")
    )
    who = {a.id: str(a.recipient_id) for a in rows}
    chat_project = {a.id: channels[a.channel_id][1] for a in rows}
    # A member of the task's own project opens it: the rule is asked for everyone else.
    opened = {
        i for i, task in tasks_of.items() if i in in_chat and projects.get(task) == chat_project[i]
    }
    asked = {i: task for i, task in tasks_of.items() if i not in opened}
    readable = task_reader_pairs({who[i] for i in asked}, set(asked.values())) if asked else set()
    return {
        i: (f"/workspace/tasks/project/{projects[task]}/task/{task}", i in in_chat)
        for i, task in tasks_of.items()
        if projects.get(task) is not None and (i in opened or (who[i], task) in readable)
    }


def minimal_card_ids_failing_closed(activities: Iterable[Any]) -> set:
    """`minimal_card_activity_ids`, for a caller that must not raise: when the check fails, every
    task @mention is treated as a stranger's, so a failure shows less and never more."""
    activities = [a for a in activities if a is not None]
    try:
        return minimal_card_activity_ids(activities)
    except Exception:  # noqa: BLE001 — a notification path never breaks its writer
        logger.warning("minimal-card check failed; showing the minimal card", exc_info=True)
        try:
            return set(_candidates(activities))
        except Exception:  # noqa: BLE001
            return {a.id for a in activities}


def task_links_failing_open(activities: Iterable[Any], *, skip: Iterable[Any] = ()) -> dict:
    """`task_links`, for a caller that must not raise. A failure gives no link override: the
    notification keeps the link it had, to the chat, which opens nothing for someone who cannot
    read it (it shows nothing more than before)."""
    activities = [a for a in activities if a is not None]
    try:
        return task_links(activities, skip=skip)
    except Exception:  # noqa: BLE001 — a notification path never breaks its writer
        logger.warning("task-link check failed; keeping the chat link", exc_info=True)
        return {}


def notice_links_failing_open(activities: Iterable[Any], *, skip: Iterable[Any] = ()) -> dict:
    """`notice_links`, for a caller that must not raise. See `task_links_failing_open`."""
    activities = [a for a in activities if a is not None]
    try:
        return notice_links(activities, skip=skip)
    except Exception:  # noqa: BLE001 — a notification path never breaks its writer
        logger.warning("task-link check failed; keeping the chat link", exc_info=True)
        return {}


def minimal_wire(data: dict) -> dict:
    """One serialized activity row (`ActivitySerializer`), as a stranger to the task or the note
    reads it."""
    out = dict(data)
    meta = out.get("meta") if isinstance(out.get("meta"), dict) else {}
    kept = {k: meta[k] for k in _KEPT_META if k in meta}
    kept["noAccess"] = True
    message = out.get("message")
    if isinstance(message, dict):
        message = dict(message)
        for key in _TASK_KEYS_OF_A_MESSAGE:
            if key in message:
                message[key] = None
        out["message"] = message
    else:
        kept["firstLineContent"] = (
            MINIMAL_NOTE_FIRST_LINE
            if out.get("surfaceType") in NOTE_SURFACES
            else MINIMAL_FIRST_LINE
        )
    out["meta"] = kept
    return out


def activities_wire(activities: Iterable[Any], *, notices: bool = False) -> list:
    """`ActivitySerializer(activities, many=True).data`, with a stranger to the task shown the
    minimal card. For the response a write hands the sockets service to relay.

    `notices`: each row also says what its recipient is told (MIP-4133). Only for rows that stay
    on the server side of the recipient: that tells whether they muted the place, so the one who
    wrote must not read it in the answer."""
    from origin.serializers.chat.unified_serializers import ActivitySerializer

    rows = [a for a in activities if a is not None]
    data = ActivitySerializer(rows, many=True).data
    minimal = minimal_card_ids_failing_closed(rows)
    if minimal:
        data = [minimal_wire(d) if row.id in minimal else d for row, d in zip(rows, data)]
    if notices:
        from origin.services import row_notice

        row_notice.add_to_rows(rows, data, minimal=minimal)
    return data
