"""A call on a phone's own call screen (MIP-4046).

iOS shows its call screen for a push of a kind of its own (`apns_sender.send_ring`), and starts the
closed app for it, on a locked phone too. Apple wants no second push that takes a call back: the app
has to ask. The app's session is not at hand that early, so the push brings a pass (`offer`), and the
phone gives it back to ask whether the call still rings (`state`) and to say "Not now" (`decline`).

A pass is about one call and one phone. It ends with the phone's registration, so with a sign-out,
and after `PASS_SECONDS`. It joins nothing: whoever answers does that signed in, in the app.
"""

from __future__ import annotations

import uuid

from django.core import signing

from origin.models.chat.huddle_models import Huddle, HuddleParticipant
from origin.services import app_push_devices, presence

_SALT = "app-push-ring"
# A call rings for half a minute. The rest is for a push and an answer that took their time.
PASS_SECONDS = 2 * 60

RINGS, ANSWERED, DECLINED, OVER = "rings", "answered", "declined", "over"


def may_ring(phone) -> bool:
    """Whether a call is shown on the phone's own call screen. Not on one whose app is in front: the
    app has its card for that. Not to somebody who is in a call: it would talk over that one."""
    if not phone.voip_token:
        return False
    if phone.device_id and presence.is_device_visible(str(phone.user_id), phone.device_id):
        return False
    in_a_call = HuddleParticipant.objects.filter(
        user_id=phone.user_id, present=True, huddle__ended_at=None
    )
    return not in_a_call.exists()


def offer(phone, huddle_id) -> str:
    return signing.dumps({"d": phone.pk.hex, "h": huddle_id.hex}, salt=_SALT)


def _read(given) -> tuple | None:
    """`(phone, huddle)` of a pass that still holds, while the person has huddles."""
    from origin.services import huddles  # noqa: PLC0415 - loads the app, which asks this module

    if not isinstance(given, str) or not huddles.enabled():
        return None
    try:
        said = signing.loads(given, salt=_SALT, max_age=PASS_SECONDS)
        phone_id, huddle_id = uuid.UUID(said["d"]), uuid.UUID(said["h"])
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return None
    phone = app_push_devices.reachable_device(phone_id)
    huddle = Huddle.objects.filter(pk=huddle_id).first() if phone else None
    if huddle is None or not huddles.has_huddles(phone.user_id):
        return None
    return phone, huddle


def state(given) -> str:
    """What became of the call, for the person whose phone it is."""
    from origin.services import huddles  # noqa: PLC0415 - as above
    from origin.services.channel_scope import is_chat_member  # noqa: PLC0415 - loads the app

    found = _read(given)
    if found is None:
        return OVER
    phone, huddle = found
    user_id = str(phone.user_id)
    if huddle.ended_at or not is_chat_member(huddle.channel_id, user_id):
        return OVER
    present = huddle.participants.filter(present=True).values_list("user_id", flat=True)
    there = {str(uid) for uid in present}
    if user_id in there:
        return ANSWERED
    if not there:
        return OVER
    return DECLINED if huddles.dismissed_ids(user_id, [huddle.pk]) else RINGS


def decline(given) -> bool:
    """ "Not now" on the phone's call screen, as in the app. False when nothing is there to decline."""
    from origin.services import huddles  # noqa: PLC0415 - as above

    found = _read(given)
    if found is None:
        return False
    phone, huddle = found
    return huddles.dismiss(huddle.pk, str(phone.user_id), phone.device_id)
