"""The number on the installed web app's icon, for the team a push is about. (The phone app's is
`app_badge`: it adds up other things.)

Sent in the Web Push payload as `badge_count`, because the service worker
has no way to compute it while the app is closed — that window is
precisely when the icon matters. With the app open the page overwrites it
from its own counts (`useAppBadge(unReadInboxItemCount +
unReadChatAndActivityCounts)` in `App.tsx`), so the two must count the
same things or the icon jumps every time the app opens or closes.

They did not. The server added up every unread inbox item of every team
(including the daily Genos digests and reminders the app files under
Activities) and every unread message of every chat of every team, so a
pile of unread digests held the icon at 121 while the open app said 0.
This module counts the terms of the app's number that have simple rules, for ONE team:

  * INBOX items still waiting: an activity until it is read (MIP-1627), a request until it is
    answered, however often it was looked at (MIP-3439; `isUnreadItem` in genos-frontend);
  * CHATS (DM, GM, PM; not MDM) with something new, one per chat, not per
    message (`countUnreadChats`, over the channel list the app builds from
    `ChannelListView`);
  * for Genos support (a staff account), the open REPORTS in their support list that are not
    already one of their Inbox rows (MIP-4301);
  * the agents' open QUESTIONS to the user, which the app counts with the Inbox (MIP-3446):
    the rows `GET /task/questions/open/` answers with (`task_questions.open_for_decider`: its
    cap, no question of a closed task), and none while `AGENT_QUESTIONS` is off.

NOT counted: the app also adds its Activity rows (the chat ones under the bell
in Chats, and the task, note and AI app ones in Inbox > Activities, MIP-4356),
which it groups by topic with rules that live in the frontend. The server does
not copy those rules (MIP-929): a second copy would drift from
the app and is logic for one client. So while the app is closed the icon
can read lower than the app does, and the app writes its own number when it
comes back to the foreground (`useAppBadge`).

The team is the one the push is about; the app shows the team the person
selected, which the server cannot know, so that is the closest it gets.
With no team (a caller that cannot name one) every term runs across all of
the person's teams: an upper bound that the app corrects when it opens (open
questions are read team by team, each with the app's cap).

Counted for everyone one notification goes to at once (`unread_badge_totals`, MIP-4129), and one
person is a group of one: the rules are written once. The number of queries depends on neither the
size of the accounts nor the number of people: for the people of one team, 1 to see who left it,
1 for the requests, 1 for what is shared with the team, 1 for the chats of each message history
window in use, at most 2 for the plans that say which (none while no plan has a window), 1 for
blocks while they are on, 2 for the reports when somebody of Genos support is among them, and with `AGENT_QUESTIONS` on 1 for the questions and 2 more when there
are any. With no team, the questions are asked per team that has one.

Best-effort: any failure returns None and the client falls back to a
local increment.
"""

import logging
import uuid
from collections import defaultdict
from datetime import timedelta
from typing import Any, Iterable

from django.conf import settings
from django.db.models import Count, Exists, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from origin.models.chat.unified_models import ChannelKind, Message, ReadCursor, main_timeline_q
from origin.models.common.inbox_models import (
    ACTIVITY_INBOX_ITEM_TYPES,
    ITEM_TYPE_CONTENT_REPORT,
    InboxItems,
)
from origin.models.common.notification_models import PushSubscription
from origin.models.common.user_models import CustomUser
from origin.models.task.task_question_models import TaskQuestion
from origin.search_engine.quota import get_message_retention_days_of
from origin.services import block_effects, report_and_block
from origin.services.channel_scope import team_scope_of_reader_q, user_channels_qs
from origin.services.direct_chat_membership import openable_team_ids

logger = logging.getLogger(__name__)

# The chat kinds the app adds up: `unReadChatCounts[1] + [2] + [3]`. A
# multi-person DM (MDM, 4) is in the chat list but not in the count.
_COUNTED_CHAT_KINDS = (ChannelKind.DM, ChannelKind.GM, ChannelKind.PM)

# The `request_status` values that mean a request was answered.
_ANSWERED_REQUESTS = ("approved", "rejected")


class BadgeCounts:
    """The numbers of everyone one notification goes to: counted together the first time one of
    them is needed, and not at all when nobody has a browser to show it."""

    def __init__(self, readers: Iterable[tuple[Any, Any]]):
        """`readers`: `(user id, the team the notification is about)`."""
        self._readers = {_key(user_id, team_id) for user_id, team_id in readers}
        self._counted: dict | None = None

    def of(self, user_id, team_id) -> int | None:
        """`unread_badge_total` of one of the readers. Never raises either."""
        if self._counted is None:
            try:
                self._counted = unread_badge_totals(self._with_a_browser())
            except Exception as exc:  # noqa: BLE001 — badge must never break push
                logger.warning("[webpush] badge readers failed: %s", exc)
                self._counted = {}
        key = _key(user_id, team_id)
        if key not in self._counted:  # a browser added since, or nobody could be counted together
            return unread_badge_total(user_id, team_id)
        return self._counted[key]

    def _with_a_browser(self) -> list:
        with_one = {
            str(user_id)
            for user_id in PushSubscription.objects.filter(
                user_id__in={user_id for user_id, _ in self._readers}, is_active=True
            ).values_list("user_id", flat=True)
        }
        return [reader for reader in self._readers if reader[0] in with_one]


def unread_badge_total(user_id, team_id=None) -> int | None:
    """What the app icon should say for `user_id` in `team_id`, or None if
    it can't be computed. Never raises — a badge is not worth failing a
    push over.

    `team_id` None counts every team of the user (see the module docstring);
    an unreadable one is treated as None.
    """
    return unread_badge_totals([(user_id, team_id)])[_key(user_id, team_id)]


def _key(user_id, team_id) -> tuple[str, str]:
    return str(user_id), str(team_id or "")


def unread_badge_totals(readers: Iterable[tuple[Any, Any]]) -> dict[tuple[str, str], int | None]:
    """`{_key(user id, team id): unread_badge_total(user id, team id)}` for all `readers`. Never
    raises: None for the people of a team whose count failed."""
    asked: dict[str, set[str]] = defaultdict(set)
    for user_id, team_id in readers:
        user, team = _key(user_id, team_id)
        asked[team].add(user)
    totals: dict[tuple[str, str], int | None] = {}
    for team, users in asked.items():
        try:
            counted = _totals_for(users, _team_uuid(team))
        except Exception as exc:  # noqa: BLE001 — badge must never break push
            logger.warning("[webpush] badge count failed for %d people: %s", len(users), exc)
            counted = {}
        totals |= {(user, team): counted.get(user) for user in users}
    return totals


def _totals_for(user_ids: set[str], team_id: str | None) -> dict[str, int]:
    """The numbers of people whose push is about `team_id`."""
    # A push about a direct chat names the team it was started in, which its reader may
    # have left (MIP-3736).
    teams = openable_team_ids(user_ids, team_id) if team_id else dict.fromkeys(user_ids)
    together: dict[str | None, list[str]] = defaultdict(list)
    for user_id, team in teams.items():
        together[team].append(user_id)
    totals: dict[str, int] = {}
    for team, users in together.items():
        blocks = block_effects.any_blocks(users)
        support: list[str] = []
        chats = _unread_chats(users, team, blocks, support)
        terms = (
            _unread_inbox(users, team, blocks),
            chats,
            _support_reports(support, team),
            open_question_counts(users, team),
        )
        totals |= {user: sum(term.get(user, 0) for term in terms) for user in users}
    return totals


def _team_uuid(team_id) -> str | None:
    if team_id is None or team_id == "":
        return None
    try:
        return str(uuid.UUID(str(team_id)))
    except (ValueError, AttributeError, TypeError):
        # A caller handed over something that is not a team. Count every
        # team (over-count) rather than none (an icon that goes dark).
        logger.warning("[webpush] badge: %r is not a team id; counting every team", team_id)
        return None


def _unread_inbox(user_ids: list[str], team_id, blocks: bool) -> dict[str, int]:
    """Live inbox items addressed to each user that still wait for them (`useInboxManagement`):
    what merely happened (a notice, the digest, a reminder, a report) until it is read, and a
    request until it is answered. Which of the two a row is follows from its type:
    `request_status` is "pending" by default, also on rows that ask nothing.
    """
    activity = Q(item_type__in=ACTIVITY_INBOX_ITEM_TYPES)
    items = InboxItems.objects.filter(
        (activity & Q(is_read=False)) | (~activity & ~Q(request_status__in=_ANSWERED_REQUESTS)),
        receiver_id__in=user_ids,
        is_deleted=False,
    )
    if team_id:
        items = items.filter(team_id=team_id)
    if blocks:
        items = block_effects.shown_inbox_of_each(items)
    counts = items.order_by().values("receiver_id").annotate(n=Count("pk"))
    return {str(user_id): n for user_id, n in counts.values_list("receiver_id", "n")}


def _support_reports(user_ids: list[str], team_id) -> dict[str, int]:
    """The reports waiting for each of these people of Genos support that are not Inbox rows of
    theirs (the app counts those once, as rows). Nothing, and no query, for everybody else."""
    if not user_ids or not report_and_block.enabled():
        return {}
    # Imported here: it pulls in the comment services, which pull in the push code.
    from origin.services import content_reports

    waiting = content_reports.waiting_for_support(user_ids)
    rows = InboxItems.objects.filter(
        receiver_id__in=user_ids, item_type=ITEM_TYPE_CONTENT_REPORT, is_deleted=False
    )
    if team_id:
        rows = rows.filter(team_id=team_id)
    in_inbox = {
        (str(receiver), str((optionals or {}).get("report_id")))
        for receiver, optionals in rows.values_list("receiver_id", "item_optionals")
    }
    return {
        user: sum((user, str(report)) not in in_inbox for report in reports)
        for user, reports in waiting.items()
    }


def open_question_counts(user_ids, team_id) -> dict[str, int]:
    """The agents' open questions each user decides, as the app counts them; users with none are
    left out."""
    if not getattr(settings, "AGENT_QUESTIONS", False):
        return {}
    # Imported here: `task_questions` pulls in the agent's tool package.
    from origin.services.task_questions import open_counts

    teams = (
        [team_id]
        if team_id
        else (
            TaskQuestion.objects.filter(decider_id__in=user_ids, answered_at__isnull=True)
            .values_list("team_id", flat=True)
            .order_by()
            .distinct()
        )
    )
    totals: dict[str, int] = defaultdict(int)
    for team in teams:
        for user_id, n in open_counts(user_ids, str(team)).items():
            totals[user_id] += n
    return dict(totals)


def _unread_chats(
    user_ids: list[str], team_id, blocks: bool, support: list[str] | None = None
) -> dict[str, int]:
    """DM/GM/PM chats the app would show each user as having something new. Those of the users
    who are Genos support are added to `support`: the same query reads each user's row.

    The chat list is `ChannelListView`: the user's live memberships,
    narrowed to the team by `team_scope_q` (so a chat another team shared
    into this one counts here, as it is listed here). A chat is new when it
    has a main-timeline, undeleted message beyond the user's main-timeline read
    cursor AND its newest such message is not the user's own: the app treats
    a chat whose last word is yours as read even when the cursor lags
    (`channelToLegacyChat`'s `latestIsSelfSent`). A thread reply makes a chat
    new only when it was also sent to the chat (MIP-2486). Only messages inside
    the reader's history window count, as in the list (MIP-3638). A chat the
    user marked unread by hand is new too, whoever wrote last, as long as it
    has such a message to show.

    One query for the people who share a history window, no loop over chats:
    every condition is a correlated subquery.
    """
    scope = team_scope_of_reader_q(team_id, reader_ref(2)) if team_id else Q()
    totals: dict[str, int] = {}
    for days, users in by_history_window(user_ids).items():
        chats = _new_chats(scope, days, blocks)
        for user_id, n, is_staff in (
            CustomUser.objects.filter(id__in=users)
            .annotate(_new=Coalesce(Subquery(chats), 0))
            .order_by()
            .values_list("id", "_new", "is_staff")
        ):
            totals[str(user_id)] = n
            if is_staff and support is not None:
                support.append(str(user_id))
    return totals


def by_history_window(user_ids: list[str]) -> dict[int | None, list[str]]:
    """`{days: the users whose plan shows them that much history}`; None for all of it."""
    plans = (settings.SEARCH_ENGINE.get("TIER_QUOTAS") or {}).values()
    if all(plan.get("message_retention_days") is None for plan in plans):
        return {None: user_ids}
    windows: dict[int | None, list[str]] = defaultdict(list)
    for user_id, days in get_message_retention_days_of(user_ids).items():
        windows[days].append(user_id)
    return windows


def reader_ref(depth: int):
    """The user being counted, as named from `depth` queries below the query over `CustomUser`."""
    ref = OuterRef("pk")
    for _ in range(depth - 1):
        ref = OuterRef(ref)
    return ref


def _new_chats(scope: Q, days: int | None, blocks: bool):
    """How many chats have something new for the user of the query around this one
    (`reader_ref`): a subquery of one row. The depth of each part: 1 the chats, 2 their messages,
    3 what is asked of a message."""
    # The cursor of the CHAT, two queries out: looked up once a chat, not once a message (MIP-2729).
    read_seq = ReadCursor.objects.filter(
        user_id=reader_ref(3), channel=OuterRef(OuterRef("pk")), thread_root__isnull=True
    ).values("last_read_message__seq")[:1]
    # "Top level" here is the main timeline: a reply also sent to the chat counts (MIP-2486).
    top_level = Message.seen_by(reader_ref(2)).filter(
        main_timeline_q(), channel=OuterRef("pk"), deleted_at__isnull=True
    )
    if days is not None:
        top_level = top_level.filter(ts_sent_at__gte=timezone.now() - timedelta(days=days))
    if blocks:
        # What a blocked person wrote is folded in the chat, and nothing to come back for.
        top_level = top_level.exclude(block_effects.blocked_by(reader_ref(3), "sender_id"))
    beyond_cursor = top_level.filter(seq__gt=Coalesce(Subquery(read_seq), 0))
    newest_sender = top_level.order_by("-seq").values("sender_id")[:1]
    marked = ReadCursor.objects.filter(
        user_id=reader_ref(2),
        channel=OuterRef("pk"),
        thread_root__isnull=True,
        marked_unread_at__isnull=False,
    )
    # A sender who has since been deleted is nobody's own message.
    not_mine = Q(_newest_sender__isnull=True) | ~Q(_newest_sender=reader_ref(1))
    # The sender test sits in the aggregate, not the WHERE clause, so the newest
    # message is looked up only for the chats that have something new: in a chat
    # with nothing inside the window that lookup would read its whole history.
    return (
        user_channels_qs(reader_ref(2))
        .select_related(None)
        .filter(scope, kind__in=_COUNTED_CHAT_KINDS)
        .annotate(_marked=Exists(marked))
        .filter(Exists(beyond_cursor) | (Q(_marked=True) & Q(Exists(top_level))))
        .annotate(_newest_sender=Subquery(newest_sender))
        .order_by()
        .values(_all=Value(1))
        .annotate(_total=Count("pk", filter=Q(_marked=True) | not_mine))
        .values("_total")
    )
