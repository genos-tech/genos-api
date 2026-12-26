"""Ringing a chat member into a call that runs (MIP-3965).

Somebody who is in the call may ring a member of its chat who is not: the person's devices get the
ringing card (`huddle_notices`), and their open app reads the ring from the live list. What a person
has switched off, a muted chat and a block stop it without a word to the caller, and repeated rings
are limited like repeated calls (`huddle_quiet`).

Kept in the cache: losing it lets somebody be rung once more.
"""

from __future__ import annotations

import uuid

from django.conf import settings
from django.core.cache import cache
from django.db.models import Exists, OuterRef

from origin.models.chat.huddle_models import Huddle
from origin.models.common.team_models import TeamMaster
from origin.services import block_effects, huddle_notices, huddle_quiet
from origin.services.realtime_push import push_huddle_ring

# A person who was just rung in this call is not rung again for this long, whoever asks.
FLOOR_SECONDS = huddle_notices.RING_SECONDS


def floor_key(huddle_id, user_id) -> str:
    return f"huddle-ring-floor:{huddle_id}:{user_id}"


def _ring_key(huddle_id, user_id) -> str:
    return f"huddle-ring:{huddle_id}:{user_id}"


def _rung_by_key(huddle_id, user_id) -> str:
    return f"huddle-ringer:{huddle_id}:{user_id}"


def in_call(huddle_id, user_id) -> Huddle | None:
    """The running huddle, when `user_id` is in it and may be. Only they ring and see whom."""
    from origin.services import huddles  # noqa: PLC0415 - huddles imports this module

    huddle = Huddle.objects.select_related("channel").filter(pk=huddle_id, ended_at=None).first()
    if huddle is None or not huddles.team_has_huddles(huddle.team_id):
        return None
    mine = huddle.participants.filter(user_id=user_id, present=True)
    if not huddles.with_allowed(mine).filter(allowed=True).exists():
        return None
    return huddle if huddles.has_huddles(user_id) else None


def ringable(huddle, user_id) -> list[str]:
    """The members of the chat who are not in the call and could join it. One query."""
    # Imported here: these load most of the app, and that needs `huddles`, which imports this.
    from origin.services.channel_scope import chat_member_rows  # noqa: PLC0415
    from origin.views.utils.scope_guards import on_team_q  # noqa: PLC0415

    rows = chat_member_rows(huddle.channel).filter(user__is_active=True, user__is_demo=False)
    rows = rows.exclude(user_id=user_id).exclude(
        user_id__in=huddle.participants.filter(present=True).values("user_id")
    )
    only = settings.HUDDLES_ONLY_TEAMS
    if only is not None:
        teams = TeamMaster.objects.filter(pk__in=only, is_deleted=False)
        rows = rows.filter(
            Exists(teams.filter(on_team_q(OuterRef("pk"), OuterRef(OuterRef("user_id")))))
        )
    return [str(uid) for uid in rows.order_by("user_id").values_list("user_id", flat=True)]


def ring(huddle, caller_id, target_id: str) -> bool:
    """False when `target_id` is nobody who can be rung here. True otherwise, whether or not anything
    reaches them: the caller is not told what the person switched off."""
    from origin.services import huddles  # noqa: PLC0415 - huddles imports this module

    if target_id not in ringable(huddle, caller_id):
        # Somebody who came in since the list was read needs no ring.
        others = huddle.participants.filter(present=True).exclude(user_id=caller_id)
        return others.filter(user_id=target_id).exists()
    if not block_effects.without_blockers([target_id], caller_id):
        return True
    if not cache.add(floor_key(huddle.pk, target_id), 1, FLOOR_SECONDS):
        return True
    quiet = huddle_quiet.rung(huddle.channel_id, caller_id, target_id)
    cache.set(
        _ring_key(huddle.pk, target_id),
        {"id": uuid.uuid4().hex, "by": str(caller_id), "at": huddle_quiet._now(), "quiet": quiet},
        huddle_notices.RING_SECONDS,
    )
    cache.set(_rung_by_key(huddle.pk, target_id), str(caller_id), huddle_quiet._CALL_SECONDS)
    huddles.ask_again(huddle.pk, target_id)
    push_huddle_ring(target_id, str(huddle.pk))
    huddle_notices.rung(huddle.pk, target_id, str(caller_id), quiet)
    return True


def rings_for(user_id, huddle_ids) -> list[dict]:
    """Those of these running huddles that somebody is ringing the person into now."""
    keys = {_ring_key(huddle_id, user_id): str(huddle_id) for huddle_id in huddle_ids}
    found = cache.get_many(list(keys)) if keys else {}
    now = huddle_quiet._now()
    return [
        {
            "huddleId": keys[key],
            "ringId": ring["id"],
            "callerId": ring["by"],
            "ageSeconds": max(0, int(now - ring["at"])),
            "quiet": ring["quiet"],
        }
        for key, ring in found.items()
    ]


def caller_of(huddle_id, user_id) -> str | None:
    """Who last rang the person into this call, also after the ringing has stopped."""
    return cache.get(_rung_by_key(huddle_id, user_id))


def forget(huddle_id, user_id) -> None:
    """Answered or declined."""
    cache.delete_many([_ring_key(huddle_id, user_id), _rung_by_key(huddle_id, user_id)])
