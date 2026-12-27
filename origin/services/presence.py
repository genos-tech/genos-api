"""Lightweight "is Genos in use on this DEVICE?" presence,
plus "and WHICH conversation is on screen" (see `mark_viewing`).

Used to avoid sending a Web Push to a device whose app is open and
focused — it shows the in-app toast instead, so a push would be a
duplicate OS notification.

PER-DEVICE, deliberately. This was originally keyed per user, which meant
one foreground tab anywhere suppressed push to every device that user
owned: leave Genos open on your laptop and your phone goes silent
indefinitely, which is the opposite of what a phone is for. The heartbeat
and the push subscription now both carry a `device_id`, so suppression
applies only to the device actually being looked at.

One exception, across devices: while Genos is in use on a COMPUTER, the
person's iPhone stays quiet (MIP-4121; see `is_computer_in_use`).

Fed by a heartbeat the frontend sends ONLY while Genos is in use: the page
is visible AND has the focus (POST /api/v2/user/presence/heartbeat; a tab
that is only visible beside another program is not in use, MIP-3654). The
word "visible" in the names here is from before that. Read by the push
dispatcher. Backed by the shared Redis cache with a short TTL so it
self-heals: the page withdraws it a few seconds after it is left, and if it
cannot, the key expires (~PRESENCE_TTL_SECONDS), after which pushes resume.

Cache semantics are acceptable: a lost key just means a push that could
have been suppressed gets sent anyway (a card beside the in-app
toast). `DJANGO_REDIS_IGNORE_EXCEPTIONS=True`
makes a Redis outage fail-open (treated as not-visible → push sent),
which is the safe direction.

NOTE (productionization): this adds a small HTTP heartbeat distinct from
the existing socket `presence.ping`. A later iteration can fold this into
the socket layer (Flask writing the same Redis key on ping) to drop the
extra request.
"""

import re

from django.core.cache import cache

# A hidden/closed tab's heartbeat stops; the key expires after this, after
# which the user is considered "away" and eligible for push. Slightly above
# the ~45s client heartbeat interval to tolerate a missed beat.
PRESENCE_TTL_SECONDS = 90


def _key(user_id) -> str:
    return f"presence:visible:{user_id}"


def _device_key(user_id, device_id) -> str:
    return f"presence:visible:{user_id}:{device_id}"


def mark_visible(user_id, device_id: str = "") -> None:
    """Record that the user has a visible tab (call on each heartbeat).

    Writes the per-device key when the client sent a `device_id`, and
    always writes the per-user key: subscriptions registered before
    per-device presence have no device of their own, and that key is what
    still suppresses them.
    """
    cache.set_many(_visible_entries(user_id, device_id), timeout=PRESENCE_TTL_SECONDS)


def _visible_entries(user_id, device_id) -> dict:
    entries = {_key(user_id): "1"}
    if device_id:
        entries[_device_key(user_id, device_id)] = "1"
    return entries


# ── Genos is in use on a computer ──────────────────────────────────────
#
# The person's iPhone then stays quiet (MIP-4121): what happens is already on
# the screen in front of them. One key per person holds the computer that spoke
# last, so a beat writes it with its other keys and reads nothing for it, and a
# computer with no push subscription (no permission given, the Mac app) counts.
#
# With it, the team that computer has open, when its page says so (MIP-4122): the
# page shows some news of the person's other teams and not the rest, or all of it
# when it says so (MIP-4154; `webpush_dispatch._maybe_not_on_that_screen`).
#
# When the phone starts again, with the web client's timing (`presenceReporter`):
#   * another window or program: about 4 seconds; a hidden or closed tab: at once
#     (0.3 seconds), both by `clear_visible`;
#   * signed out: at once (`forget_computer`);
#   * a closed lid, a crash, no network: PRESENCE_TTL_SECONDS after the last beat.
# With two computers in use, leaving the one that spoke last also starts the
# phone, until the other one's next beat (45 seconds). A doubled notice is the
# safe direction: a missed one is not.

# A browser on Windows or a Chromebook, and Chrome, Edge, Firefox or the Mac app
# on a Mac. Left out, because their names do not tell a computer from a tablet:
# Safari on a "Macintosh" (what an iPad says too) and "Linux" (an Android tablet
# that asks for desktop pages). There the page has to say it (`PresenceHeartbeatView`);
# one that does not leaves the phone ringing.
_COMPUTER = re.compile(r"Windows NT|\bCrOS\b")
_MAC_ONLY_BROWSER = re.compile(r"\b(?:Chrome|Firefox)/")


def is_computer(user_agent: str | None) -> bool:
    """True when this User-Agent can only be a computer's."""
    said = (user_agent or "")[:512]
    if "Macintosh" in said:
        return bool(_MAC_ONLY_BROWSER.search(said))
    return bool(_COMPUTER.search(said))


def _computer_key(user_id) -> str:
    return f"presence:computer:{user_id}"


def computer_in_use(user_id) -> dict | None:
    """The computer on which Genos is this person's active window: `{"device", "team"}`, the team
    being the one it has open, "" from a page that does not say. `"all_teams": True` when the page
    also shows the Activity news of the person's other teams. None when there is none."""
    said = cache.get(_computer_key(user_id))
    # A bare device id is from before the team was kept: gone 90 seconds after the release.
    return {"device": said, "team": ""} if isinstance(said, str) else said


def is_computer_in_use(user_id) -> bool:
    """True when Genos is the active window on a computer of this person."""
    return computer_in_use(user_id) is not None


def _leave_computer(user_id, device_id) -> None:
    # Another computer that spoke since keeps it.
    if (computer_in_use(user_id) or {}).get("device") == device_id:
        cache.delete(_computer_key(user_id))


def forget_computer(user_id) -> None:
    """A sign-in of this person ended. Which computer it was is not known, so
    one that is still in use counts again from its next beat."""
    cache.delete(_computer_key(user_id))


def clear_visible(user_id, device_id: str = "") -> None:
    """Drop this device's presence immediately (tab hidden / app closed).

    Without this the TTL alone decides, which leaves a real hole on iOS:
    a backgrounded PWA has its JavaScript suspended after ~30s, so the
    page stops raising its own notifications — but the presence key lives
    for 90s, so the server keeps suppressing push. Between those two the
    user gets NOTHING. An explicit clear on `visibilitychange` closes it.

    The per-user key is only cleared when no device id is supplied: with
    one, other devices may still be visible and own that key.
    """
    if device_id:
        cache.delete(_device_key(user_id, device_id))
        _leave_computer(user_id, device_id)
    else:
        cache.delete(_key(user_id))


def has_visible_tab(user_id) -> bool:
    """True when the user has ANY visible tab within the TTL.

    Kept for the legacy fallback below — prefer `is_device_visible`.
    """
    return cache.get(_key(user_id)) is not None


def is_device_visible(user_id, device_id: str) -> bool:
    """True when THIS device reported a visible tab within the TTL.

    A subscription with no `device_id` predates per-device presence, so it
    falls back to the any-tab check rather than being pushed while the
    user is demonstrably looking at something — those rows heal as soon as
    the client re-registers, which it does on every app load.
    """
    if not device_id:
        return has_visible_tab(user_id)
    return cache.get(_device_key(user_id, device_id)) is not None


# ── which conversation is on screen ────────────────────────────────────
#
# One step finer than `mark_visible`: not just "a tab is visible" but
# "THIS conversation is the one being looked at". Used by
# `services/v3_activity` to skip the sidebar activity row for a recipient
# who is demonstrably already reading the thing that would have produced
# it — two people chatting in an open DM don't need a feed entry per
# message telling them about the conversation they are having.
#
# A surface is an opaque token minted by the frontend from the same state
# that drives its in-app toast suppression (`notificationManager`'s
# active surface), so the two rules can't drift:
#
#     channel:<channel_uuid>            main timeline of a channel
#     thread:<thread_root_message_id>   a thread pane
#     task:<task_id>                    a task preview (its comments)
#
# Keyed by (user, surface) rather than (user, device) so the read side is
# a single O(1) `cache.get` with no device enumeration, and so two devices
# open on the same conversation simply both assert the same key.
#
# The failure direction is the opposite of `mark_visible`'s and it is why
# this is deliberately conservative. A lost key there means a suppressible
# push is sent (harmless duplicate); a WRONG key here means an activity
# row is never written, and the recipient loses it for good. So: the TTL
# is short relative to how long people sit in one conversation, the
# heartbeat re-asserts it, and a device that moves away clears the surface
# it left (`_viewing_device_key` remembers which one that was) instead of
# waiting out the TTL. A Redis outage reads as "not viewing" → the row is
# written, which is the safe direction.
# The same lifetime as visibility: one beat writes both in one command (`mark_beat`).
VIEWING_TTL_SECONDS = PRESENCE_TTL_SECONDS

# Surfaces are client-supplied and become part of a cache key, so anything
# outside the token grammar above is refused: no unbounded keys, and no
# control characters or spaces (which Django's memcached key validator
# rejects outright and which would make the key unreadable in Redis).
_MAX_SURFACE_LEN = 120
_SURFACE_ALLOWED = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789:-_")


def clean_surface(surface) -> str:
    """Validate a client-supplied surface token, or `""` if unusable.

    Refuses rather than truncates: a token cut to the length cap would
    still be *a* valid key, so two different long surfaces could collide
    onto it and suppress each other's activities.
    """
    if not surface:
        return ""
    text = str(surface)
    if len(text) > _MAX_SURFACE_LEN or not set(text) <= _SURFACE_ALLOWED:
        return ""
    return text


def _viewing_key(user_id, surface) -> str:
    return f"presence:viewing:{user_id}:{surface}"


def _viewing_device_key(user_id, device_id) -> str:
    """Remembers the surface a device last asserted, so moving to another
    conversation (or closing the tab) can retract the old one immediately
    rather than leaving it suppressing activities for the rest of the TTL."""
    return f"presence:viewing-at:{user_id}:{device_id}"


def mark_viewing(user_id, surface: str, device_id: str = "") -> None:
    """Record that the user is looking at `surface`.

    An empty surface means "in the app but not in any conversation", which
    retracts whatever this device claimed before.
    """
    entries = _viewing_entries(user_id, surface, device_id)
    if entries:
        cache.set_many(entries, timeout=VIEWING_TTL_SECONDS)


def mark_beat(
    user_id,
    surface: str,
    device_id: str = "",
    *,
    computer: bool = False,
    team_id=None,
    all_teams: bool = False,
) -> None:
    """One heartbeat: `mark_visible` and `mark_viewing`, with every key it
    refreshes written together (MIP-2756). Every open tab beats about once a
    minute, and each cache command is a network hop on a held API thread.

    `computer`: the device is one. Without an id it could not be withdrawn, so
    it then does not count. `team_id`: the team it has open. `all_teams`: see `computer_in_use`."""
    entries = _visible_entries(user_id, device_id)
    if computer and device_id:
        entries[_computer_key(user_id)] = {
            "device": device_id,
            "team": str(team_id or ""),
            **({"all_teams": True} if all_teams else {}),
        }
    entries.update(_viewing_entries(user_id, surface, device_id))
    cache.set_many(entries, timeout=PRESENCE_TTL_SECONDS)


def _viewing_entries(user_id, surface, device_id) -> dict:
    """The keys that claim `surface`, still to be written. Retracts the
    surface this device claimed before FIRST, when it is another one."""
    surface = clean_surface(surface)
    if not surface:
        clear_viewing(user_id, device_id)
        return {}
    entries = {_viewing_key(user_id, surface): "1"}
    if device_id:
        previous = cache.get(_viewing_device_key(user_id, device_id))
        if previous and previous != surface:
            cache.delete(_viewing_key(user_id, previous))
        entries[_viewing_device_key(user_id, device_id)] = surface
    return entries


def clear_viewing(user_id, device_id: str = "") -> None:
    """Retract this device's claim (navigated away / tab hidden / closed).

    Needs the `device_id` to know WHICH surface to retract; without one
    there is nothing to look up and the TTL is the only backstop. That
    matches the caller: the frontend sends its device id on every beat.
    A device that claims nothing costs the one read: a tab outside any
    conversation beats this way.
    """
    if not device_id:
        return
    previous = cache.get(_viewing_device_key(user_id, device_id))
    if previous:
        cache.delete_many(
            [_viewing_key(user_id, previous), _viewing_device_key(user_id, device_id)]
        )


def is_viewing(user_id, surface: str) -> bool:
    """True when any of this user's devices reported `surface` on screen
    within the TTL."""
    surface = clean_surface(surface)
    if not surface:
        return False
    return cache.get(_viewing_key(user_id, surface)) is not None


def viewers_of(surface: str, user_ids) -> set:
    """Which of `user_ids` are looking at `surface` right now.

    One `get_many` instead of a `cache.get` per candidate: this runs on
    the message-send path, where the candidate set is every member of the
    channel.
    """
    surface = clean_surface(surface)
    ids = [str(uid) for uid in user_ids if uid]
    if not surface or not ids:
        return set()
    keys = {_viewing_key(uid, surface): uid for uid in ids}
    found = cache.get_many(list(keys))
    return {keys[key] for key in found}
