"""The number on the phone app's icon, sent with a notification to the app (MIP-3487).

The app writes `useUnreadChats() + useInboxCount()` to its icon while it runs, so this is that
number for the team the app is signed in to, from the same code as the routes the app reads:

  * chats: `ChannelListView`, every kind, one per chat (`channel_views.unread_chat_counts`);
  * inbox items: `InboxItemView`, news until read, a request until answered;
  * activity feed rows: `ActivityListView`, one per unread row
    (`activity_views_v3.unread_feed_counts`);
  * the agents' open questions: `GET /task/questions/open/`.

What the app does to those answers is written here too: change it with genos-mobile's
`shared/chats.ts` and `shared/inbox-server.ts`.

Counted for everyone one notification goes to at once (`app_badge_totals`, MIP-4149), and one
person is a group of one: the rules are written once. The number of queries depends on neither the
size of the accounts nor the number of people.

The browser's push keeps `unread_badge`: the web app adds up other things (it groups the feed, and
leaves multi-person chats out).
"""

import logging
from collections import defaultdict
from typing import Any, Iterable

from django.db.models import Count, Q

from origin.models.common.inbox_models import InboxItems
from origin.services import app_push_devices, block_effects
from origin.services.direct_chat_membership import openable_team_ids
from origin.services.first_month_trial_notices import KIND as TRIAL_NOTICE
from origin.services.unread_badge import open_question_counts

logger = logging.getLogger(__name__)

# The item types the app files as requests (`REQUESTS` in `shared/inbox-server.ts`). Every other
# type is news to it, also one the web app treats as a request.
APP_REQUEST_TYPES = (1, 2, 3, 4, 5, 7, 8, 11)
_ANSWERED = ("approved", "rejected")


class AppBadgeCounts:
    """The numbers of the phones of everyone one notification goes to: counted together the first
    time one of them is needed, and not at all when no phone is told."""

    def __init__(self, user_ids: Iterable[Any]):
        self._people = {str(user_id) for user_id in user_ids}
        self._counted: dict | None = None

    def of(self, user_id, team_id) -> int | None:
        """`app_badge_total` of a phone of one of the people. Never raises either."""
        if self._counted is None:
            try:
                phones = app_push_devices.reachable_of(self._people)
                self._counted = app_badge_totals((p.user_id, p.team_id) for p in phones)
            except Exception:  # noqa: BLE001 — a number is not worth a notification
                logger.warning("[badge] could not read the phones", exc_info=True)
                self._counted = {}
        key = _key(user_id, team_id)
        if key not in self._counted:  # a phone signed in since, or they could not be read
            return app_badge_total(user_id, team_id)
        return self._counted[key]


def app_badge_total(user_id, team_id) -> int | None:
    """What the phone app's icon should say for `user_id`, signed in to `team_id`, or None when it
    cannot be told (the notification then leaves the icon as it is). Never raises: a number is not
    worth a notification."""
    return app_badge_totals([(user_id, team_id)])[_key(user_id, team_id)]


def _key(user_id, team_id) -> tuple[str, str]:
    return str(user_id), str(team_id or "")


def app_badge_totals(readers: Iterable[tuple[Any, Any]]) -> dict[tuple[str, str], int | None]:
    """`{_key(user id, team id): app_badge_total(user id, team id)}` for all `readers`. Never
    raises: None for the people of a team whose count failed."""
    asked: dict[str, set[str]] = defaultdict(set)
    for user_id, team_id in readers:
        user, team = _key(user_id, team_id)
        asked[team].add(user)
    totals: dict[tuple[str, str], int | None] = {}
    for team, users in asked.items():
        try:
            terms = _terms_for(users, team)
        except Exception:  # noqa: BLE001 — see the docstring
            logger.warning("[badge] could not count for %d people", len(users), exc_info=True)
            terms = {}
        totals |= {
            (user, team): sum(terms[user].values()) if user in terms else None for user in users
        }
    return totals


def app_badge_terms(user_id, team_id) -> dict | None:
    """The parts of the number; None when the person is in no team the app could show."""
    return _terms_for({str(user_id)}, str(team_id or "")).get(str(user_id))


def _terms_for(user_ids: set[str], team_id: str) -> dict[str, dict]:
    """The parts of the numbers of people whose phone is signed in to `team_id`. Nobody who is in
    no team the app could show."""
    # Imported here, as the other services that read a view's rules do.
    from origin.views.chat.activity_views_v3 import unread_feed_counts  # noqa: PLC0415
    from origin.views.chat.channel_views import unread_chat_counts  # noqa: PLC0415

    if not team_id:
        return {}
    together: dict[str, list[str]] = defaultdict(list)
    for user_id, team in openable_team_ids(user_ids, team_id).items():
        if team is not None:
            together[str(team)].append(user_id)
    totals: dict[str, dict] = {}
    for team, users in together.items():
        blocks = block_effects.any_blocks(users)
        terms = {
            "chats": unread_chat_counts(users, team, blocks=blocks),
            "items": _unread_items(users, team, blocks),
            "feed": unread_feed_counts(users, team, blocks=blocks),
            "questions": open_question_counts(users, team),
        }
        totals |= {
            user: {name: count.get(user, 0) for name, count in terms.items()} for user in users
        }
    return totals


def _unread_items(user_ids: list[str], team_id, blocks: bool) -> dict[str, int]:
    """The rows of a full load of each person's Inbox list that the app counts."""
    listed = InboxItems.objects.filter(team_id=team_id, receiver_id__in=user_ids, is_deleted=False)
    if blocks:
        listed = block_effects.shown_inbox_of_each(listed)
    counts = (
        listed.filter(
            Q(item_type__in=APP_REQUEST_TYPES) & ~Q(request_status__in=_ANSWERED)
            | ~Q(item_type__in=APP_REQUEST_TYPES) & Q(is_read=False)
        )
        # The app shows no trial notice. (A row without a `kind` must stay.)
        .filter(Q(item_optionals__kind__isnull=True) | ~Q(item_optionals__kind=TRIAL_NOTICE))
        .order_by()
        .values("receiver_id")
        .annotate(n=Count("pk"))
    )
    return {str(user_id): n for user_id, n in counts.values_list("receiver_id", "n")}
