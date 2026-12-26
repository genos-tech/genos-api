"""What the team a direct chat was started in gets, once one of the two has left it (MIP-3738).

`Channel.team` of a direct chat is its HOST team. From the time either person leaves it, what is
written in the chat is not the team's: not in its data export, and not in its reports. A later
return does not bring it back.

`closed_from` answers from when, chat by chat, out of:

  * `ChannelDirectPair.host_left_at`, written when somebody leaves (`record_departure`,
    `record_seat_ended`) and before somebody comes back (`record_return`), so it needs no message
    in the chat and outlives the security log (MIP-3741);
  * the ended `TeamMembers` row of somebody who is not a member now;
  * the security log's `member.removed` rows, which also cover a guest's project seats and
    somebody who has since come back, for as long as the log is kept.

A message's `metadata` can hold a departure too (`AWAY_KEY`). `fill_left_at` reads it into the
column; nothing else reads or writes it, and no API answer carries it.

Somebody who is off the team with no recorded time closes the whole chat to it, unless nothing
says they were ever on it and their team is one this team shares with (`_outsiders`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from django.db import transaction
from django.db.models import Exists, Min, OuterRef, Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from origin.models.chat.unified_models import (
    Channel,
    ChannelDirectPair,
    ChannelKind,
    Message,
    MessageAttachment,
)
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.models.common.team_models import ExternalGrant, TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services.direct_chat_membership import locked_pairs_of
from origin.views.utils.scope_guards import on_team_q

#: `Message.metadata` key: `{"team": <host team id>, "since": <ISO time>}`. Only the server writes
#: it (`signals/direct_chat_signals` takes it off a new message) and no API answer carries it.
AWAY_KEY = "hostAway"


@dataclass
class _Record:
    """What is stored about one person leaving one team."""

    was_member: bool = False
    row_made_at: datetime | None = None  # when their membership row was first written
    ended_at: datetime | None = None
    left: list = field(default_factory=list)  # times they left the team, by the security log
    seats_ended: list = field(default_factory=list)  # times a project seat of theirs ended


def _on_team(team_id, user_ids) -> set[str]:
    """Of `user_ids`, who is on the team now: a member, its owner, or a guest on a project seat."""
    members = TeamMembers.objects.filter(
        team_id=team_id, attendee_id__in=user_ids, is_deleted=False
    ).values_list("attendee_id", flat=True)
    owner = TeamMaster.objects.filter(team_id=team_id, owner_id__in=user_ids).values_list(
        "owner_id", flat=True
    )
    guests = ProjectMembers.objects.filter(
        project__team_id=team_id, attendee_id__in=user_ids
    ).values_list("attendee_id", flat=True)
    return {str(u) for u in (*members, *owner, *guests)}


def _records(team_id, user_ids) -> dict[str, _Record]:
    records = {str(u): _Record() for u in user_ids}
    rows = TeamMembers.objects.filter(team_id=team_id, attendee_id__in=user_ids).values_list(
        "attendee_id", "is_deleted", "ts_created_at", "ts_updated_at"
    )
    for user_id, ended, made_at, changed_at in rows:
        record = records[str(user_id)]
        record.was_member = True
        record.row_made_at = made_at
        if ended:
            record.ended_at = changed_at
    events = (
        SecurityEvent.objects.annotate(person=Lower("target_id"))
        .filter(
            action=SecurityAction.MEMBER_REMOVED,
            team_id=team_id,
            target_type="user",
            person__in=list(records),
        )
        .values_list("person", "ts_created_at", "metadata")
    )
    for person, at, metadata in events:
        # A project's row names its project, with a `scope` or without; a chat's has its own
        # `scope`; the team's has neither or says "team".
        metadata = metadata or {}
        if "project_id" in metadata:
            records[person].seats_ended.append(at)
        elif metadata.get("scope") in (None, "team"):
            records[person].left.append(at)
    return records


def _outsiders(team_id, user_ids) -> set[str]:
    """Of `user_ids`, who is in a team this one shares something with, or has: they can have a
    direct chat here without ever having been on the team."""
    teams = ExternalGrant.objects.filter(owner_team_id=team_id).values("guest_team_id")
    members = TeamMembers.objects.filter(
        team_id__in=teams, attendee_id__in=user_ids, is_deleted=False
    ).values_list("attendee_id", flat=True)
    owners = TeamMaster.objects.filter(team_id__in=teams, owner_id__in=user_ids).values_list(
        "owner_id", flat=True
    )
    return {str(u) for u in (*members, *owners)}


def _closed_by(
    record: _Record, *, away: bool, outsider: bool, started_at: datetime
) -> datetime | None:
    """From when a chat started at `started_at` is closed to the team because of this person."""
    times = [at for at in record.left if at >= started_at]
    # An ended row stands while the person is only a guest, whatever the log still holds.
    if record.ended_at and record.ended_at >= started_at:
        times.append(record.ended_at)
    if away:
        # With no membership ending during the chat, they were in it as a guest.
        if not record.was_member or not times:
            times += [at for at in record.seats_ended if at >= started_at]
        if not times and not outsider:
            return started_at
    return min(times, default=None)


def _of(user_id) -> Q:
    """The direct-chat pairs `user_id` is one of."""
    return Q(user_lo=user_id) | Q(user_hi=user_id)


def _hosted_pairs(team_id, **which):
    """`(channel id, {the two people}, when it started, its `host_left_at`)` of the team's direct
    chats."""
    chats = Channel._base_manager.filter(team_id=team_id, kind=ChannelKind.DM)
    pairs = list(
        ChannelDirectPair.objects.filter(
            *which.get("filters", ()), channel_id__in=chats.values("id")
        ).values_list("channel_id", "user_lo", "user_hi", "channel__ts_created_at", "host_left_at")
    )
    return [(channel, {str(lo), str(hi)}, *times) for channel, lo, hi, *times in pairs]


def _close_from(channel_ids, since: datetime) -> None:
    """Set these chats' `host_left_at` to `since`, keeping an earlier one."""
    ChannelDirectPair.objects.filter(
        Q(host_left_at__isnull=True) | Q(host_left_at__gt=since), channel_id__in=channel_ids
    ).update(host_left_at=since)


def _close_for(user_id, channel_ids, since: datetime) -> None:
    """`_close_from` for a departure or a return of `user_id`'s: their pairs are row-locked first,
    in the order every departure takes them."""
    with transaction.atomic():
        locked_pairs_of(user_id)
        _close_from(channel_ids, since)


def _is_system_user(user_id) -> bool:
    """A project's own account, which `closed_from` does not count."""
    return CustomUser.objects.filter(pk=user_id, is_system_user=True).exists()


def closed_from(team_id, channel_ids=None) -> dict:
    """`{channel id: from when the chat is closed to the team}` for the team's direct chats (all of
    them, or those of `channel_ids`). A chat nobody has left is not in it."""
    filters = () if channel_ids is None else (Q(channel_id__in=list(channel_ids)),)
    pairs = _hosted_pairs(team_id, filters=filters)
    if not pairs:
        return {}
    everyone = set().union(*(people for _, people, _, _ in pairs))
    system = CustomUser.objects.filter(pk__in=everyone, is_system_user=True)
    everyone -= {str(pk) for pk in system.values_list("pk", flat=True)}
    on_team = _on_team(team_id, everyone)
    records = _records(team_id, everyone)
    outsiders = _outsiders(team_id, everyone - on_team)
    closed = {}
    for channel, people, started_at, left_at in pairs:
        times = [left_at] if left_at else []
        for person in people & everyone:
            at = _closed_by(
                records[person],
                away=person not in on_team,
                outsider=person in outsiders,
                started_at=started_at,
            )
            if at:
                times.append(at)
        if times:
            closed[channel] = min(times)
    return closed


def written_since(since: datetime) -> Q:
    """The messages written, changed, deleted or given a file at or after `since`."""
    later_file = MessageAttachment.all_rows.filter(message=OuterRef("pk"), ts_created_at__gte=since)
    return (
        Q(ts_sent_at__gte=since)
        | Q(edited_at__gte=since)
        | Q(deleted_at__gte=since)
        | Q(Exists(later_file))
    )


def _other_team(host_id, one, other):
    """The oldest live team both are on that is not `host_id`, or None."""
    theirs = [
        set(
            TeamMaster.objects.filter(on_team_q(OuterRef("team_id"), user_id), is_deleted=False)
            .exclude(team_id=host_id)
            .values_list("team_id", flat=True)
        )
        for user_id in (one, other)
    ]
    return (
        TeamMaster.objects.filter(team_id__in=theirs[0] & theirs[1], is_demo=False)
        .order_by("ts_created_at", "team_id")
        .values_list("team_id", flat=True)
        .first()
    )


def message_report_team(message, reporter_id):
    """The team a report of `message` is filed under. The chat's team, except for a direct chat
    its host team no longer gets: then another team both are on, or None (Genos support)."""
    chat = message.channel
    if chat.kind != ChannelKind.DM:
        return chat.team_id
    since = closed_from(chat.team_id, [chat.pk]).get(chat.pk)
    if since is None:
        return chat.team_id
    if (
        _on_team(chat.team_id, [reporter_id])
        and not Message.all_rows.filter(written_since(since), pk=message.pk).exists()
    ):
        return chat.team_id
    pair = _hosted_pairs(chat.team_id, filters=(Q(channel_id=chat.pk),))
    if not pair:
        return None
    reporter = str(reporter_id)
    partner = next(iter(pair[0][1] - {reporter}), reporter)
    return _other_team(chat.team_id, reporter, partner)


def person_report_team(team_id, reporter_id, person_id):
    """The team a report of a person, made from `team_id`, is filed under. Somebody who has left
    the team and still has a direct chat with that person there: another team both are on."""
    pair = Q(user_lo=reporter_id, user_hi=person_id) | Q(user_lo=person_id, user_hi=reporter_id)
    if not _hosted_pairs(team_id, filters=(pair,)) or _on_team(team_id, [reporter_id]):
        return team_id
    return _other_team(team_id, reporter_id, person_id)


def seat_coming(team_id, user_id) -> bool:
    """Before `user_id` takes a new project seat on the team: record the return when this seat is
    what brings them back. Answers whether they ever ended a membership of the team. One query
    unless there is something to record, since seats are taken in bulk."""
    user = str(user_id)
    membership = TeamMembers.objects.filter(team_id=team_id, attendee_id=user)
    row = (
        TeamMaster.objects.filter(team_id=team_id)
        .annotate(
            left=Exists(membership.filter(is_deleted=True)),
            member=Exists(membership.filter(is_deleted=False)),
            seated=Exists(
                ProjectMembers.objects.filter(project__team_id=team_id, attendee_id=user)
            ),
            chats=Exists(
                ChannelDirectPair.objects.filter(
                    Q(user_lo=user) | Q(user_hi=user), channel__team_id=team_id
                )
            ),
        )
        .values_list("owner_id", "left", "member", "seated", "chats")
        .first()
    )
    if row is None:
        return False
    owner_id, left, member, seated, chats = row
    if chats and not (member or seated or str(owner_id) == user):
        record_return(team_id, user)
    return left


def record_return(team_id, user_id) -> None:
    """Before `user_id` comes back onto the team, keep on their direct chats the team hosts from
    when they were off it. A no-op for somebody who is on the team. Call in the return's
    transaction."""
    user = str(user_id)
    pairs = _hosted_pairs(team_id, filters=(_of(user),))
    if not pairs or _on_team(team_id, [user]) or _is_system_user(user):
        return
    record = _records(team_id, [user])[user]
    outsider = user in _outsiders(team_id, [user])
    for channel, _people, started_at, _left_at in pairs:
        since = _closed_by(record, away=True, outsider=outsider, started_at=started_at)
        if since:
            _close_for(user, [channel], since)


def record_departure(team_id, user_id) -> None:
    """`user_id`'s membership of the team ends now: keep that on their direct chats the team
    hosts. Call in the departure's transaction."""
    channels = [row[0] for row in _hosted_pairs(team_id, filters=(_of(user_id),))]
    if channels and not _is_system_user(user_id):
        _close_for(user_id, channels, timezone.now())


def record_seat_ended(project_id, user_id) -> None:
    """A project seat of `user_id`'s ends now. When nothing else holds them on the project's team,
    keep that on their direct chats the team hosts. One query unless there is something to record,
    since seats end in bulk."""
    team = ProjectMaster._base_manager.filter(pk=project_id).values("team_id")
    open_chats = list(
        ChannelDirectPair.objects.filter(
            _of(user_id),
            host_left_at__isnull=True,
            channel__kind=ChannelKind.DM,
            channel__team_id__in=team,
        ).values_list("channel_id", "channel__team_id")
    )
    if not open_chats:
        return
    if _on_team(open_chats[0][1], [user_id]) or _is_system_user(user_id):
        return
    channels = [channel for channel, _ in open_chats]
    ended_at = timezone.now()
    # Written after commit: seats of several people can end in one transaction, and their rows
    # must not all stay locked until it does.
    transaction.on_commit(lambda: _close_for(user_id, channels, ended_at), robust=True)


# -- the chats that existed before `host_left_at` (migration 0342) -------------------------------


def fill_left_at() -> None:
    """Store on every direct chat what is recorded today about one of the two having left its
    team: ended membership rows, the security log, and the `AWAY_KEY` metadata of messages. It
    writes only `host_left_at`, one chat at a time, and running it again changes nothing."""
    teams = Channel._base_manager.filter(kind=ChannelKind.DM, team_id__isnull=False)
    for team_id in list(teams.values_list("team_id", flat=True).order_by().distinct()):
        _fill_team(team_id)


def _held_then(record: _Record, first_seat: datetime | None, at: datetime) -> bool:
    """Whether what is stored shows the person on the team at `at`: a membership that had started
    and not ended, or a seat they still hold."""
    member = (
        record.row_made_at is not None
        and record.row_made_at <= at
        and (record.ended_at is None or record.ended_at > at)
    )
    return member or (first_seat is not None and first_seat <= at)


def _fill_team(team_id) -> None:
    pairs = _hosted_pairs(team_id)
    if not pairs:
        return
    everyone = set().union(*(people for _, people, _, _ in pairs))
    system = CustomUser.objects.filter(pk__in=everyone, is_system_user=True)
    everyone -= {str(pk) for pk in system.values_list("pk", flat=True)}
    on_team = _on_team(team_id, everyone)
    records = _records(team_id, everyone)
    owner = str(
        TeamMaster._base_manager.filter(team_id=team_id).values_list("owner_id", flat=True)[0]
    )
    first_seats = {
        str(user): at
        for user, at in ProjectMembers.objects.filter(
            project__team_id=team_id, attendee_id__in=everyone
        )
        .values_list("attendee_id")
        .annotate(Min("ts_created_at"))
    }
    channel_ids = [channel for channel, _, _, _ in pairs]
    marked = _marked(team_id, channel_ids)

    for channel, people, started_at, _left_at in pairs:
        times = [marked[channel]] if channel in marked else []
        for person in people & everyone:
            record = records[person]
            # `outsider=True`: only a stored time. A chat closed for want of one stays answered
            # by `closed_from`.
            at = _closed_by(
                record, away=person not in on_team, outsider=True, started_at=started_at
            )
            if at:
                times.append(at)
            if person != owner:
                # A guest who lost a seat and was on the team by nothing else stored: they were
                # off it then and have come back since.
                times += [
                    ended
                    for ended in record.seats_ended
                    if ended >= started_at
                    and not _held_then(record, first_seats.get(person), ended)
                ]
        if times:
            _close_from([channel], min(times))


def _marked(team_id, channel_ids) -> dict:
    """`{channel id: the earliest time the metadata of its messages names for the team}`."""
    rows = (
        Message.all_rows.filter(channel_id__in=channel_ids, metadata__has_key=AWAY_KEY)
        .values_list("channel_id", f"metadata__{AWAY_KEY}")
        .order_by()
        .distinct()
    )
    found: dict = {}
    for channel_id, mark in rows:
        if not isinstance(mark, dict) or mark.get("team") != str(team_id):
            continue
        since = parse_datetime(str(mark.get("since")))
        if since and (channel_id not in found or since < found[channel_id]):
            found[channel_id] = since
    return found
