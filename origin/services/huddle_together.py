"""What is on a call for everyone to open: tasks and notes (MIP-3966).

The call keeps ids only, never a title or anything that was written: each person's app reads the
title with that person's own access. The list is short-lived, like the call, so it is in the cache.
The huddle's row is locked while it is changed, so two people's changes queue up.

Only somebody who is in the call reads or changes it: let in, not gone, and still allowed in the
chat. A person who has a token and has not been reported in yet counts as in.
"""

from __future__ import annotations

from django.conf import settings
from django.core.cache import cache
from django.db import transaction

from origin.services import huddles

MAX_ITEMS = 10
# What says which thing an item is. Who put it on the call is not part of that.
_SAME = ("kind", "id", "noteType")


def _key(huddle_id) -> str:
    return f"huddle-together:{huddle_id}"


def _is_in(huddle, user_id) -> bool:
    if not (huddles.team_has_huddles(huddle.team_id) and huddles.has_huddles(user_id)):
        return False
    mine = huddle.participants.filter(user_id=user_id, left_at__isnull=True)
    return huddles.with_allowed(mine).filter(allowed=True).exists()


def _same(a: dict, b: dict) -> bool:
    return all(a.get(name) == b.get(name) for name in _SAME)


def items(huddle_id, user_id) -> list[dict] | None:
    """What is on the call, newest first. None for somebody who is not in it."""
    huddle = huddles.Huddle.objects.filter(pk=huddle_id, ended_at__isnull=True).first()
    if huddle is None or not _is_in(huddle, user_id):
        return None
    return cache.get(_key(huddle.pk), [])


@transaction.atomic
def _change(huddle_id, user_id, item: dict, *, keep: bool) -> list[dict] | None:
    huddle = huddles._locked(huddle_id)
    if huddle is None or not _is_in(huddle, user_id):
        return None
    listed = [other for other in cache.get(_key(huddle.pk), []) if not _same(other, item)]
    if keep:
        listed = [{**item, "sharedBy": str(user_id)}, *listed][:MAX_ITEMS]
    cache.set(_key(huddle.pk), listed, (settings.HUDDLES_MAX_CALL_HOURS + 1) * 60 * 60)
    # The people in the call read the list again when they hear that the call changed. With nobody
    # reported in yet there is nobody to tell, and "nobody is in it" would end the chat's marker.
    if people := huddles._people(huddle):
        huddles.push_huddle(huddles.UPDATED, huddle, people)
    return listed


def put(huddle_id, user_id, item: dict) -> list[dict] | None:
    """Put a task or note on the call, first in the list. None for somebody who is not in it."""
    return _change(huddle_id, user_id, item, keep=True)


def take_off(huddle_id, user_id, item: dict) -> list[dict] | None:
    """Take it off the call. None for somebody who is not in it."""
    return _change(huddle_id, user_id, item, keep=False)
