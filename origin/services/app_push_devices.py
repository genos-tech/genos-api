"""The phones that get Apple push: who registered, and who can still be reached (MIP-3487).

A registration belongs to one app session and ends with it. The row is deleted with the session's
row, and `push_registrations` removes it where a session is ended and its row stays.
"""

from __future__ import annotations

import uuid

from django.db import transaction
from django.utils import timezone

from origin.models.common.app_session_models import AppSession
from origin.models.common.notification_models import AppPushDevice
from origin.services.session_auth import FAMILY_CLAIM, VERSION_CLAIM, session_is_current


def register(user, session_id, **fields) -> bool:
    """Keep what the app of this session says about itself. False when the session has ended."""
    with transaction.atomic():
        # The lock puts a registration and a sign-out of one session one after the other.
        session = (
            AppSession.objects.select_for_update(of=("self",))
            .filter(pk=session_id, user=user)
            .first()
        )
        if session is None:
            return False
        # A phone's token belongs to whoever is signed in on it now: a sign-out that never reached
        # the server leaves no notifications behind for the person before.
        others = AppPushDevice.objects.exclude(session=session)
        others.filter(token=fields["token"]).delete()
        # Both belong to one install. A row that has only this one left has an old first token.
        if fields.get("voip_token"):
            others.filter(voip_token=fields["voip_token"]).update(voip_token="")
        AppPushDevice.objects.update_or_create(
            session=session, defaults={**fields, "user": user, "is_active": True}
        )
    return True


def unregister(session_id) -> None:
    AppPushDevice.objects.filter(session_id=session_id).delete()


def reachable(user_id) -> list[AppPushDevice]:
    """The phones of this person a notification may go to now: in a session that is still open."""
    return _open(user_id=user_id)


def reachable_of(user_ids) -> list[AppPushDevice]:
    """`reachable` for many people, in one query."""
    return _open(user_id__in=user_ids)


def reachable_device(pk) -> AppPushDevice | None:
    """That phone, by the same rule. None when it is signed out or no longer registered."""
    return next(iter(_open(pk=pk)), None)


def _open(**which) -> list[AppPushDevice]:
    devices = AppPushDevice.objects.filter(
        **which,
        is_active=True,
        user__is_active=True,
        user__is_deleted=False,
        session__expires_at__gt=timezone.now(),
    ).select_related("user", "session")
    return [
        device
        for device in devices
        if session_is_current(
            device.user,
            {VERSION_CLAIM: device.session.token_version, FAMILY_CLAIM: device.session.id.hex},
        )
    ]


def end_all(user_id, *, keep_family: str = "") -> None:
    """The registrations of every sign-in of the person, except `keep_family`."""
    rows = AppPushDevice.objects.filter(user_id=user_id)
    try:
        rows = rows.exclude(session_id=uuid.UUID(keep_family))
    except ValueError:
        pass  # empty, or the family of a web sign-in that is not an app session's id
    rows.delete()
