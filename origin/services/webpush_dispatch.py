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
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction

from origin.models.chat.unified_models import (
    ChannelKind,
)
from origin.models.common.notification_models import PushSubscription
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.services import (
    after_save,
    app_push_devices,
    block_effects,
    linked_app,
    notice_titles,
    presence,
    push_replies,
    push_rings,
    row_notice,
)
from origin.services.activity_minimal_card import (
    minimal_card_ids_failing_closed,
    notice_links_failing_open,
)
from origin.services.apns_sender import apns_configured, send_app_push, send_ring
from origin.services.app_badge import AppBadgeCounts, app_badge_total
from origin.services.app_push_message import compose, compose_number, compose_ring
from origin.services.direct_chat_membership import only_team_id, openable_team_id

# Also reached through here, where they were written before `notice` (MIP-4132).
from origin.services.notice import (  # noqa: F401
    _PREVIEW_MAX,
    PUSH,
    Silence,
    _app_family,
    _chat_url,
    _full_push_spec,
    _inbox_title,
    _note_url,
    _push_spec,
    _task_url,
    _thread_url,
    _truncate,
    _words_of,
    activity_notice,
    actor_name_of,
    chat_id_of_url,
    genos_inbox_lines,
    held_at_computer,
    inbox_item_path,
    inbox_notice,
    member_told,
    message_notice,
    unannounced,
    under_place,
)
from origin.services.unread_badge import BadgeCounts, unread_badge_total
from origin.services.v3_activity import (
    message_surface,
)
from origin.services.webpush_gating import (
    should_push,
)
from origin.services.webpush_sender import send_web_push, vapid_configured
from origin.views.utils.scope_guards import is_live_team_member

logger = logging.getLogger(__name__)

# Small pool: the only thing offloaded is the per-subscription HTTP POST to
# the push service. Bounded so a slow push service can't spawn unbounded
# threads. (Productionization: move to an RQ worker on the existing Redis.)
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="webpush")
# Apple's one kept connection sends one at a time, so one thread: a slow Apple holds up no browser.
_app_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="apns")

# The number on a phone's icon, sent alone: one that comes late would bring back what was read since.
_NUMBER_TTL_SECONDS = 10 * 60

# What a running Mac app is handed with no linked browser (MIP-3666), because its page may not raise
# it by itself: an AI answer asked for elsewhere, and, in a page from before MIP-4120, reactions and
# the Inbox items the server files. A page that raised the card already knows it by its tag or its
# activity and stays quiet. The page hears the rest live.
APP_CARD_CATEGORIES = frozenset({"reactions", "inbox", "agent_run_done"})


def _in_language_of(user_id, words: str) -> str:
    """`words` in the account's language, when they are ours to say."""
    if not notice_titles.translatable(words):
        return words
    return words.in_language(_language_of(user_id))


def _language_of(user_id) -> str | None:
    return CustomUser.objects.filter(pk=user_id).values_list("language", flat=True).first()


def push_configured() -> bool:
    """Whether this server can push at all, to browsers or to phones."""
    return vapid_configured() or apns_configured()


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
    card_place="",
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
    (`_maybe_not_on_that_screen`); a call and ``"ignore"`` come as always (`held_at_computer`:
    a huddle started in a group is no call).
    `place` (where it happened) and `message` (for a reply's thread) are for the
    phones; `card_place` leads the text of a browser or Mac card (`notice.under_place`).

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
        and held_at_computer(category, is_call=is_call)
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
    # A browser says no language: the account's, read once. A phone has its own
    # (`_queue_app_pushes`).
    language = None
    if (subs or apps) and (notice_titles.translatable(title) or notice_titles.translatable(body)):
        language = _language_of(recipient_id)
    mark = APP_MARKS.get(app_family) if isinstance(app_family, str) else None
    payload = {
        "title": notice_titles.in_language(title, language),
        "body": under_place(card_place, notice_titles.in_language(body, language))
        if subs or apps
        else body,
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
                **{
                    **words,
                    "title": notice_titles.in_language(words["title"], phone.language),
                    "body": notice_titles.in_language(words["body"], phone.language),
                },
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


# A page hears the messages and the huddles of every chat of the person, whichever team it has
# open, and shows the answer of the AI it asked.
_HEARD_FROM_EVERY_TEAM = frozenset({"chats", "thread_replies", "huddle_start", "agent_run_done"})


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
            notice = activity_notice(
                act, PUSH, minimal=act.id in minimal, task_link=links.get(act.id)
            )
            if isinstance(notice, Silence):
                continue
            _queue_push(
                recipient_id=act.recipient_id,
                category=notice.category,
                switch=notice.switch,
                title=notice.title,
                body=notice.body,
                url=notice.url,
                tag=f"{notice.category}:{act.id}",
                actor=act.actor,
                team_id=getattr(act, "team_id", None),
                app_family=notice.app_family,
                message_id=act.message_id if notice.category == "thread_replies" else None,
                place=notice.place,
                card_place=notice.card_place,
                message=None if act.id in closed else getattr(act, "message", None),
                direct=notice.direct,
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
    acts = [a for a in (activities or []) if a is not None and not unannounced(a)]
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


def dispatch_push_for_inbox_item(item, *, title: str | None = None, body: str = "") -> None:
    """Web-push the inbox item's receiver. Never raises. `title` overrides
    the item_type-derived default (used for the GM-join approval notice);
    `body` is the card's second line (empty for every item but a report)."""
    if item is None:
        return
    _push_inbox_item(item, title=title, body=body)
    # The open pages get the same words, whether or not anything can be pushed (MIP-4133). After
    # the push, so that nothing here holds it back.
    if settings.NOTICE_ON_ROWS_ENABLED:
        row_notice.send_inbox_card(item, title=title, body=body)


def _push_inbox_item(item, *, title: str | None, body: str) -> None:
    if not push_configured():
        return
    try:
        notice = inbox_notice(item, PUSH, title=title, body=body)
        if isinstance(notice, Silence):
            return
        _queue_push(
            recipient_id=item.receiver_id,
            category=notice.category,
            title=notice.title,
            body=notice.body,
            url=notice.url,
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
    title = notice_titles.fixed(title)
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
    words = message_notice(message)
    tag = f"chats:{channel.id}"
    together = badges_of((rid, getattr(channel, "team_id", None)) for rid in recipient_ids)
    for rid in recipient_ids:
        try:
            rid = str(rid)
            notice = member_told(rid, words, channel.id, PUSH)
            if isinstance(notice, Silence):
                continue
            _queue_push(
                recipient_id=rid,
                category=notice.category,
                title=notice.title,
                body=notice.body,
                url=notice.url,
                tag=tag,
                actor=message.sender,
                team_id=getattr(channel, "team_id", None),
                message_id=getattr(message, "id", None),
                place=notice.place,
                message=message,
                direct=notice.direct,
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
