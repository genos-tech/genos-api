"""Telling people about a huddle when Genos is not in front of them (MIP-3895): the ringing card of a
direct message, the quiet card of any other chat, and the card that replaces a ring which is over.

Web Push, and Apple push to a phone whose app can join a huddle (MIP-4003). The open app rings by
itself, from the live events (`realtime_push.push_huddle`); a browser whose Genos window is in use
gets no push (`webpush_dispatch._queue_push`), and the phone app shows none while it is open. A
phone that can shows a ringing call on its own call screen (`push_rings`, MIP-4046).

- **Ringing:** only in a direct message. Held for half a minute by the push service: a ring that
  arrives later is useless.
- **Group and channel:** one card, no sound. An iPhone is not sent it while its owner works in Genos
  on a computer (MIP-4179, `notice.held_at_computer`); a ring still comes there.
- **Rung into a call** (`huddle_ring`): the ringing card for that one person, in any chat.
- **Repeated calls:** a direct message that is quiet for the person (`huddle_quiet`) gets one card,
  no sound.
- **After the ring:** the same tag, so the ringing card is replaced: "Missed huddle" when the caller
  left unanswered, a quiet line when the person answered or declined somewhere else.

A muted chat, paused notifications, the person's own switches (`huddle_ring`, `huddle_start`) and a
block stop all of these. Nothing is written into the chat.

Who was rung, and what was said already, is kept in the cache: losing it costs a second quiet
card, or a ringing card that is not replaced.
"""

from __future__ import annotations

import logging

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction

from origin.models.chat.huddle_models import Huddle
from origin.models.chat.unified_models import ChannelKind
from origin.services import after_save, block_effects, huddle_quiet, notice_titles
from origin.services.apns_sender import apns_configured
from origin.services.webpush_sender import vapid_configured

logger = logging.getLogger(__name__)

# How long a direct-message huddle rings: in the app (genos-frontend `ringing.ts`) and here.
RING_SECONDS = 30
RING, START = "huddle_ring", "huddle_start"
# The quiet card of a group is stale long before the other pushes are.
START_TTL_SECONDS = 10 * 60
# A chat tells at most once in this long about one person starting, however often they start.
TOLD_SECONDS = 15
_KEPT_SECONDS = 60 * 60

# The push is written before any page of the person is open, so its words are here, in the person's
# own language. `name` is the caller, `chat` the chat's name.
WORDS = {
    "en": {
        "ring": "{name} is calling you",
        "missed": "Missed huddle from {name}",
        "start": "{name} started a huddle",
        "with": "Huddle with {name}",
        "answered": "Answered on another device",
        "declined": "Declined on another device",
        "join": "Join",
        "not_now": "Not now",
    },
    "ja": {
        "ring": "{name}さんから着信中",
        "missed": "{name}さんからのハドルに出られませんでした",
        "start": "{name}さんがハドルを開始しました",
        "with": "{name}さんとのハドル",
        "answered": "別のデバイスで応答しました",
        "declined": "別のデバイスで断りました",
        "join": "参加",
        "not_now": "あとで",
    },
    "zh": {
        "ring": "{name} 正在呼叫你",
        "missed": "错过了 {name} 的抱团通话",
        "start": "{name} 发起了抱团通话",
        "with": "与 {name} 的抱团通话",
        "answered": "已在其他设备上接听",
        "declined": "已在其他设备上拒绝",
        "join": "加入",
        "not_now": "暂不",
    },
    "es": {
        "ring": "{name} te está llamando",
        "missed": "Huddle perdido de {name}",
        "start": "{name} inició un huddle",
        "with": "Huddle con {name}",
        "answered": "Contestado en otro dispositivo",
        "declined": "Rechazado en otro dispositivo",
        "join": "Unirse",
        "not_now": "Ahora no",
    },
    "fr": {
        "ring": "{name} vous appelle",
        "missed": "Huddle manqué de {name}",
        "start": "{name} a lancé un huddle",
        "with": "Huddle avec {name}",
        "answered": "Répondu sur un autre appareil",
        "declined": "Refusé sur un autre appareil",
        "join": "Rejoindre",
        "not_now": "Pas maintenant",
    },
    "hi": {
        "ring": "{name} आपको कॉल कर रहे हैं",
        "missed": "{name} का हडल छूट गया",
        "start": "{name} ने हडल शुरू किया",
        "with": "{name} के साथ हडल",
        "answered": "दूसरे डिवाइस पर जवाब दिया गया",
        "declined": "दूसरे डिवाइस पर मना किया गया",
        "join": "शामिल हों",
        "not_now": "अभी नहीं",
    },
    "ar": {
        "ring": "{name} يتصل بك",
        "missed": "فاتتك مكالمة هدل من {name}",
        "start": "بدأ {name} مكالمة هدل",
        "with": "مكالمة هدل مع {name}",
        "answered": "تم الرد على جهاز آخر",
        "declined": "تم الرفض على جهاز آخر",
        "join": "انضمام",
        "not_now": "ليس الآن",
    },
}


def _words(language) -> dict:
    return WORDS.get((language or "").strip().lower()[:2], WORDS["en"])


def _said(key: str, name: str | None = None) -> notice_titles.Words:
    """The line `key` about `name`, said again for each reader: a phone has its own language."""
    who = notice_titles.actor(name or "Someone")
    return notice_titles.Words(
        lambda language: _words(language)[key].format(name=notice_titles.in_language(who, language))
    )


def _rang_key(huddle_id, user_id) -> str:
    return f"huddle-rang:{huddle_id}:{user_id}"


def _acted_key(huddle_id, user_id) -> str:
    return f"huddle-acted:{huddle_id}:{user_id}"


def _rung_list_key(huddle_id) -> str:
    return f"huddle-rung-list:{huddle_id}"


def acted_on(huddle_id, user_id, device_id) -> None:
    """The device the person joined or declined with. It needs no card about that."""
    if isinstance(device_id, str) and 0 < len(device_id) <= 64:
        cache.set(_acted_key(huddle_id, user_id), device_id, START_TTL_SECONDS)


def _later(huddle_id, fn, *args) -> None:
    """Run `fn` once the huddle's change is committed, off the request: one huddle's news in order."""
    if not (vapid_configured() or apns_configured()):
        return

    def run():
        try:
            fn(huddle_id, *args)
        except Exception:  # noqa: BLE001 - a notice must never break the call
            logger.warning("huddle notice failed huddle=%s", huddle_id, exc_info=True)

    transaction.on_commit(
        lambda: after_save.submit(after_save.WEBPUSH, f"huddle:{huddle_id}", run), robust=True
    )


def started(huddle_id, starter_id) -> None:
    """The first person is in: tell the others of the chat."""
    _later(huddle_id, _tell_started, starter_id)


def rung(huddle_id, user_id, caller_id, quiet: bool) -> None:
    """Somebody in the call rings this person into it."""
    _later(huddle_id, _tell_rung, user_id, caller_id, quiet)


def nobody_left(huddle_id) -> None:
    """Nobody is in the call any more. A direct message that was never answered was missed."""
    _later(huddle_id, _tell_missed)


def answered(huddle_id, user_id) -> None:
    """The person is in the call: a ringing card on their other devices is over."""
    _later(huddle_id, _end_ring, user_id, "answered")


def declined(huddle_id, user_id) -> None:
    _later(huddle_id, _end_ring, user_id, "declined")


def _huddle(huddle_id):
    return Huddle.objects.select_related("channel").filter(pk=huddle_id).first()


def _others(channel, user_id) -> list[str]:
    """The chat's other people who have huddles and do not block `user_id`."""
    from origin.services import huddles  # noqa: PLC0415 - huddles imports this module
    from origin.services.channel_scope import chat_member_rows  # noqa: PLC0415

    ids = chat_member_rows(channel).exclude(user_id=user_id).values_list("user_id", flat=True)
    return [uid for uid in block_effects.without_blockers(ids, user_id) if huddles.has_huddles(uid)]


def _people(ids) -> dict:
    """`{id: (name, words)}` for these users."""
    rows = get_user_model().objects.filter(pk__in=ids).values_list("pk", "username", "language")
    return {str(pk): (name or "Someone", _words(language)) for pk, name, language in rows}


def _send(
    recipient_id,
    huddle,
    *,
    category,
    title,
    body,
    actor,
    card,
    ttl=None,
    urgency=None,
    skip_device=None,
    ring=None,
    together=None,
):
    # Imported here: these load most of the app, and that needs `huddles`, which imports this.
    from origin.services.webpush_dispatch import chat_url, queue_push  # noqa: PLC0415
    from origin.services.webpush_gating import is_chat_muted  # noqa: PLC0415

    channel = huddle.channel
    if is_chat_muted(recipient_id, channel.id):
        return False
    delivery = {}
    if ttl:
        delivery["ttl"] = ttl
    if urgency:
        delivery["urgency"] = urgency
    return queue_push(
        recipient_id=recipient_id,
        category=category,
        title=title,
        body=body,
        url=chat_url(channel),
        tag=f"huddle:{huddle.pk}",
        actor=actor,
        team_id=channel.team_id,
        # The service worker reads `huddle` and the action's name: join, or dismiss.
        card={
            "huddle": {"huddleId": str(huddle.pk), "channelId": str(channel.id)},
            "actions": [],
            **card,
        },
        delivery=delivery,
        skip_device=skip_device,
        # A ring in an app that has no calls could not be joined.
        is_call=True,
        ring=ring,
        # `badges_of` the people told of one thing: their icon numbers are counted together.
        **(together or {}),
    )


def _send_ring(user_id, words, huddle, actor, *, name, body, quiet) -> bool:
    """The card of one person who is called: ringing, or without sound when it is quiet."""
    actions = [{"action": "join", "title": words["join"]}]
    if quiet:
        return _send(
            user_id,
            huddle,
            category=RING,
            title=_said("start", name),
            body=body,
            actor=actor,
            card={"silent": True, "actions": actions},
            ttl=START_TTL_SECONDS,
        )
    return _send(
        user_id,
        huddle,
        category=RING,
        title=_said("ring", name),
        body=body,
        actor=actor,
        card={
            "requireInteraction": True,
            "actions": [*actions, {"action": "dismiss", "title": words["not_now"]}],
        },
        ttl=RING_SECONDS,
        urgency="high",
        ring={
            "huddle_id": huddle.pk,
            "channel_id": huddle.channel_id,
            "name": name,
            "chat": body,
        },
    )


def _tell_rung(huddle_id, user_id, caller_id, quiet: bool) -> None:
    huddle = _huddle(huddle_id)
    if huddle is None or huddle.ended_at:
        return
    actor = get_user_model().objects.filter(pk=caller_id).first()
    name = getattr(actor, "username", None) or "Someone"
    body = "" if huddle.channel.kind == ChannelKind.DM else huddle.channel.title or ""
    for uid, (_, words) in _people([user_id]).items():
        if _send_ring(uid, words, huddle, actor, name=name, body=body, quiet=quiet):
            cache.set(_rang_key(huddle.pk, uid), str(caller_id), _KEPT_SECONDS)
            rung_list = cache.get(_rung_list_key(huddle.pk), set())
            cache.set(_rung_list_key(huddle.pk), rung_list | {uid}, _KEPT_SECONDS)


def _tell_started(huddle_id, starter_id) -> None:
    huddle = _huddle(huddle_id)
    if huddle is None or huddle.ended_at:
        return
    channel = huddle.channel
    if not cache.add(f"huddle-told:{channel.id}:{starter_id}", 1, TOLD_SECONDS):
        return
    actor = get_user_model().objects.filter(pk=starter_id).first()
    name = getattr(actor, "username", None) or "Someone"
    ids = _others(channel, starter_id)
    rings = channel.kind == ChannelKind.DM
    from origin.services.webpush_dispatch import badges_of  # noqa: PLC0415 - as in `_send`

    together = badges_of((uid, channel.team_id) for uid in ids)
    for uid, (_, words) in _people(ids).items():
        if rings:
            quiet = huddle_quiet.is_quiet(huddle.pk, uid)
            if _send_ring(uid, words, huddle, actor, name=name, body="", quiet=quiet):
                cache.set(_rang_key(huddle.pk, uid), 1, _KEPT_SECONDS)
        else:
            _send(
                uid,
                huddle,
                category=START,
                title=_said("start", name),
                body=channel.title or "",
                actor=actor,
                card={"silent": True, "actions": [{"action": "join", "title": words["join"]}]},
                ttl=START_TTL_SECONDS,
                together=together,
            )


def _tell_missed(huddle_id) -> None:
    """To those who were rung and neither came nor declined: they still have the ringing card."""
    huddle = _huddle(huddle_id)
    if huddle is None:
        return
    is_direct = huddle.channel.kind == ChannelKind.DM
    rung_list = cache.get(_rung_list_key(huddle.pk), set())
    if not (is_direct or rung_list):
        return
    # Somebody is in again: they are being rung, not missed.
    if huddle.participants.filter(present=True).exists():
        return
    caller = (
        huddle.participants.filter(joined_at__isnull=False)
        .order_by("-left_at", "pk")
        .select_related("user")
        .first()
    )
    if caller is None:
        return
    others = _others(huddle.channel, caller.user_id) if is_direct else []
    # `{caller: who may be told of them now}`.
    may_tell = {}
    from origin.services.webpush_dispatch import badges_of  # noqa: PLC0415 - as in `_send`

    told = {*others, *rung_list}
    together = badges_of((uid, huddle.channel.team_id) for uid in told)
    for uid, (_, words) in _people(told).items():
        rang = cache.get(_rang_key(huddle.pk, uid))
        if not rang:
            continue
        cache.delete(_rang_key(huddle.pk, uid))
        # Somebody who was rung into the call missed the person who rang.
        actor = caller.user
        if isinstance(rang, str):
            actor = get_user_model().objects.filter(pk=rang).first() or actor
        if actor.pk not in may_tell:
            may_tell[actor.pk] = set(_others(huddle.channel, actor.pk))
        if uid not in may_tell[actor.pk]:
            continue
        _send(
            uid,
            huddle,
            category=RING,
            title=_said("missed", actor.username),
            body="",
            actor=actor,
            card={"silent": True},
            together=together,
        )


def _end_ring(huddle_id, user_id, how: str) -> None:
    """Replace the ringing card of a person who was rung, once."""
    key = _rang_key(huddle_id, user_id)
    if not cache.get(key):
        return
    cache.delete(key)
    huddle = _huddle(huddle_id)
    if huddle is None:
        return
    other = (
        huddle.participants.exclude(user_id=user_id)
        .filter(joined_at__isnull=False)
        .order_by("joined_at", "pk")
        .select_related("user")
        .first()
    )
    actor = other.user if other else None
    acted = cache.get(_acted_key(huddle_id, user_id))
    for uid in _people([user_id]):
        _send(
            uid,
            huddle,
            category=RING,
            title=_said("with", getattr(actor, "username", None)),
            body=_said(how),
            actor=actor,
            card={"silent": True},
            skip_device=acted,
        )
