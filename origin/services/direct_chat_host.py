"""What the team a direct chat was started in gets, once one of the two has left it (MIP-3738).

`Channel.team` of a direct chat is its HOST team. From the time either person leaves it, what is
written in the chat is not the team's: not in its data export, and not in its reports. A later
return does not bring it back.

`closed_from` answers from when, chat by chat, out of:

  * the ended `TeamMembers` row of somebody who is not a member now;
  * the security log's `member.removed` rows, which also cover a guest's project seats and
    somebody who has since come back, for as long as the log is kept;
  * the mark `record_return` writes on the chat's messages before somebody comes back, which
    outlives the log.

Somebody who is off the team with no recorded time closes the whole chat to it, unless nothing
says they were ever on it and their team is one this team shares with (`_outsiders`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from django.db.models import Exists, F, Func, JSONField, OuterRef, Q, Value
from django.db.models.functions import Lower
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
from origin.models.project.prj_models import ProjectMembers
from origin.views.utils.scope_guards import on_team_q

#: `Message.metadata` key: `{"team": <host team id>, "since": <ISO time>}`. Only the server writes
#: it (`signals/direct_chat_signals` takes it off a new message) and no API answer carries it.
AWAY_KEY = "hostAway"


@dataclass
class _Record:
    """What is stored about one person leaving one team."""

    was_member: bool = False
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
        "attendee_id", "is_deleted", "ts_updated_at"
    )
    for user_id, ended, changed_at in rows:
        record = records[str(user_id)]
        record.was_member = True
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


def _hosted_pairs(team_id, **which):
    """`(channel id, {the two people}, when it started)` of the team's direct chats."""
    chats = Channel._base_manager.filter(team_id=team_id, kind=ChannelKind.DM)
    pairs = list(
        ChannelDirectPair.objects.filter(
            *which.get("filters", ()), channel_id__in=chats.values("id")
        ).values_list("channel_id", "user_lo", "user_hi", "channel__ts_created_at")
    )
    return [(channel, {str(lo), str(hi)}, started) for channel, lo, hi, started in pairs]


def _marked(team_id, channel_ids) -> dict:
    """`{channel id: the earliest time the marks on its messages name}`."""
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


def keeping_mark(stored: dict | None, metadata: dict | None) -> dict | None:
    """`metadata` with the mark the stored row holds, for a writer that replaces the column."""
    if stored and AWAY_KEY in stored:
        return {**(metadata or {}), AWAY_KEY: stored[AWAY_KEY]}
    return metadata


def closed_from(team_id, channel_ids=None) -> dict:
    """`{channel id: from when the chat is closed to the team}` for the team's direct chats (all of
    them, or those of `channel_ids`). A chat nobody has left is not in it."""
    filters = () if channel_ids is None else (Q(channel_id__in=list(channel_ids)),)
    pairs = _hosted_pairs(team_id, filters=filters)
    if not pairs:
        return {}
    everyone = set().union(*(people for _, people, _ in pairs))
    system = CustomUser.objects.filter(pk__in=everyone, is_system_user=True)
    everyone -= {str(pk) for pk in system.values_list("pk", flat=True)}
    on_team = _on_team(team_id, everyone)
    records = _records(team_id, everyone)
    outsiders = _outsiders(team_id, everyone - on_team)
    closed = _marked(team_id, [channel for channel, _, _ in pairs])
    for channel, people, started_at in pairs:
        times = []
        for person in people & everyone:
            at = _closed_by(
                records[person],
                away=person not in on_team,
                outsider=person in outsiders,
                started_at=started_at,
            )
            if at:
                times.append(at)
        if channel in closed:
            times.append(closed[channel])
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
    """Keep, on the messages themselves, that `user_id` was off the team, before they come back:
    on each of their direct chats the team hosts, the messages written or changed since they left,
    and the latest one. A no-op for somebody who is on the team. Call in the return's transaction.
    """
    user = str(user_id)
    pairs = _hosted_pairs(team_id, filters=(Q(user_lo=user) | Q(user_hi=user),))
    # Not a project's own account: `closed_from` does not count it either.
    if (
        not pairs
        or _on_team(team_id, [user])
        or CustomUser.objects.filter(pk=user, is_system_user=True).exists()
    ):
        return
    record = _records(team_id, [user])[user]
    outsider = user in _outsiders(team_id, [user])
    for channel, _people, started_at in pairs:
        since = _closed_by(record, away=True, outsider=outsider, started_at=started_at)
        if since is None:
            continue
        messages = Message.all_rows.filter(channel_id=channel)
        # One everybody has, so that it stays.
        latest = messages.filter(withheld=False).order_by("-seq").values("pk")[:1]
        mark = {AWAY_KEY: {"team": str(team_id), "since": since.isoformat()}}
        # A queryset update: the messages themselves have not changed.
        messages.filter(written_since(since) | Q(pk__in=latest)).exclude(
            metadata__has_key=AWAY_KEY, **{f"metadata__{AWAY_KEY}__team": str(team_id)}
        ).update(
            metadata=Func(
                F("metadata"),
                Value(mark, output_field=JSONField()),
                template="%(expressions)s",
                arg_joiner=" || ",
                output_field=JSONField(),
            )
        )
