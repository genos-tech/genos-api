"""Push registrations end with the sign-in they were made in: browsers (Web Push) and phones.

A push carries message text, and the push service delivers it whether or not anybody is signed in.
So a sign-out ends the pushes of that browser, and whatever ends all sessions of a person ends all
their pushes. A browser that is signed in registers again by itself on its next load.

A computer that was signed out also stops keeping the person's iPhone quiet (MIP-4121).
"""

from __future__ import annotations

import logging

from origin.models.common.notification_models import PushSubscription
from origin.services import app_push_devices, presence

logger = logging.getLogger(__name__)


def end_session(user_id, family) -> None:
    """One sign-in ended. Never raises: a sign-out must go through."""
    if not user_id or not family:
        return
    try:
        presence.forget_computer(user_id)
        PushSubscription.objects.filter(user_id=user_id, session_family=family).delete()
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("push registrations of an ended session not removed")


def end_all(user_id, *, keep_family: str = "") -> None:
    """Every sign-in of the person ended, except `keep_family`. Runs in the caller's transaction."""
    presence.forget_computer(user_id)
    # A phone signed out this way keeps its session row until its next renewal.
    app_push_devices.end_all(user_id, keep_family=keep_family)
    rows = PushSubscription.objects.filter(user_id=user_id)
    if keep_family:
        rows = rows.exclude(session_family=keep_family)
    rows.delete()
