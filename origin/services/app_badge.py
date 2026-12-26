"""The number on the phone app's icon, sent with a notification to the app (MIP-3487).

The app writes `useUnreadChats() + useInboxCount()` to its icon while it runs, so this is that
number for the team the app is signed in to, from the same code as the routes the app reads:

  * chats: `ChannelListView`, every kind, one per chat (`channel_views.unread_chat_count`);
  * inbox items: `InboxItemView`, news until read, a request until answered;
  * activity feed rows: `ActivityListView`, one per unread row
    (`activity_views_v3.unread_feed_count`);
  * the agents' open questions: `GET /task/questions/open/`.

What the app does to those answers is written here too: change it with genos-mobile's
`shared/chats.ts` and `shared/inbox-server.ts`.

The browser's push keeps `unread_badge`: the web app adds up other things (it groups the feed, and
leaves multi-person chats out).
"""

import logging

from django.db.models import Q

from origin.models.common.inbox_models import InboxItems
from origin.models.common.user_models import CustomUser
from origin.services import block_effects
from origin.services.direct_chat_membership import openable_team_id
from origin.services.first_month_trial_notices import KIND as TRIAL_NOTICE
from origin.services.unread_badge import open_question_count

logger = logging.getLogger(__name__)

# The item types the app files as requests (`REQUESTS` in `shared/inbox-server.ts`). Every other
# type is news to it, also one the web app treats as a request.
APP_REQUEST_TYPES = (1, 2, 3, 4, 5, 7, 8, 11)
_ANSWERED = ("approved", "rejected")


def app_badge_total(user_id, team_id) -> int | None:
    """What the phone app's icon should say for `user_id`, signed in to `team_id`, or None when it
    cannot be told (the notification then leaves the icon as it is). Never raises: a number is not
    worth a notification."""
    try:
        terms = app_badge_terms(user_id, team_id)
    except Exception:  # noqa: BLE001 — see the docstring
        logger.warning("[badge] could not count for user=%s", user_id, exc_info=True)
        return None
    return None if terms is None else sum(terms.values())


def app_badge_terms(user_id, team_id) -> dict | None:
    """The parts of the number; None when the person is in no team the app could show."""
    # Imported here, as the other services that read a view's rules do.
    from origin.views.chat.activity_views_v3 import unread_feed_count  # noqa: PLC0415
    from origin.views.chat.channel_views import unread_chat_count  # noqa: PLC0415

    team = openable_team_id(user_id, team_id) if team_id else None
    if team is None:
        return None
    return {
        "chats": unread_chat_count(CustomUser(id=user_id), str(team)),
        "items": _unread_items(user_id, team),
        "feed": unread_feed_count(user_id, str(team)),
        "questions": open_question_count(user_id, team),
    }


def _unread_items(user_id, team_id) -> int:
    """The rows of a full load of the Inbox list that the app counts."""
    listed = block_effects.shown_inbox(
        InboxItems.objects.filter(team_id=team_id, receiver_id=user_id, is_deleted=False), user_id
    )
    return (
        listed.filter(
            Q(item_type__in=APP_REQUEST_TYPES) & ~Q(request_status__in=_ANSWERED)
            | ~Q(item_type__in=APP_REQUEST_TYPES) & Q(is_read=False)
        )
        # The app shows no trial notice. (A row without a `kind` must stay.)
        .filter(Q(item_optionals__kind__isnull=True) | ~Q(item_optionals__kind=TRIAL_NOTICE))
        .count()
    )
