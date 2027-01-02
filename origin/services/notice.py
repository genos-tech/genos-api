"""Who is told what (MIP-4132): the server decides a notification here, once, and the browser card,
the Mac app, the phones and the email only deliver it.

Three kinds of event have their words written here: a row of the Activity feed
(`activity_notice`), an Inbox item (`inbox_notice`) and a plain chat message (`message_notice`).
Each answers a `Notice` (the words, the switch that can silence it, the picture and the link) or a
`Silence` with its reason. Who is told at all is `told` (the mute, and email's switch) and, for a
row nobody hears of, `unannounced`. `held_at_computer` says which news Genos in use on a computer
keeps from the person's iPhone.

An @mention says the same short title wherever it happened, "Aoi mentioned you", and the line
under it says where (Ken, 2026-12-27): a phone shows `place` there; a browser card and an email
have no such line, so the place leads their text (`under_place`). A mention in a task or a note
has no `place`: where it is (the task's id, the note's title) is its text.

Decided at delivery instead (`webpush_dispatch._queue_push`, the email tick): a push's own switch,
and where it shows, which depends on the devices a person has and which of them is in use. A
reminder, a huddle and a one-off notice bring their own words.

The two channels are not the same in two things, each kept as it was: email files a mention under
its own four switches, and sends nothing for the member's own AI app. Both link an Inbox item to the
item itself; email's address names the team here, push adds it when it sends (`webpush_dispatch`).
This module writes nothing and sends nothing.
"""

import re
import uuid
from dataclasses import dataclass
from functools import partial

from origin.models.chat.unified_models import ActivityType, ChannelKind
from origin.models.common.inbox_models import (
    ACTIVITY_INBOX_ITEM_TYPES,
    ITEM_TYPE_GENOS_REPORT,
)
from origin.services import message_words, notice_titles
from origin.services.activity_minimal_card import NoticeLink, minimal_title, minimal_url
from origin.services.direct_chat_membership import openable_team_id
from origin.services.email_gating import should_email
from origin.services.emoji_words import reaction_by_name
from origin.services.huddle_notices import START as HUDDLE_STARTED
from origin.services.mcp_client_family import APP_FAMILIES, APP_NAMES, APP_VIA_KINDS
from origin.services.v3_activity import (
    SURFACE_CHAT_NOTE,
    SURFACE_PERSONAL_NOTE,
    SURFACE_TASK_BODY,
    SURFACE_TASK_NOTE,
)
from origin.services.webpush_gating import is_activity_muted, is_chat_muted
from origin.views.public.mcp.via_privacy import via_for_viewer
from origin.views.utils.request_validators import as_uuid

#: The two channels. `PUSH` is the browser card, the Mac app and the phones.
PUSH = "push"
EMAIL = "email"

# Why nothing is told.
NO_NOTICE = "this kind of row announces nothing"
TYPED_TO_SELF = "a mention of oneself that the person typed"
OWN_ASSIGNMENT = "a task made for oneself"
MUTED = "the person muted where it happened"
SWITCHED_OFF = "the person switched this kind off"

# A chat or thread id as a link may carry it: a number or a UUID.
_URL_ID = re.compile(r"\d{1,15}|[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


@dataclass(frozen=True)
class Notice:
    """One notification for one person. `body` may be a `message_words.Said`, which the channel
    says in the reader's language. `switch` is the finer push preference of a mention, `place`
    where it happened (a phone shows it under the title), `card_place` the same for the channels
    with no line for it (`under_place`; a mention's only), `direct` see `_full_push_spec`,
    `app_family` whose mark it carries instead of the sender's picture."""

    category: str
    title: str
    body: str
    url: str
    switch: str | None = None
    place: str = ""
    card_place: str = ""
    direct: bool = False
    app_family: str | None = None


@dataclass(frozen=True)
class Silence:
    reason: str


def told(recipient_id, notice: Notice, channel: str, *, muted=None) -> Notice | Silence:
    """`notice`, if this person is to be told it on `channel`, else why not. `muted` answers
    whether they muted where it happened.

    A push's switch is not asked here but where every push passes, reminders and huddles
    included (`webpush_dispatch._queue_push`, with this notice's `category` and `switch`)."""
    if channel == EMAIL and not should_email(recipient_id, notice.category):
        return Silence(SWITCHED_OFF)
    if muted is not None and muted():
        return Silence(MUTED)
    return notice


def unannounced(act) -> Silence | None:
    """A row that reaches nobody on any channel, whatever their settings: asked before the row is
    handed to push and email (`schedule_push_for_activities`)."""
    return Silence(OWN_ASSIGNMENT) if _is_own_assignment(act) else None


def under_place(place: str, words: str) -> str:
    """`words` as a browser card, a Mac card or an email shows them: `place` on the line above,
    so it stands under the title. A `Said` is said in the reader's language before this."""
    return f"{place}\n{words}" if place and words else place or words


def held_at_computer(category: str, *, is_call: bool) -> bool:
    """May Genos in use on a computer keep this from the person's iPhone (MIP-4121)? News may, a
    call may not: a ring, and the card that replaces one, still come. `is_call` marks every huddle
    push (only a phone that can join is told), also the card of a huddle somebody starts in a
    group, which rings nobody and so may be kept (MIP-4179)."""
    return not is_call or category == HUDDLE_STARTED


def activity_notice(
    act, channel: str, *, minimal: bool = False, task_link: NoticeLink | None = None, is_muted=None
) -> Notice | Silence:
    """What the recipient of an Activity row is told. `minimal` and `task_link`: see `_push_spec`
    (decided for many rows at once by `activity_minimal_card`). `is_muted(act, category)`:
    `is_activity_muted`, or the same answer from preferences read for many rows at once."""
    build = _push_spec if channel == PUSH else _email_spec
    spec = build(act, minimal=minimal, task_link=task_link)
    if spec is None:
        return Silence(TYPED_TO_SELF if _is_typed_to_self(act) else NO_NOTICE)
    notice = Notice(
        category=spec["category"],
        title=spec["title"],
        body=spec["body"],
        url=spec["url"],
        switch=spec.get("switch"),
        place=spec.get("place", ""),
        card_place=spec.get("place", "") if spec.get("names_place") else "",
        direct=spec.get("direct", False),
        # A minimal card (a task or note the recipient cannot open) shows nothing new.
        app_family=None if minimal or channel != PUSH else _app_family(act),
    )
    # Muting a chat / thread / task / note silences BOTH away channels, or it only moves the noise
    # from a card into an inbox, where the row outlives the moment.
    return told(
        str(act.recipient_id),
        notice,
        channel,
        muted=partial(is_muted or is_activity_muted, act, notice.category),
    )


def inbox_notice(
    item, channel: str, *, title: str | None = None, body: str = ""
) -> Notice | Silence:
    """What the receiver of an Inbox item is told. `title` replaces the one written for its kind
    (the group chat join approval), `body` the push card's second line."""
    sender_name = getattr(item.sender, "username", None) or notice_titles.say("someone")
    own = genos_inbox_lines(item)
    notice = Notice(
        category="inbox",
        title=title or _inbox_title(item, sender_name),
        body=(body if channel == PUSH else "") or (own[1] if own else ""),
        url=inbox_item_path(item) if channel == PUSH else _emailed_item_link(item),
    )
    return told(str(item.receiver_id), notice, channel)


def _emailed_item_link(item) -> str:
    """The item itself, in its own team (MIP-4172): the app changes to the team the address
    names. `openable_team_id`: a person who has left it is not sent there. Push adds the team
    when it sends, for every kind of card."""
    receiver = item.receiver_id
    team_id = openable_team_id(receiver, item.team_id) if item.team_id else None
    return inbox_item_path(item) + (f"?team={team_id}" if team_id else "")


def message_notice(message) -> Notice:
    """The words of a plain (non-mention) message, the same for every member of its chat; who of
    them is told is `member_told`."""
    channel = message.channel
    sender_name = getattr(message.sender, "username", None) or notice_titles.say("someone")
    if channel.kind == ChannelKind.DM:
        title = sender_name
    elif chat := getattr(channel, "title", ""):
        title = notice_titles.say("in_chat", actor=sender_name, chat=chat)
    else:
        title = notice_titles.say("in_a_chat", actor=sender_name)
    return Notice(
        category="chats",
        title=title,
        body=_words_of(message),
        url=_thread_url(_chat_url(channel), message),
        place=_place(channel),
        direct=True,
    )


def member_told(recipient_id, notice: Notice, chat_id, channel: str) -> Notice | Silence:
    return told(recipient_id, notice, channel, muted=partial(is_chat_muted, recipient_id, chat_id))


_PREVIEW_MAX = 140


def _truncate(text: str) -> str:
    text = (text or "").strip()
    return text if len(text) <= _PREVIEW_MAX else text[: _PREVIEW_MAX - 1].rstrip() + "…"


def _words_of(message) -> str:
    """How a message begins, for a notification; a `Said` for one with no text (MIP-4186), to be
    said in the reader's language (`_in_language_of`)."""
    words = message_words.words_of(message)
    return words if isinstance(words, message_words.Said) else _truncate(words)


def _chat_url(channel) -> str:
    """Deep-link path the SW opens on click. Uses the same shape the FE
    router (`parseChatRoute` / `parseInternalUrl`) understands: the channel
    UUID + the kind token (dm/gm/pm/mdm)."""
    try:
        token = ChannelKind(channel.kind).label
    except (ValueError, AttributeError):
        return "/workspace/chat"
    return f"/workspace/chat/{token}/{channel.id}"


def chat_id_of_url(url: str) -> uuid.UUID | None:
    """The id of the chat a `_chat_url` or `_thread_url` path opens, else None."""
    parts = (url or "").split("/")
    return as_uuid(parts[4]) if len(parts) > 4 and parts[1:3] == ["workspace", "chat"] else None


def _place(channel) -> str:
    """Where a chat notification happened, for a phone to show under its title. "" for a chat
    between two people: the title names the other one."""
    if channel is None or getattr(channel, "kind", None) == ChannelKind.DM:
        return ""
    return str(getattr(channel, "title", "") or "")


def _thread_url(url: str, message) -> str:
    """The address of `message` when `url` is its chat's: a reply opens its thread. Any other
    address stays."""
    root = getattr(message, "thread_root_id", None) if message is not None else None
    if root and "/thread/" not in url and chat_id_of_url(url) is not None:
        return f"{url}/thread/{root}"
    return url


def _app_family(act) -> str | None:
    """The official connected app (`claude` | `chatgpt`) whose change this row reports, else None.

    A member row (mention, comment participant, assignment) says it in `meta["via"]`, read as the
    row's recipient may read it (`via_for_viewer`, so `SHOW_OAUTH_APP_TO_EVERYONE` governs the push
    as it governs the in-app card). The AI-app notice says it in `meta["appFamily"]`. Either way
    the value must be exactly one of `APP_FAMILIES`: anything else, or any other kind of `via`, is
    None and the card keeps the sender's avatar."""
    meta = getattr(act, "meta", None)
    if not isinstance(meta, dict):
        return None
    if act.activity_type == ActivityType.AI_APP:
        family = meta.get("appFamily")
    else:
        via = via_for_viewer(
            meta.get("via"), getattr(act, "actor_id", None), getattr(act, "recipient_id", None)
        )
        family = (
            via.get("app") if isinstance(via, dict) and via.get("kind") in APP_VIA_KINDS else None
        )
    return family if isinstance(family, str) and family in APP_FAMILIES else None


def _is_own(act) -> bool:
    """The row's recipient is also who wrote it: by hand, or their AI app under their account."""
    actor_id = getattr(act, "actor_id", None)
    return actor_id is not None and str(actor_id) == str(getattr(act, "recipient_id", None))


def _by_ai_app(act) -> bool:
    via = (getattr(act, "meta", None) or {}).get("via")
    return isinstance(via, dict) and via.get("kind") in APP_VIA_KINDS


def actor_name_of(act) -> str:
    """Who did it, as the row's recipient is told. An AI app writes under its owner's account, so to
    the owner themselves "Ken mentioned you" is wrong: the app did it (MIP-4120). Everybody else
    reads the person, with the app's mark beside it."""
    if _is_own(act) and _by_ai_app(act):
        return APP_NAMES.get(_app_family(act) or "") or notice_titles.say("your_ai_app")
    return getattr(act.actor, "username", None) or notice_titles.say("someone")


def _is_typed_to_self(act) -> bool:
    """An @mention of oneself that no AI app wrote. The Activity feed has it, and nothing announces
    it: they know, and the open page is silent too (MIP-4120). A task made for oneself is
    `_is_own_assignment`."""
    return (
        act.activity_type == ActivityType.MENTION
        and _is_own(act)
        and not _by_ai_app(act)
        and not (getattr(act, "meta", None) or {}).get("taskAssign")
    )


def _is_own_assignment(act) -> bool:
    """A task made for oneself (`create_self_assign_activity`). The Activity feed has it, and
    nothing announces it, whoever made the task (MIP-4141): the push read "Ken assigned you a task"
    to Ken, while the open page said nothing."""
    return (
        act.activity_type == ActivityType.MENTION
        and _is_own(act)
        and bool((getattr(act, "meta", None) or {}).get("taskAssign"))
    )


def _task_url(meta: dict) -> str:
    """Deep-link for a task-body surface mention. Best-effort: a precise
    project/task link when `meta` carries both ids, else the task
    workspace root (the in-app activity row still routes precisely; the
    push is the away-nudge)."""
    project_id = (meta or {}).get("projectId")
    task_id = (meta or {}).get("taskId")
    if project_id and task_id:
        return f"/workspace/tasks/project/{project_id}/task/{task_id}"
    return "/workspace/tasks"


def _note_url(meta: dict, surface_type: int) -> str:
    """Deep-link for a note surface mention. Best-effort: a precise note
    link when `meta` carries the note id (+ routing for task, project and
    chat notes), else the notes workspace root."""
    meta = meta or {}
    note_id = meta.get("noteId")
    if surface_type == SURFACE_PERSONAL_NOTE and note_id:
        return f"/workspace/notes/my/{note_id}"
    if surface_type == SURFACE_TASK_NOTE and note_id and (project_id := meta.get("projectId")):
        # A note of a project may belong to no task (MIP-4310).
        task = f"/task/{meta['taskId']}" if meta.get("taskId") else ""
        return f"/workspace/notes/task/project/{project_id}{task}/note/{note_id}"
    if surface_type == SURFACE_CHAT_NOTE and note_id:
        return _chat_note_url(meta, note_id)
    return "/workspace/notes"


def _chat_note_url(meta: dict, note_id) -> str:
    """A note of a chat, or of a thread in one (thread 0: the chat's own). The chat's ids are the
    ones the row was filed with, which may come from a client: anything that is no id opens the
    notes start page."""
    chat, thread = str(meta.get("chatId") or ""), str(meta.get("threadId") or 0)
    try:
        token = ChannelKind(int(meta.get("chatType"))).label
    except (TypeError, ValueError):
        return "/workspace/notes"
    if not (_URL_ID.fullmatch(chat) and _URL_ID.fullmatch(thread)):
        return "/workspace/notes"
    return f"/workspace/notes/chat/{token}/{chat}/thread/{thread}/note/{note_id}"


def _push_spec(act, *, minimal: bool = False, task_link: NoticeLink | None = None) -> dict | None:
    """`_full_push_spec`, and for an @mention of a task or task note the recipient cannot open
    (`minimal`, decided in batch by `activity_minimal_card`) the minimal card: the same category
    (so the same preferences and mute apply), a title that says so, no display id and no link
    into the project or the note. A comment's own text, which the sender wrote to them, stays.

    A task comment opens the task at the comment for everyone who can open the task, and a reply in
    a thread opens the thread (MIP-4127). `task_link` is that link to the task (`notice_links`).

    `task_link` without `chat_open`, where the chat is not named either:
    a comment mention, a participant's "X commented", or a reaction on a comment, of
    someone who can open the task but not the project chat it sits in (MIP-1598, MIP-1599,
    MIP-1609): the link is the task's, not the chat's."""
    if _is_typed_to_self(act):
        return None
    spec = _full_push_spec(act)
    if spec is not None and getattr(act, "channel", None) is not None:
        # Not for someone who cannot open that chat or what the row is about: see below.
        if not minimal and (task_link is None or task_link.chat_open):
            spec = {**spec, "place": _place(act.channel)}
    if spec is not None and act.activity_type == ActivityType.MENTION:
        if minimal:
            spec = {
                **spec,
                "title": minimal_title(actor_name_of(act), act.surface_type),
                "body": "" if act.surface_type is not None else spec["body"],
                "url": minimal_url(act.surface_type),
            }
        elif task_link:
            spec = {**spec, "url": task_link.url}
    elif (
        spec is not None
        and task_link
        and act.activity_type in (ActivityType.THREAD_REPLY, ActivityType.REACTION)
    ):
        spec = {**spec, "url": task_link.url}
    if spec is not None and act.message_id:
        spec = {**spec, "url": _thread_url(spec["url"], act.message)}
    return spec


# A surface mention -> its switch on Settings > Notifications > Mentions (`MENTION_SWITCHES`).
_SURFACE_MENTION_SWITCH = {
    SURFACE_TASK_BODY: "mention_task_body",
    SURFACE_TASK_NOTE: "mention_note_task",
    SURFACE_PERSONAL_NOTE: "mention_note_my",
    SURFACE_CHAT_NOTE: "mention_note_chat",
}


def _where_mentioned(act) -> str:
    """The line under "X mentioned you" for a mention in a task or a note: the task's id in a
    task and in a task's note, else the note's title, as the row holds them (the server reads
    both from the task or note). A row with neither says what kind of thing it is in."""
    meta = act.meta or {}
    in_task = act.surface_type in (SURFACE_TASK_BODY, SURFACE_TASK_NOTE)
    for value in (meta.get("displayId") if in_task else None, meta.get("noteTitle")):
        if name := " ".join(value.split()) if isinstance(value, str) else "":
            return _truncate(name)
    if meta.get("isComment"):
        return notice_titles.say("in_comment")
    return notice_titles.say("in_task" if act.surface_type == SURFACE_TASK_BODY else "in_note")


def _chat_mention_switch(message) -> str:
    """The switch of an @mention in a chat message, as the web app files it: a task comment (the
    project chat's mirror of it), a thread reply, else the chat."""
    if (getattr(message, "metadata", None) or {}).get("taskCommentId"):
        return "mention_task_comment"
    return "mention_thread" if getattr(message, "is_thread_reply", False) else "mention_chat"


def _full_push_spec(act) -> dict | None:
    """Map an Activity to its push (category, title, url); None = not a
    pushable type. A mention also names its `switch`, the finer preference
    of its kind. `direct` marks what a person, or their AI app, wrote to
    people (a message, a comment, a mention): only that may look like a
    message on an iPhone (MIP-4010). Routing keys, in order:

      - REACTION                          -> reactions
      - THREAD_REPLY with meta.taskClosed -> task_closed
      - THREAD_REPLY on a comment mirror  -> task_comments  (message.metadata.taskCommentId)
      - THREAD_REPLY otherwise            -> thread_replies
      - MENTION + surface task/task-note  -> mention_task
      - MENTION + surface personal/chat   -> mention_note
      - MENTION (channel-backed chat msg) -> mention_chat   (incl. comment @mentions, gated as mentions)
      - MENTION + meta.taskAssign         -> mention_chat   ("assigned you a task", MIP-1461;
                                             with meta.ruleMove "A rule moved your task")
    """
    actor_name = actor_name_of(act)
    channel = act.channel
    chat_url = _chat_url(channel) if channel else "/workspace/chat"
    body = _words_of(act.message) if act.message_id else ""
    atype = act.activity_type

    if atype == ActivityType.AI_APP:
        # What the member's own AI app just did over MCP (MIP-1432). Its own group, and one
        # switch per action (MIP-1452); the title says which app, the body names the
        # first item.
        from origin.services.ai_app_switches import key_for  # noqa: PLC0415

        meta = act.meta or {}
        items = meta.get("items") or []
        # An official app by its short name: "Claude Code (plugin:genos:genos)" filled the line
        # before it said what happened. The Activity feed has the connection's own name.
        app = (
            APP_NAMES.get(_app_family(act) or "")
            or meta.get("app")
            or notice_titles.say("your_ai_app")
        )
        # A bulk change (10+) is pushed under the group's own category, not its action's switch
        # (which starts off): the row exists only if the member did not turn that switch off.
        category = "ai_app" if meta.get("bulk") else key_for(meta.get("verb"), meta.get("kind"))
        return {
            "category": category or "ai_app",
            "title": notice_titles.ai_app(app, meta),
            "body": _truncate((items[0].get("title") if items else "") or ""),
            "url": meta.get("url") or "/workspace",
        }

    if atype == ActivityType.REACTION:
        emoji = reaction_by_name((act.meta or {}).get("emoji", ""))
        title = notice_titles.say("reacted", actor=actor_name, emoji=emoji)
        return {"category": "reactions", "title": title, "body": body, "url": chat_url}

    if atype == ActivityType.THREAD_REPLY:
        # A task was closed (MIP-3057): the same channel-less surface-5 row, flagged
        # `taskClosed`. Its own category (MIP-3072), so it can be switched off alone; the
        # Task comments group (`enable_task_comments`) still switches it off with the rest.
        if channel is None and (act.meta or {}).get("taskClosed"):
            meta = act.meta or {}
            # No person behind it (a merged pull request, another automation): Genos (MIP-3901).
            title = (
                notice_titles.say("closed_task", actor=actor_name)
                if act.actor_id
                else notice_titles.say("closed_task_genos")
            )
            label = " ".join(
                str(part) for part in (meta.get("displayId"), meta.get("firstLineContent")) if part
            )
            return {
                "category": "task_closed",
                "title": title,
                "body": _truncate(label),
                "url": _task_url(meta),
            }
        # A channel-less THREAD_REPLY carrying a surface_type is the
        # general-comment fan-out: someone left an inline comment on a task
        # body / note and its owner + stakeholders are being told, even with
        # no @-mention. It rides the host surface (so it deep-links to that
        # task/note identically to a comment mention) but reads "commented"
        # and gates under the task-comments group.
        if channel is None and (act.meta or {}).get("isCommentParticipant"):
            st = act.surface_type
            if st in (SURFACE_TASK_BODY, SURFACE_TASK_NOTE):
                url = _task_url(act.meta) if st == SURFACE_TASK_BODY else _note_url(act.meta, st)
                body = (act.meta or {}).get("displayId", "")
            else:
                url = _note_url(act.meta, st)
                body = ""
            return {
                "category": "comments",
                "direct": True,
                "title": notice_titles.say("commented", actor=actor_name),
                "body": body,
                "url": url,
            }
        msg_meta = getattr(act.message, "metadata", None) or {}
        if msg_meta.get("taskCommentId"):
            return {
                "category": "task_comments",
                "direct": True,
                "title": notice_titles.say("commented_on_task", actor=actor_name),
                "body": body,
                "url": chat_url,
            }
        return {
            "category": "thread_replies",
            "direct": True,
            "title": notice_titles.say("replied", actor=actor_name),
            "body": body,
            "url": chat_url,
        }

    if atype == ActivityType.MENTION:
        st = act.surface_type
        # A mention in a task or a note, also one left in an inline comment there, which rides
        # its host's surface_type (so it routes and deep-links the same way).
        if st in (SURFACE_TASK_BODY, SURFACE_TASK_NOTE):
            return {
                "category": "mention_task",
                "direct": True,
                "switch": _SURFACE_MENTION_SWITCH[st],
                "title": notice_titles.say("mentioned", actor=actor_name),
                "body": _where_mentioned(act),
                "url": _task_url(act.meta) if st == SURFACE_TASK_BODY else _note_url(act.meta, st),
            }
        if st in (SURFACE_PERSONAL_NOTE, SURFACE_CHAT_NOTE):
            return {
                "category": "mention_note",
                "direct": True,
                "switch": _SURFACE_MENTION_SWITCH[st],
                "title": notice_titles.say("mentioned", actor=actor_name),
                "body": _where_mentioned(act),
                "url": _note_url(act.meta, st),
            }
        # An assignment of an existing task (MIP-1461): still gated as a mention (no new
        # push category), but it should not read "mentioned you".
        if (act.meta or {}).get("taskAssign"):
            return {
                "category": "mention_chat",
                "switch": "mention_chat",
                # A project rule moved the task (MIP-2500): nobody assigned anything.
                "title": notice_titles.say("rule_moved")
                if (act.meta or {}).get("ruleMove")
                else notice_titles.say("assigned", actor=actor_name),
                "body": body,
                "url": chat_url,
            }
        # Channel-backed chat-message mention (and self-assign, and
        # comment @mentions on the PM mirror — all gated as mentions).
        return {
            "category": "mention_chat",
            "direct": True,
            "switch": _chat_mention_switch(act.message),
            "title": notice_titles.say("mentioned", actor=actor_name),
            "body": body,
            "url": chat_url,
            # The title does not say where: every channel shows the chat's name under it.
            "names_place": True,
        }

    return None


# item_type -> push title builder. Inbox items are their own surface (not
# the Activity feed), so they push under the `inbox` category (coarse
# `enable_inbox`). `approved` is a synthetic key for the GM-join approval
# notification sent back to the requester.
def genos_inbox_lines(item) -> tuple[str, str] | None:
    """`(title, text)` of an inbox item Genos made itself (no sender, kind 0: a PR's CI failing,
    changes requested, ready to merge...; MIP-2317), else None.

    Such an item carries its own words in `item_body` `{title, text}`, so the card must say them
    instead of "Someone sent you a message". Whitespace is collapsed (a newline in an email
    subject is a header error) and both lines are cut; markup is left as is, because push shows
    plain text and the email's HTML part escapes it. An item with a sender, or without a usable
    title, is None and keeps the wording by kind. Reads `item.sender` only: a null FK costs no query."""
    if item.item_type != 0 or getattr(item, "sender", None) is not None:
        return None
    body = item.item_body if isinstance(item.item_body, dict) else {}
    title = body.get("title")
    title = " ".join(title.split())[:200] if isinstance(title, str) else ""
    if not title:
        return None
    text = body.get("text")
    optionals = getattr(item, "item_optionals", None)
    if isinstance(optionals, dict):
        title = notice_titles.stored(optionals.get("titleWords"), title)
    return title, _truncate(" ".join(text.split()) if isinstance(text, str) else "")


def inbox_item_path(item) -> str:
    """The address of one Inbox item, on the tab it is listed on (`buildInboxIntent` in the app)."""
    tab = "activities" if item.item_type in ACTIVITY_INBOX_ITEM_TYPES else "requests"
    return f"/workspace/inbox/{tab}/{item.item_id}"


def _inbox_title(item, sender_name: str) -> str:
    own = genos_inbox_lines(item)
    if own:
        return own[0]
    titles = {
        0: "sent_message",
        1: "join_team",
        2: "join_project",
        3: "join_group",
        4: "note_access",
    }
    if item.item_type == ITEM_TYPE_GENOS_REPORT:
        # A schedule's report (MIP-1149): the report's own headline, not "New inbox item".
        body = item.item_body if isinstance(item.item_body, dict) else {}
        headline = body.get("title")
        if isinstance(headline, str) and headline.strip():
            return headline.strip()[:200]
        return notice_titles.say("genos_report")
    if key := titles.get(item.item_type):
        return notice_titles.say(key, actor=sender_name)
    return notice_titles.say("new_item")


# The email panel has four mention switches (genos-frontend `emailCategories.ts`): the category a
# mention's mail is filed and gated under, by the kind's push switch.
_EMAIL_CATEGORY_OF_SWITCH = {
    "mention_chat": "mention_chat",
    "mention_thread": "mention_thread",
    "mention_task_body": "mention_task",
    "mention_task_comment": "mention_task",
    "mention_note_my": "mention_note",
    "mention_note_task": "mention_note",
    "mention_note_chat": "mention_note",
}


def _email_spec(act, *, minimal: bool = False, task_link: NoticeLink | None = None) -> dict | None:
    """Map an Activity to its email (category, title, body, url).

    `minimal`: the recipient cannot open the task or note this @mention is in, `task_link`: where
    a task comment opens for someone who can open the task (`activity_minimal_card.notice_links`).
    Reuses `_push_spec` wholesale, plus the one branch push deliberately
    lacks: `ActivityType.TASK_ASSIGN`. Nothing PRODUCES task_assign rows
    yet (`create_self_assign_activity` deliberately emits MENTION so the
    legacy FE feed renders it) — this is forward wiring so the first real
    producer emails correctly without touching push behavior. Do NOT
    "unify" this into `_push_spec`: that would silently turn on a new
    push category.
    """
    if act.activity_type == ActivityType.AI_APP:
        # The member's own AI app's doings are in-app and push only (MIP-1432).
        return None
    if act.activity_type == ActivityType.TASK_ASSIGN:
        actor_name = getattr(act.actor, "username", None) or notice_titles.say("someone")
        return {
            "category": "task_assign",
            "title": notice_titles.say("assigned", actor=actor_name),
            "body": (act.meta or {}).get("displayId", ""),
            "url": _task_url(act.meta),
        }
    spec = _push_spec(act, minimal=minimal, task_link=task_link)
    if spec is not None and "switch" in spec:
        spec = {**spec, "category": _EMAIL_CATEGORY_OF_SWITCH[spec["switch"]]}
    return spec
