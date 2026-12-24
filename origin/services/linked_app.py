"""The Mac app and a browser on one computer show one card (MIP-3655).

The person links a browser to the app once. While the app runs, the browser gets no push: the app
shows the card. When the app is gone, the browser's pushes come again by themselves.

* The link is kept in the person's own `ui_settings`: `{browser device id: app device id}`. The ids
  are the ones presence and push subscriptions already use. Everything here is keyed by the person
  as well, so an id of somebody else's device does nothing.
* The app says that it runs while it can show cards (`app_runs`). It is forgotten after
  `RUNNING_TTL_SECONDS`, so an app that crashed hands the cards back.
* The push dispatcher hands the app each card (`hand_to_app`) and waits a moment for its word that it
  came (`app_has_card`). Without it, the browser gets its push after all: the app may have crashed, or
  the computer fell asleep.

A cache that is away reads as "no app": the browser gets its push.
"""

from __future__ import annotations

import secrets
import time
import uuid

from django.core.cache import cache
from django.db import transaction

from origin.models.common.user_models import CustomUser
from origin.services import presence, realtime_push

SETTING = "appNotifyLinks"
MAX_LINKS = 10
RUNNING_TTL_SECONDS = presence.PRESENCE_TTL_SECONDS
# Between the click in the browser and the app's answer.
WANTED_TTL_SECONDS = 600
# "This person has the app": who does not is never shown the setting.
SEEN_TTL_SECONDS = 60 * 60 * 24 * 60
HANDED_TTL_SECONDS = 300
# How long the app may take to say that a card came. Only a dead one uses it up, and only once.
ANSWER_SECONDS = 2.5
_ANSWER_STEP_SECONDS = 0.1


def device_id_of(value) -> str:
    """The id as a client sent it, or "" when it is not one."""
    return value if isinstance(value, str) and 0 < len(value) <= 64 else ""


def _running_key(user_id, browser_id) -> str:
    return f"presence:app:{user_id}:{browser_id}"


def _wanted_key(user_id, code) -> str:
    return f"presence:app-wanted:{user_id}:{code}"


def _seen_key(user_id) -> str:
    return f"presence:app-seen:{user_id}"


def _handed_key(user_id, tag) -> str:
    return f"presence:app-card:{user_id}:{tag}"


def _has_card_key(user_id, app_id, card_id) -> str:
    return f"presence:app-has-card:{user_id}:{app_id}:{card_id}"


# ── the link ───────────────────────────────────────────────────────────


def links_of(user) -> dict[str, str]:
    """`{browser device id: app device id}`. The setting can be written by any client of the
    person's, so what is not a pair of ids is left out."""
    stored = (user.ui_settings or {}).get(SETTING) if isinstance(user.ui_settings, dict) else None
    if not isinstance(stored, dict):
        return {}
    return {b: a for b, a in stored.items() if device_id_of(b) and device_id_of(a)}


def browsers_of(user, app_id: str) -> list[str]:
    return [browser for browser, app in links_of(user).items() if app == app_id]


def _store(user, change) -> dict[str, str]:
    """Change the links under a lock: the row holds the person's other settings too."""
    with transaction.atomic():
        row = CustomUser.objects.select_for_update().get(pk=user.pk)
        links = change(links_of(row))
        settings = dict(row.ui_settings) if isinstance(row.ui_settings, dict) else {}
        if links:
            settings[SETTING] = links
        else:
            settings.pop(SETTING, None)
        row.ui_settings = settings
        row.save(update_fields=["ui_settings"])
    user.ui_settings = settings
    return links


def want_link(user, browser_id: str) -> str:
    """The browser asks. The code goes with the address that opens the app on the same computer, so
    two requests at once cannot be mixed up."""
    code = secrets.token_urlsafe(12)
    cache.set(_wanted_key(user.pk, code), browser_id, timeout=WANTED_TTL_SECONDS)
    return code


def accept_link(user, app_id: str, code: str) -> bool:
    """The app answers with the code it was opened with. False when no browser of this person asked
    with it."""
    if not code:
        return False
    browser_id = device_id_of(cache.get(_wanted_key(user.pk, code)))
    if not browser_id or browser_id == app_id:
        return False
    cache.delete(_wanted_key(user.pk, code))

    def change(links):
        kept = [(b, a) for b, a in links.items() if b != browser_id]
        # Past the limit the ones of other apps go first: a signed-out app's links are dead.
        kept.sort(key=lambda pair: pair[1] == app_id)
        return {**dict(kept[-(MAX_LINKS - 1) :]), browser_id: app_id}

    _store(user, change)
    return True


def unlink(user, device_id: str) -> None:
    """Undo it from either side: a browser its own link, the app all of its."""
    gone = [b for b, a in links_of(user).items() if device_id in (a, b)]
    if gone:
        _store(user, lambda links: {b: a for b, a in links.items() if b not in gone})
        cache.delete_many([_running_key(user.pk, b) for b in gone])


# ── the app runs ───────────────────────────────────────────────────────


def app_runs(user, app_id: str) -> bool:
    """The app is there and can show cards. True when a browser is linked to it, so it goes on
    saying so."""
    cache.set(_seen_key(user.pk), "1", timeout=SEEN_TTL_SECONDS)
    browsers = browsers_of(user, app_id)
    if browsers:
        cache.set_many(
            {_running_key(user.pk, b): app_id for b in browsers}, timeout=RUNNING_TTL_SECONDS
        )
    return bool(browsers)


def app_stopped(user, app_id: str) -> None:
    browsers = browsers_of(user, app_id)
    if browsers:
        cache.delete_many([_running_key(user.pk, b) for b in browsers])


def app_seen(user) -> bool:
    return cache.get(_seen_key(user.pk)) is not None


# ── who shows a card ───────────────────────────────────────────────────


def is_app_running(user, browser_id: str) -> bool:
    """Does the app this browser is linked to run? A signed-out app never comes back under its
    old id, so the person is offered the link again while it does not."""
    app = links_of(user).get(browser_id)
    return bool(app) and cache.get(_running_key(user.pk, browser_id)) == app


def browsers_with_app(user_id, browser_ids) -> dict[str, str]:
    """`{browser: app}` for those of these browsers that leave the card to an app that runs now. One
    that is in use does not: there the message appears inside Genos."""
    ids = [b for b in browser_ids if b]
    running = (cache.get_many([_running_key(user_id, b) for b in ids]) or {}) if ids else {}
    if not running:
        return {}
    # A report that crossed an undo can leave a key behind, so the link is what counts.
    links = links_of(CustomUser.objects.only("ui_settings").get(pk=user_id))
    return {
        b: links[b]
        for b in ids
        if links.get(b)
        and running.get(_running_key(user_id, b)) == links[b]
        and not presence.is_device_visible(user_id, b)
    }


def hand_to_app(user_id, card: dict, browsers: dict[str, str]) -> set[str]:
    """Let the apps of these browsers (`{browser: app}`) show the card. Returns the browsers whose
    app has it; the caller pushes to the others after all."""
    card_id = uuid.uuid4().hex
    # Said before it is sent: the browser asks for it (`shown_elsewhere`).
    cache.set(_handed_key(user_id, card["tag"]), "1", timeout=HANDED_TTL_SECONDS)
    waiting = set(browsers.values())
    apps = sorted(waiting)
    if realtime_push.send_app_card(user_id, {**card, "id": card_id, "apps": apps}):
        until = time.monotonic() + ANSWER_SECONDS
        while waiting:
            waiting = {
                app for app in waiting if cache.get(_has_card_key(user_id, app, card_id)) is None
            }
            if not waiting or time.monotonic() > until:
                break
            time.sleep(_ANSWER_STEP_SECONDS)
    silent = [b for b, app in browsers.items() if app in waiting]
    # Until the app speaks up again, the next cards do not wait for it.
    cache.delete_many([_running_key(user_id, b) for b in silent])
    return set(browsers) - set(silent)


def app_has_card(user, app_id: str, card_id: str) -> None:
    cache.set(_has_card_key(user.pk, app_id, card_id), "1", timeout=60)


def shown_elsewhere(user, device_id: str, tag: str = "", *, just_left: bool = False) -> bool:
    """A page is about to raise a card: does the other half of the link take care of it?

    A browser: its app runs. With `tag` only if that very card was handed to the app, for what only
    the browser itself knows (its own AI answer). `just_left`: the person left the browser a moment
    ago, so the app still leaves the card to it, unless they went to the app. The app: the person
    works in Genos in a browser that is linked to it.
    """
    app = links_of(user).get(device_id)
    if app:
        if just_left:
            return presence.is_device_visible(user.pk, app)
        if tag and cache.get(_handed_key(user.pk, tag)) is None:
            return False
        return is_app_running(user, device_id)
    return any(presence.is_device_visible(user.pk, b) for b in browsers_of(user, device_id))
