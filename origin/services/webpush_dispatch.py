"""Fans out push for freshly-created Activity rows: Web Push to browsers, and Apple push to the
phones with the Genos app (MIP-3487). This module writes a notification's words and gates it; both
channels carry the same.

Called from every activity-creating path via `schedule_push_for_activities`
(which wraps `transaction.on_commit`, so a rollback never pushes a row
that didn't persist). For each eligible recipient it: derives a per-type
push spec (category / title / url), gates on preferences, skips anyone
with a visible tab (presence), looks up their active subscriptions,
builds a payload, and hands the slow HTTP send off to a thread pool so
the request isn't blocked.

Covered activity types: chat mentions, task-body / note surface mentions,
thread replies, task-comment replies, and reactions. Plain-`chats`
fan-out and full per-object mute parity land in later phases.
"""

import copy
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction

from origin.models.chat.unified_models import ActivityType, ChannelKind
from origin.models.common.inbox_models import (
    ACTIVITY_INBOX_ITEM_TYPES,
    ITEM_TYPE_GENOS_REPORT,
)
from origin.models.common.notification_models import PushSubscription
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.services import (
    after_save,
    app_push_devices,
    block_effects,
    linked_app,
    message_words,
    presence,
    push_replies,
    push_rings,
)
from origin.services.activity_minimal_card import (
    NoticeLink,
    minimal_card_ids_failing_closed,
    minimal_title,
    minimal_url,
    notice_links_failing_open,
)
from origin.services.apns_sender import apns_configured, send_app_push, send_ring
from origin.services.app_badge import AppBadgeCounts, app_badge_total
from origin.services.app_push_message import compose, compose_number, compose_ring
from origin.services.direct_chat_membership import only_team_id, openable_team_id
from origin.services.emoji_words import reaction_by_name
from origin.services.mcp_client_family import APP_FAMILIES, APP_NAMES, APP_VIA_KINDS
from origin.services.unread_badge import BadgeCounts, unread_badge_total
from origin.services.v3_activity import (
    SURFACE_CHAT_NOTE,
    SURFACE_PERSONAL_NOTE,
    SURFACE_TASK_BODY,
    SURFACE_TASK_NOTE,
    message_surface,
)
from origin.services.webpush_gating import is_activity_muted, is_chat_muted, should_push
from origin.services.webpush_sender import send_web_push, vapid_configured
from origin.views.public.mcp.via_privacy import via_for_viewer
from origin.views.utils.request_validators import as_uuid
from origin.views.utils.scope_guards import is_live_team_member

logger = logging.getLogger(__name__)

# Small pool: the only thing offloaded is the per-subscription HTTP POST to
# the push service. Bounded so a slow push service can't spawn unbounded
# threads. (Productionization: move to an RQ worker on the existing Redis.)
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="webpush")
# Apple's one kept connection sends one at a time, so one thread: a slow Apple holds up no browser.
_app_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="apns")

_PREVIEW_MAX = 140

# The number on a phone's icon, sent alone: one that comes late would bring back what was read since.
_NUMBER_TTL_SECONDS = 10 * 60

# What a running Mac app is handed with no linked browser (MIP-3666), because its page may not raise
# it by itself: an AI answer asked for elsewhere, and, in a page from before MIP-4120, reactions and
# the Inbox items the server files. A page that raised the card already knows it by its tag or its
# activity and stays quiet. The page hears the rest live.
APP_CARD_CATEGORIES = frozenset({"reactions", "inbox", "agent_run_done"})


def _truncate(text: str) -> str:
    text = (text or "").strip()
    return text if len(text) <= _PREVIEW_MAX else text[: _PREVIEW_MAX - 1].rstrip() + "…"


def _words_of(message) -> str:
    """How a message begins, for a notification; a `Said` for one with no text (MIP-4186), to be
    said in the reader's language (`_in_language_of`)."""
    words = message_words.words_of(message)
    return words if isinstance(words, message_words.Said) else _truncate(words)


def _in_language_of(user_id, words: str) -> str:
    """`words` in the account's language, when they are ours to say."""
    if not isinstance(words, message_words.Said):
        return words
    language = CustomUser.objects.filter(pk=user_id).values_list("language", flat=True).first()
    return words.in_language(language)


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


def push_configured() -> bool:
    """Whether this server can push at all, to browsers or to phones."""
    return vapid_configured() or apns_configured()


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


def _is_iphone_web_push(sub: dict) -> bool:
    """A web app installed on an iPhone (Apple's push service, an iPhone's browser)."""
    host = urlsplit(sub["endpoint"]).hostname or ""
    return host.endswith(".push.apple.com") and "iPhone" in (sub.get("user_agent") or "")


def _avatar_url(actor) -> str | None:
    """Absolute URL of the actor's avatar for the push card icon, or None
    (the SW then falls back to the app icon). Requires WEBPUSH_MEDIA_BASE_URL
    to be set — the server has no per-request host otherwise."""
    base = getattr(settings, "WEBPUSH_MEDIA_BASE_URL", "")
    fname = getattr(actor, "profile_image_file_name", "") or ""
    if base and fname:
        return f"{base.rstrip('/')}/{fname.lstrip('/')}"
    return None


# The mark of each official connected app (MIP-1600), as ROOT-RELATIVE paths of static files the web
# app serves (genos-frontend `public/ai-apps/`). The service worker hands `icon` / `badge` to
# `showNotification`, which resolves a relative URL against the worker's own URL, i.e. the web app's
# origin, so no host setting is involved and there is no base that can be missing. `icon` is the
# large picture (192 px PNG; iOS Safari ignores it and uses the app icon), `badge` the monochrome
# 96 px glyph Android shows in the status bar. Keyed by the exact family whitelist.
APP_MARKS: dict[str, dict[str, str]] = {
    "claude": {"icon": "/ai-apps/claude-192.png", "badge": "/ai-apps/claude-badge-96.png"},
    "chatgpt": {"icon": "/ai-apps/chatgpt-192.png", "badge": "/ai-apps/chatgpt-badge-96.png"},
    "cursor": {"icon": "/ai-apps/cursor-192.png", "badge": "/ai-apps/cursor-badge-96.png"},
    "windsurf": {"icon": "/ai-apps/windsurf-192.png", "badge": "/ai-apps/windsurf-badge-96.png"},
}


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
        return APP_NAMES.get(_app_family(act) or "", "Your AI app")
    return getattr(act.actor, "username", None) or "Someone"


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
    link when `meta` carries the note id (+ routing for task / chat
    notes), else the notes workspace root."""
    meta = meta or {}
    note_id = meta.get("noteId")
    if surface_type == SURFACE_PERSONAL_NOTE and note_id:
        return f"/workspace/notes/my/{note_id}"
    if (
        surface_type == SURFACE_TASK_NOTE
        and note_id
        and meta.get("projectId")
        and meta.get("taskId")
    ):
        return (
            f"/workspace/notes/task/project/{meta['projectId']}"
            f"/task/{meta['taskId']}/note/{note_id}"
        )
    return "/workspace/notes"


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
        from origin.services.mcp_notice import push_title  # noqa: PLC0415

        meta = act.meta or {}
        items = meta.get("items") or []
        # An official app by its short name: "Claude Code (plugin:genos:genos)" filled the line
        # before it said what happened. The Activity feed has the connection's own name.
        app = APP_NAMES.get(_app_family(act) or "") or meta.get("app") or "Your AI app"
        # A bulk change (10+) is pushed under the group's own category, not its action's switch
        # (which starts off): the row exists only if the member did not turn that switch off.
        category = "ai_app" if meta.get("bulk") else key_for(meta.get("verb"), meta.get("kind"))
        return {
            "category": category or "ai_app",
            "title": push_title(meta, app),
            "body": _truncate((items[0].get("title") if items else "") or ""),
            "url": meta.get("url") or "/workspace",
        }

    if atype == ActivityType.REACTION:
        emoji = reaction_by_name((act.meta or {}).get("emoji", ""))
        title = f"{actor_name} reacted {emoji}".strip()
        return {"category": "reactions", "title": title, "body": body, "url": chat_url}

    if atype == ActivityType.THREAD_REPLY:
        # A task was closed (MIP-3057): the same channel-less surface-5 row, flagged
        # `taskClosed`. Its own category (MIP-3072), so it can be switched off alone; the
        # Task comments group (`enable_task_comments`) still switches it off with the rest.
        if channel is None and (act.meta or {}).get("taskClosed"):
            meta = act.meta or {}
            # No person behind it (a merged pull request, another automation): Genos (MIP-3901).
            title = f"{actor_name if act.actor_id else 'Genos'} closed a task"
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
                "title": f"{actor_name} commented",
                "body": body,
                "url": url,
            }
        msg_meta = getattr(act.message, "metadata", None) or {}
        if msg_meta.get("taskCommentId"):
            return {
                "category": "task_comments",
                "direct": True,
                "title": f"{actor_name} commented on a task",
                "body": body,
                "url": chat_url,
            }
        return {
            "category": "thread_replies",
            "direct": True,
            "title": f"{actor_name} replied in a thread",
            "body": body,
            "url": chat_url,
        }

    if atype == ActivityType.MENTION:
        st = act.surface_type
        # A mention left inside an inline COMMENT rides the host surface_type
        # (so it routes/deep-links to that task or note identically) but reads
        # "in a comment" in the push so the recipient knows where to look.
        is_comment = bool((act.meta or {}).get("isComment"))
        if st in (SURFACE_TASK_BODY, SURFACE_TASK_NOTE):
            title = (
                f"{actor_name} mentioned you in a comment"
                if is_comment
                else f"{actor_name} mentioned you in a task"
            )
            return {
                "category": "mention_task",
                "direct": True,
                "switch": _SURFACE_MENTION_SWITCH[st],
                "title": title,
                "body": (act.meta or {}).get("displayId", ""),
                "url": _task_url(act.meta) if st == SURFACE_TASK_BODY else _note_url(act.meta, st),
            }
        if st in (SURFACE_PERSONAL_NOTE, SURFACE_CHAT_NOTE):
            title = (
                f"{actor_name} mentioned you in a comment"
                if is_comment
                else f"{actor_name} mentioned you in a note"
            )
            return {
                "category": "mention_note",
                "direct": True,
                "switch": _SURFACE_MENTION_SWITCH[st],
                "title": title,
                "body": "",
                "url": _note_url(act.meta, st),
            }
        # An assignment of an existing task (MIP-1461): still gated as a mention (no new
        # push category), but it should not read "mentioned you".
        if (act.meta or {}).get("taskAssign"):
            return {
                "category": "mention_chat",
                "switch": "mention_chat",
                # A project rule moved the task (MIP-2500): nobody assigned anything.
                "title": "A rule moved your task"
                if (act.meta or {}).get("ruleMove")
                else f"{actor_name} assigned you a task",
                "body": body,
                "url": chat_url,
            }
        # Channel-backed chat-message mention (and self-assign, and
        # comment @mentions on the PM mirror — all gated as mentions).
        return {
            "category": "mention_chat",
            "direct": True,
            "switch": _chat_mention_switch(act.message),
            "title": f"{actor_name} mentioned you",
            "body": body,
            "url": chat_url,
        }

    return None


def _apps_for_card(recipient_id: str, category: str, presence_scope: str) -> list[str]:
    """The running apps that get this card by themselves. One that is in use, or whose linked browser
    is, gets none: the event appears inside Genos. `presence_scope` as in `_queue_push`."""
    if category not in APP_CARD_CATEGORIES:
        return []
    apps = linked_app.running_apps(recipient_id)
    if presence_scope == "ignore":
        return apps
    idle = [app for app in apps if not presence.is_device_visible(recipient_id, app)]
    if presence_scope == "user" and len(idle) < len(apps):
        return []
    if idle:
        beside = linked_app.apps_beside_a_used_browser(recipient_id, idle)
        idle = [app for app in idle if app not in beside]
    return idle


def _card_of(payload: dict, message_id) -> dict:
    """What an app is handed of a push. `message_id`: the chat message the card is about, for the app
    to tell it from the card its page raised for that message: the tag names the chat or an activity.
    """
    card = {key: payload[key] for key in ("tag", "title", "body", "url", "icon")}
    if team_id := payload.get("team_id"):
        # In the address, as the service worker puts it there for a browser.
        card["url"] += f"{'&' if '?' in card['url'] else '?'}team={team_id}"
    card["messageId"] = str(message_id) if message_id else None
    return card


def _queue_push(
    *,
    recipient_id,
    category,
    title,
    body,
    url,
    tag,
    actor=None,
    presence_scope="device",
    team_id=None,
    app_family=None,
    switch=None,
    message_id=None,
    place="",
    message=None,
    card=None,
    delivery=None,
    skip_device=None,
    is_call=False,
    ring=None,
    direct=False,
    badges: BadgeCounts | None = None,
    app_badges: AppBadgeCounts | None = None,
) -> bool:
    """Core fan-out for ONE recipient: preference gate + presence skip +
    active-subscription lookup + queue the HTTP send, the phones with the app,
    and the card for the person's running Mac app (`_apps_for_card`). Returns
    True when at least one send was queued. The single place this gating lives so
    every push surface (activities, inbox, …) stays consistent — duplicating it
    per-path is what produced the original notification gaps.

    A phone with the app is not skipped for being looked at: the app is told
    what arrives while it is open and shows nothing for what is on its screen,
    as the web app's own notices do. An iPhone that has both the app and the
    installed web app gets the app's only. While Genos is in use on a computer,
    neither gets anything but the number on the app's icon (MIP-4121), unless the
    app is in front too, or the computer may not show it
    (`_maybe_not_on_that_screen`); a call and ``"ignore"`` come as always.
    `place` (where it happened) and `message` (for a reply's thread) are for the
    phones.

    `presence_scope` chooses how a tab in use (Genos is the active window there, MIP-3654)
    silences this push:

    * ``"device"`` (default) — skip only the devices being looked at (and
      the iPhone while one of them is a computer, as above).
      News about what someone ELSE did arrives at an unpredictable
      moment, so the phone in your pocket is the whole point: keyed per
      user instead, one laptop left open silenced every other device
      indefinitely, which made push look broken on a second screen.
    * ``"user"`` — skip EVERY device while any one of them is visible.
      For news about something the user THEMSELVES just started from one
      of these devices seconds ago. They know they asked, the device
      they asked from is already showing it, and a second card in their
      pocket is just the same answer arriving twice.
    * ``"ignore"`` — deliver even to a device being looked at. Only for
      notifications whose whole point is a specific MOMENT (a reminder
      the user set themselves), which the open app can't announce.

    ``"user"`` reads presence off the subscription rows, so a visible
    device with no push subscription of its own won't silence the
    others. That's the fail-open direction this module prefers
    throughout: a redundant card beats a missing one.

    `team_id` is the team the push is about. A browser, the Mac app and a phone with the app are
    told it, to open the thing there (for phones: `_queue_app_pushes`). It also decides a browser's icon
    badge (a phone with the app gets `services/app_badge`): the number is the requests and chats
    the web app would show for that team, plus the agents' open questions (see
    `services/unread_badge`; the Activity feed is left to the app).
    A caller with no team to name passes None and gets the count across all
    of the recipient's teams, an upper bound the app corrects when it opens.
    It never affects WHO is pushed. A caller that pushes to several people hands
    them all in with `badges`, which counts them together (MIP-4129), and `app_badges` for the
    phones (MIP-4149): see `badges_of`.

    `card` adds to or replaces what the service worker is given (a huddle's buttons), and
    `delivery` how the push service holds it (`send_web_push`'s `ttl` and `urgency`).
    `skip_device` is one device that is not told: the one the person just acted on.
    `is_call`: it is about a huddle, so only a phone whose app can join one is told; an iPhone with
    an older app and the installed web app is then told by the web app. `card["silent"]` and
    `delivery["ttl"]` hold for the phones too. `ring` (`{huddle_id, channel_id, name, chat}`): it
    rings, so a phone that can shows it on its own call screen (`push_rings`).

    The payload asks for nothing about how long the card stays (MIP-3654): it goes away by itself
    and stays in the computer's own list, like the cards the open page raises.

    `app_family` (`claude` | `chatgpt`, from `_app_family`) puts that app's mark on the card in
    place of the sender's avatar (`icon`) and as the status-bar glyph (`badge`); None, and any
    value that is not an official family, leaves the card as it was.

    A phone with the app is told `actor`'s id and `app_family` inside the sealed part, and picks
    the picture from what it has. `direct`: see `_full_push_spec`.
    """
    recipient_id = str(recipient_id)
    if not should_push(recipient_id, category, switch):
        return False
    subs = list(
        PushSubscription.objects.filter(user_id=recipient_id, is_active=True).values(
            "id", "endpoint", "p256dh", "auth", "device_id", "user_agent"
        )
    )
    phones = app_push_devices.reachable(recipient_id) if apns_configured() else []
    if is_call:
        phones = [p for p in phones if p.calls]
    if presence_scope != "ignore":
        visible = {
            s["id"] for s in subs if presence.is_device_visible(recipient_id, s["device_id"])
        }
        if presence_scope == "user" and (
            visible
            or any(
                p.device_id and presence.is_device_visible(recipient_id, p.device_id)
                for p in phones
            )
        ):
            return False
        # The web app on an iPhone is what its owner is looking at: the same phone stays quiet.
        if any(s["id"] in visible and _is_iphone_web_push(s) for s in subs):
            phones = []
        subs = [s for s in subs if s["id"] not in visible]
    if skip_device:
        subs = [s for s in subs if s["device_id"] != skip_device]
    if phones:
        subs = [s for s in subs if not _is_iphone_web_push(s)]
    if skip_device:
        phones = [p for p in phones if p.device_id != skip_device]
    if (
        presence_scope != "ignore"
        and not is_call
        and (phones or any(_is_iphone_web_push(s) for s in subs))
        and (computer := presence.computer_in_use(recipient_id))
        and not _maybe_not_on_that_screen(
            recipient_id, category, team_id, computer, tag, message, actor
        )
    ):
        # The phone in their hand still gets it: the open app shows it as its own banner.
        in_hand = [
            p
            for p in phones
            if p.device_id and presence.is_device_visible(recipient_id, p.device_id)
        ]
        _queue_app_numbers(
            recipient_id, [p for p in phones if p not in in_hand], message, app_badges
        )
        phones = in_hand
        subs = [s for s in subs if not _is_iphone_web_push(s)]
    apps = _apps_for_card(recipient_id, category, presence_scope)
    if not subs and not apps and not phones:
        return False
    # A browser linked to the Mac app on its computer leaves the card to it while it runs (MIP-3655).
    with_app = linked_app.browsers_with_app(recipient_id, [s["device_id"] for s in subs])
    # The service worker can't compute an unread total with the app
    # closed, which is exactly when the icon badge matters. Omitted when
    # unavailable; the client then increments locally.
    count = badges.of if badges is not None else unread_badge_total
    badge_count = count(recipient_id, team_id=team_id) if subs else None
    mark = APP_MARKS.get(app_family) if isinstance(app_family, str) else None
    payload = {
        "title": title,
        # A browser says no language: the account's. A phone has its own (`_queue_app_pushes`).
        "body": _in_language_of(recipient_id, body) if subs or apps else body,
        "url": url,
        "tag": tag,
        # The page changes to it when the card is clicked, if the person is still on it (MIP-4157).
        **({"team_id": str(team_id)} if team_id else {}),
        **({"badge_count": badge_count} if badge_count is not None else {}),
        # Card customizations (SW reads these). icon = the connected app's mark when the change
        # came from one (MIP-1600), else the sender's avatar when WEBPUSH_MEDIA_BASE_URL is set,
        # else None (the SW falls back to the app icon). `badge` only with a mark.
        "icon": mark["icon"] if mark else _avatar_url(actor),
        **({"badge": mark["badge"]} if mark else {}),
        "actions": [{"action": "open", "title": "Open"}],
        **(card or {}),
    }
    # An app that shows it for its linked browser is not told twice.
    apps = [app for app in apps if app not in with_app.values()]
    logger.info(
        "[webpush] queue push user=%s category=%s subs=%d apps=%d phones=%d",
        recipient_id,
        category,
        len(subs),
        len(apps),
        len(phones),
    )
    if phones:
        _queue_app_pushes(
            phones,
            title=title,
            # Not a second time when the title names the place already.
            subtitle="" if place and place in title else place,
            body=body,
            url=url,
            category=category,
            tag=tag,
            who=str(getattr(actor, "pk", None) or ""),
            app=app_family if mark else None,
            direct=direct,
            team_id=openable_team_id(recipient_id, team_id) if team_id else None,
            # A direct chat is between two people, whichever team it was started in.
            name_team=not _is_direct(message),
            silent=bool((card or {}).get("silent")),
            ttl=(delivery or {}).get("ttl"),
            message=message,
            ring=ring,
            badges=app_badges,
        )
    held = []
    for sub in subs:
        send = dict(
            subscription_id=sub["id"],
            endpoint=sub["endpoint"],
            p256dh=sub["p256dh"],
            auth=sub["auth"],
            payload=payload,
            **(delivery or {}),
        )
        if sub["device_id"] in with_app:
            held.append((sub["device_id"], with_app[sub["device_id"]], send))
        else:
            _submit(send_web_push, **send)
    if held:
        _submit(
            _show_in_app,
            recipient_id=recipient_id,
            held=held,
            message_id=message_id,
        )
    if apps:
        _submit(
            linked_app.send_to_apps,
            user_id=recipient_id,
            card=_card_of(payload, message_id),
            apps=apps,
        )
    return True


# For a module that decides its own recipients and words (`huddle_notices`).
queue_push = _queue_push
chat_url = _chat_url


def _is_direct(message) -> bool:
    channel = getattr(message, "channel", None)
    return getattr(channel, "kind", None) == ChannelKind.DM


def _with_team(subtitle: str, team: str) -> str:
    return f"{subtitle} ({team})" if subtitle and team else subtitle or team


def _queue_app_pushes(
    phones,
    *,
    subtitle,
    team_id=None,
    name_team=True,
    ttl=None,
    message=None,
    ring=None,
    badges: AppBadgeCounts | None = None,
    **words,
) -> None:
    """The same notification for each phone, sealed with that phone's key. One about a `message`
    the person can answer brings what is needed for that (`push_replies`). A `ring` comes on the
    call screen of a phone that has one, and its notification then only waits in the list.

    `team_id` is the team it is about: the app changes to it when it is tapped (MIP-3903). A phone
    that has another team open also says its name, unless `name_team` is False."""
    elsewhere = {
        phone.pk for phone in phones if phone.team_id and str(phone.team_id) != str(team_id)
    }
    team_name = ""
    if team_id and name_team and elsewhere:
        names = TeamMaster.objects.filter(team_id=team_id).values_list("team_name", flat=True)
        team_name = names.first() or ""
    # The number the app itself would show (MIP-3487), of the team the app is signed in to,
    # whatever team the push is about. Counted once for a person's phones in one team.
    count = badges.of if badges is not None else app_badge_total
    counted: dict = {}
    answerable = _can_answer(phones, message, words["category"]) if words.get("direct") else False
    for phone in phones:
        try:
            whose = (phone.user_id, phone.team_id)
            if whose not in counted:
                counted[whose] = count(*whose)
            badge = counted[whose]
            compose_it = partial(
                compose,
                key_b64=phone.key,
                language=phone.language,
                badge=badge,
                subtitle=_with_team(subtitle, team_name if phone.pk in elsewhere else ""),
                team_id=team_id,
                reply=push_replies.offer(phone, message) if answerable else None,
                **{**words, "body": _on_phone(phone, words["body"])},
            )
            payload, collapse_id = compose_it()
            call = _ring_of(phone, ring, words["url"], compose_it) if ring else None
        except Exception as exc:  # noqa: BLE001 — one phone's bad row stops no other push
            logger.warning("[apns] could not prepare device %s: %s", phone.pk, type(exc).__name__)
            continue
        _submit(
            partial(_ring_first, **call) if call else send_app_push,
            _pool=_app_executor,
            device_pk=phone.pk,
            token=phone.token,
            environment=phone.environment,
            topic=phone.topic,
            payload=payload,
            collapse_id=collapse_id,
            **({"ttl": ttl} if ttl else {}),
        )


def _on_phone(phone, words: str) -> str:
    return words.in_language(phone.language) if isinstance(words, message_words.Said) else words


# A page hears the messages of every chat of the person, whichever team it has open, and shows the
# answer of the AI it asked.
_HEARD_FROM_EVERY_TEAM = frozenset({"chats", "thread_replies", "agent_run_done"})


def _maybe_not_on_that_screen(
    user_id: str, category: str, team_id, computer: dict, tag="", message=None, actor=None
) -> bool:
    """May this be missing on the `computer` in use? Then the phone tells.

    Of another team than the open one the page shows chat messages and, when the person is on that
    team, Inbox items (MIP-4139) and the rest of the Activity feed (MIP-4154). A page from before
    that (no `all_teams`) shows of the feed only a direct chat that it lists: one with somebody of
    the open team. One from before it said its team ("") lists only the Inbox of a team that is not
    known here."""
    open_team = computer["team"]
    if category == "inbox":
        # The page finds the item. A notice with none behind it (`tag`) is nowhere but in its push.
        if not team_id or not tag.partition("inbox:")[2].isdigit():
            return True
        if not open_team:
            return only_team_id(user_id) != str(team_id)
        return str(team_id) != open_team and not is_live_team_member(team_id, user_id)
    if category in _HEARD_FROM_EVERY_TEAM or not (open_team and team_id):
        return False
    if str(team_id) == open_team:
        return False
    if computer.get("all_teams") and is_live_team_member(team_id, user_id):
        return False
    in_its_list = _is_direct(message) and actor and is_live_team_member(open_team, actor.id)
    return not in_its_list


def _queue_app_numbers(user_id: str, phones, message, badges: AppBadgeCounts | None = None) -> None:
    """Only the number on the app's icon, for phones that stay quiet. Never raises."""
    try:
        # Read as it arrives: counted now, it would stay on the icon as unread.
        if message is not None and presence.is_viewing(user_id, message_surface(message)):
            return
        count = badges.of if badges is not None else app_badge_total
        counted: dict = {}
        for phone in phones:
            if phone.team_id not in counted:
                counted[phone.team_id] = count(user_id, phone.team_id)
            badge = counted[phone.team_id]
            if badge is None:
                continue
            payload, collapse_id = compose_number(badge)
            _submit(
                send_app_push,
                _pool=_app_executor,
                device_pk=phone.pk,
                token=phone.token,
                environment=phone.environment,
                topic=phone.topic,
                payload=payload,
                collapse_id=collapse_id,
                ttl=_NUMBER_TTL_SECONDS,
                urgent=False,
            )
    except Exception as exc:  # noqa: BLE001 — a number is not worth the computer's card
        logger.warning("[apns] could not send the number: %s", type(exc).__name__)


def _ring_of(phone, ring: dict, url: str, compose_it) -> dict | None:
    """What `_ring_first` needs for this phone. None: it gets the notification only."""
    try:
        if not push_rings.may_ring(phone):
            return None
        call_pass = push_rings.offer(phone, ring["huddle_id"])
        return {
            "voip_token": phone.voip_token,
            "call": compose_ring(key_b64=phone.key, url=url, call_pass=call_pass, **ring),
            "unseen": compose_it(unseen=True)[0],
        }
    except Exception as exc:  # noqa: BLE001 — the notification rings instead
        logger.warning("[apns] could not prepare a call: %s", type(exc).__name__)
        return None


def _ring_first(*, voip_token: str, call: bytes, unseen: bytes, payload: bytes, **send) -> None:
    """The call, then its notification: with its sound only when Apple did not take the call."""
    phone = {key: send[key] for key in ("device_pk", "environment", "topic")}
    rings = send_ring(voip_token=voip_token, payload=call, **phone)
    send_app_push(payload=unseen if rings else payload, **send)


def _can_answer(phones, message, category: str) -> bool:
    """Whether the notification gets a Reply. A failure costs the Reply, not the notification."""
    try:
        return bool(phones) and push_replies.can_answer(phones[0].user, message, category)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[apns] could not offer a reply: %s", type(exc).__name__)
        return False


def _submit(fn, *, _pool=None, **kwargs) -> None:
    try:
        (_pool or _executor).submit(fn, **kwargs)
    except RuntimeError:
        # The process is exiting and the executor takes no more work: run it here.
        fn(**kwargs)


def _show_in_app(*, recipient_id, held: list[tuple[str, str, dict]], message_id=None) -> None:
    """The apps show the card; a browser whose app does not have it gets its push after all.

    `held`: `(browser, app, the push)`. `message_id`: see `_card_of`.
    """
    card = _card_of(held[0][2]["payload"], message_id)
    try:
        has_it = linked_app.hand_to_app(recipient_id, card, {b: app for b, app, _ in held})
    except Exception:  # noqa: BLE001 - whatever failed, somebody has to show the card
        logger.warning("[webpush] card could not be handed to the app", exc_info=True)
        has_it = set()
    for browser, _, send in held:
        if browser not in has_it:
            send_web_push(**send)


def _off_request(key: str, fn, *args, **kwargs) -> None:
    """Run a gating-and-send step on the after-save pool (MIP-2731). The email enqueue is not
    queued there: its outbox row is what makes the email durable."""
    after_save.submit(after_save.WEBPUSH, key, lambda: fn(*args, **kwargs))


_quiet: ContextVar[bool] = ContextVar("webpush_quiet", default=False)


@contextmanager
def no_push():
    """What is written in the block reaches the Inbox and the lists of the open app, and announces
    itself nowhere: no push, no email, and no message in the open app, which reads `meta.quiet` of
    the row (`v3_activity`, MIP-4152). For a job that writes by itself (a repeating task,
    MIP-4105)."""
    token = _quiet.set(True)
    try:
        yield
    finally:
        _quiet.reset(token)


def is_quiet() -> bool:
    """Whether the write in progress is inside `no_push`."""
    return _quiet.get()


# The activity pushes waiting for `activity_pushes_held` to end; None outside such a block.
_held: ContextVar[list | None] = ContextVar("webpush_held", default=None)


@contextmanager
def activity_pushes_held():
    """Send the activity Web Push when the block ends, not as the activities are written: for a
    writer that files, after them, a row the icon badge counts (an agent's question, MIP-3446).
    Sent also when the block raises: the activities that committed are still news. Inside a
    transaction that outlives the block, the push follows the commit as usual."""
    held: list = []
    token = _held.set(held)
    try:
        yield
    finally:
        _held.reset(token)
        for activities in held:
            _off_request("activities", dispatch_push_for_activities, activities)


def badges_of(readers) -> dict:
    """What `_queue_push` takes so that the icon numbers of `readers`, `(user id, team id)`, are
    counted together: the browsers' (MIP-4129) and the phones' (MIP-4149). Nothing for one alone,
    who needs none of it."""
    readers = list(readers)
    if len(readers) <= 1:
        return {}
    return {
        "badges": BadgeCounts(readers),
        "app_badges": AppBadgeCounts(user_id for user_id, _ in readers),
    }


def dispatch_push_for_activities(activities) -> None:
    """Send a Web Push for each eligible activity. Never raises.

    Prefer `schedule_push_for_activities` from view code — it defers this
    to `transaction.on_commit` so a rolled-back request never pushes.
    """
    if not activities or not push_configured():
        return
    logger.debug(
        "[webpush] dispatch called: %d activities %s",
        len(activities),
        [(a.activity_type, str(getattr(a, "message_id", ""))[:8]) for a in activities],
    )
    together = badges_of((a.recipient_id, getattr(a, "team_id", None)) for a in activities)
    minimal = minimal_card_ids_failing_closed(activities)
    links = notice_links_failing_open(activities, skip=minimal)
    # Who is not given the chat's link is given nothing else of the chat (a Reply, its thread).
    closed = minimal | {act_id for act_id, link in links.items() if not link.chat_open}
    for act in activities:
        try:
            spec = _push_spec(act, minimal=act.id in minimal, task_link=links.get(act.id))
            if spec is None:
                continue
            # Mute, coarse per-chat AND fine per-object. Without this, muting
            # a busy channel silenced its messages but NOT the mentions,
            # reactions and thread replies inside it, and muting a thread /
            # task / note silenced nothing at all away from the app. The
            # client already drops all of these (the manager returns
            # `ignored-muted`), which is exactly why the gap only showed up on
            # a hidden tab, where the push IS the whole notification.
            if is_activity_muted(act, spec["category"]):
                continue
            _queue_push(
                recipient_id=act.recipient_id,
                category=spec["category"],
                switch=spec.get("switch"),
                title=spec["title"],
                body=spec["body"],
                url=spec["url"],
                tag=f"{spec['category']}:{act.id}",
                actor=act.actor,
                team_id=getattr(act, "team_id", None),
                # A minimal card (a task or note the recipient cannot open) shows nothing new.
                app_family=None if act.id in minimal else _app_family(act),
                message_id=act.message_id if spec["category"] == "thread_replies" else None,
                place=spec.get("place", ""),
                message=None if act.id in closed else getattr(act, "message", None),
                direct=spec.get("direct", False),
                **together,
            )
        except Exception as exc:  # noqa: BLE001 — never break the caller
            logger.warning(
                "[webpush] dispatch error for activity %s: %s",
                getattr(act, "id", "?"),
                exc,
            )


def schedule_push_for_activities(activities) -> None:
    """Defer the notification fan-out for `activities` — Web Push AND the
    email-outbox enqueue — until the current DB transaction commits (so a
    rollback never notifies). Safe to call from any activity-creating
    view; no-op on an empty / falsy list. A task made for oneself is not
    announced (`_is_own_assignment`).

    This is the single wiring point every activity producer should use —
    the gaps this fixes came from paths that created Activity rows but
    never reached dispatch.

    The email enqueue lives HERE, not inside the dispatcher: the
    dispatcher early-returns when no push is configured, and email must
    not depend on push's transport being set up. (Lazy import — see
    `email_enqueue`'s module docstring for the cycle.)
    """
    acts = [a for a in (activities or []) if a is not None and not _is_own_assignment(a)]
    if not acts or _quiet.get():
        return

    def _run():
        # Copies: the caller may go on using its own rows while the pool reads these.
        copies = [copy.copy(a) for a in acts]
        held = _held.get()
        if held is None:
            _off_request("activities", dispatch_push_for_activities, copies)
        else:
            held.append(copies)
        from origin.services.email_enqueue import enqueue_email_for_activities

        enqueue_email_for_activities(acts)

    transaction.on_commit(_run)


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
        0: f"{sender_name} sent you a message",
        1: f"{sender_name} asked to join your team",
        2: f"{sender_name} asked to join your project",
        3: f"{sender_name} asked to join your group chat",
        4: f"{sender_name} requested access to your note",
    }
    if item.item_type == ITEM_TYPE_GENOS_REPORT:
        # A schedule's report (MIP-1149): the report's own headline, not "New inbox item".
        body = item.item_body if isinstance(item.item_body, dict) else {}
        headline = body.get("title")
        if isinstance(headline, str) and headline.strip():
            return headline.strip()[:200]
        return "Your Genos report"
    return titles.get(item.item_type, "New inbox item")


def dispatch_push_for_inbox_item(item, *, title: str | None = None, body: str = "") -> None:
    """Web-push the inbox item's receiver. Never raises. `title` overrides
    the item_type-derived default (used for the GM-join approval notice);
    `body` is the card's second line (empty for every item but a report)."""
    if item is None or not push_configured():
        return
    try:
        sender_name = getattr(item.sender, "username", None) or "Someone"
        own = genos_inbox_lines(item)
        _queue_push(
            recipient_id=item.receiver_id,
            category="inbox",
            title=title or _inbox_title(item, sender_name),
            body=body or (own[1] if own else ""),
            url=inbox_item_path(item),
            tag=f"inbox:{item.item_id}",
            actor=item.sender,
            team_id=getattr(item, "team_id", None),
        )
    except Exception as exc:  # noqa: BLE001 — never break the caller
        logger.warning(
            "[webpush] inbox dispatch error for item %s: %s", getattr(item, "item_id", "?"), exc
        )


def schedule_push_for_inbox_item(item, *, title: str | None = None) -> None:
    """Defer the inbox notification fan-out (push + email enqueue) until
    the current transaction commits."""
    if item is None or _quiet.get() or block_effects.inbox_item_is_quiet(item):
        return

    def _run():
        _off_request("inbox", dispatch_push_for_inbox_item, copy.copy(item), title=title)
        from origin.services.email_enqueue import enqueue_email_for_inbox_item

        enqueue_email_for_inbox_item(item, title=title)

    transaction.on_commit(_run)


def schedule_push_for_reminder(
    *,
    recipient_id,
    title,
    body,
    url,
    tag,
    actor=None,
    category="message_reminder",
    team_id=None,
) -> None:
    """Deliver a due reminder ("remind me in 3 hours") as push.

    `category` selects which reminder the user is being nudged about —
    `message_reminder` or `todo_reminder`. Both are the same KIND of
    delivery (that is why they share this function); they are separate
    categories only so the settings panel can silence one without the
    other.

    Two deliberate departures from every other surface here:

    - **It reaches a screen you are looking at** (`presence_scope="ignore"`).
      The presence skip exists because news about what someone else did is
      already visible in the open app; a reminder is a MOMENT the user
      asked for, and the open app has no way to announce it — swallowing it
      because a tab happened to be focused is exactly the failure the
      feature exists to prevent.
    - **Push only, no email.** The email outbox coalesces and holds back on
      away/cooldown rules tuned for other-people's-activity; a reminder
      delivered an unknown number of minutes late is not a reminder.

    `team_id` is the team of the thing being reminded about (the same one
    its inbox card is filed under); see `_queue_push`.
    """
    if not recipient_id:
        return
    rid = str(recipient_id)
    actor = copy.copy(actor)  # read later, on the pool

    def _send():
        if not push_configured():
            return
        try:
            _queue_push(
                recipient_id=rid,
                category=category,
                title=title,
                body=body,
                url=url,
                tag=tag,
                actor=actor,
                presence_scope="ignore",
                team_id=team_id,
            )
        except Exception as exc:  # noqa: BLE001 — never break the caller
            logger.warning("[webpush] reminder push error for %s: %s", rid, exc)

    transaction.on_commit(lambda: _off_request("reminder", _send))


def schedule_push_to_user(
    *,
    recipient_id,
    category,
    title,
    url,
    actor=None,
    tag=None,
    presence_scope="device",
    team_id=None,
) -> None:
    """Defer a one-off notification (push + email enqueue) to a single
    user not backed by an Activity or InboxItems row (e.g. the GM-join
    approval notice to the requester). Fires after commit; never raises.

    `tag` names the event. When it also files an Inbox item, pass `inbox:<item_id>`: an open page
    recognises the push by that tag and raises no second card (MIP-3654).

    `presence_scope` and `team_id` are forwarded to `_queue_push` — see its
    docstring. Notices about something the user started themselves want
    `"user"`; a notice about a team's affairs should name that team."""
    if not recipient_id:
        return
    rid = str(recipient_id)
    actor = copy.copy(actor)  # read later, on the pool
    resolved_tag = tag or f"{category}:{rid}"

    def _send():
        if not push_configured():
            return
        try:
            _queue_push(
                recipient_id=rid,
                category=category,
                title=title,
                body="",
                url=url,
                tag=resolved_tag,
                actor=actor,
                presence_scope=presence_scope,
                team_id=team_id,
            )
        except Exception as exc:  # noqa: BLE001 — never break the caller
            logger.warning("[webpush] user push error for %s: %s", rid, exc)

    def _run():
        # Email whether or not Web Push is set up: it has its own transport.
        from origin.services.email_enqueue import enqueue_email_to_user

        enqueue_email_to_user(recipient_id=rid, category=category, title=title, url=url)
        _off_request("user", _send)

    transaction.on_commit(_run)


def dispatch_push_for_message(message, recipient_ids) -> None:
    """Plain-message web push to away channel members. PUSH ONLY — no
    Activity rows (plain messages aren't added to the activity feed; that
    stays focused on mentions / reactions / comments). Gated by the
    `chats` category (coarse `enable_chats`), per-chat mute, and presence.
    The push `tag` is the channel id, so a burst of messages in one chat
    collapses into a single (updating) notification rather than N cards.
    """
    if message is None or not recipient_ids or not push_configured():
        return
    channel = message.channel
    if channel is None:
        return
    sender_name = getattr(message.sender, "username", None) or "Someone"
    if channel.kind == ChannelKind.DM:
        title = sender_name
    else:
        title = f"{sender_name} in {getattr(channel, 'title', '') or 'a chat'}"
    body = _words_of(message)
    url = _thread_url(_chat_url(channel), message)
    tag = f"chats:{channel.id}"
    together = badges_of((rid, getattr(channel, "team_id", None)) for rid in recipient_ids)
    for rid in recipient_ids:
        try:
            rid = str(rid)
            if is_chat_muted(rid, channel.id):
                continue
            _queue_push(
                recipient_id=rid,
                category="chats",
                title=title,
                body=body,
                url=url,
                tag=tag,
                actor=message.sender,
                team_id=getattr(channel, "team_id", None),
                message_id=getattr(message, "id", None),
                place=_place(channel),
                message=message,
                direct=True,
                **together,
            )
        except Exception as exc:  # noqa: BLE001 — never break the caller
            logger.warning("[webpush] message push error for %s: %s", rid, exc)


def schedule_push_for_message(message, recipient_ids) -> None:
    """Defer the plain-message fan-out (push + email enqueue) until the
    transaction commits."""
    ids = [str(r) for r in (recipient_ids or [])]
    if message is None or not ids or _quiet.get():
        return

    def _run():
        _off_request("message", dispatch_push_for_message, copy.copy(message), ids)
        from origin.services.email_enqueue import enqueue_email_for_message

        enqueue_email_for_message(message, ids)

    transaction.on_commit(_run)
