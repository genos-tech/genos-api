"""Whose membership of a direct chat outlives a team (MIP-3736).

A direct chat is between two people, not tenants. `Channel.team` is only the team it was started
in, its HOST team. The rule, in one place:

  * somebody who leaves the host team keeps the chat while the two still share a live team;
  * once they share none, a person who has left the host team loses it;
  * a chat with yourself is yours while you are on any live team.

Only the rows of people who LEFT the host team hang on this. Somebody who was never on it (a
guest), or is on one of its projects again, keeps the row they have.

`kept_on_leaving` answers before a departure ends the leaver's rows; `end_unshared` ends, after
one, every other row the departure left without a team to stand on; `rehome_before_purge` moves a
chat out of a team whose data is about to be deleted.
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import Q

from origin.models.chat.unified_models import (
    Activity,
    Channel,
    ChannelDirectPair,
    ChannelKind,
    ChannelMember,
)
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.search_engine.acl_dirty import mark_channels_dirty
from origin.services import change_feed, chat_drafts, huddles
from origin.services.channel_scope import departures
from origin.services.realtime_push import push_memberships_removed


def locked_pairs_of(user_id):
    """`user_id`'s direct-chat pairs, row-locked in a fixed order until the transaction ends.

    Two departures that bear on the same chat then run one after the other, and the second reads
    what the first committed: neither can keep a row on the strength of a membership the other is
    ending. Call inside a transaction, before reading any membership."""
    return list(
        ChannelDirectPair.objects.filter(Q(user_lo=user_id) | Q(user_hi=user_id))
        .order_by("channel_id")
        .select_for_update(no_key=True)
    )


def _partner(pair, user_id) -> str:
    """The other person of the pair; `user_id` themselves for a chat with yourself."""
    lo, hi = str(pair.user_lo), str(pair.user_hi)
    return hi if lo == str(user_id) else lo


def _live_teams(user_ids) -> dict[str, set[str]]:
    """`{user_id: the live teams they are on}`, by `on_team_q`: a live `TeamMembers` row, or the
    team's owner."""
    teams: dict[str, set[str]] = {str(u): set() for u in user_ids}
    member = TeamMembers.objects.filter(
        attendee_id__in=teams, is_deleted=False, team__is_deleted=False
    ).values_list("attendee_id", "team_id")
    owner = TeamMaster.objects.filter(owner_id__in=teams, is_deleted=False).values_list(
        "owner_id", "team_id"
    )
    for user_id, team_id in [*member, *owner]:
        teams[str(user_id)].add(str(team_id))
    return teams


def kept_on_leaving(team_id, user_id) -> set:
    """The ids of the direct chats started in `team_id` that stay with `user_id` when they leave
    it: the two people share another live team. Call inside the departure's transaction."""
    pairs = locked_pairs_of(user_id)
    hosted = set(
        Channel.objects.filter(id__in=[p.channel_id for p in pairs], team_id=team_id).values_list(
            "id", flat=True
        )
    )
    pairs = [p for p in pairs if p.channel_id in hosted]
    if not pairs:
        return set()
    teams = _live_teams({str(user_id), *(_partner(p, user_id) for p in pairs)})
    mine = teams[str(user_id)] - {str(team_id)}
    return {p.channel_id for p in pairs if mine & teams[_partner(p, user_id)]}


def end_unshared(user_id, *, account_deleted: bool = False) -> int:
    """End the direct-chat rows that `user_id`'s departure left without a shared team.

    Call after the departure, inside its transaction. It looks at both sides of each of their
    direct chats: the other person's row, and the leaver's own rows on chats of other teams (the
    leaver's rows on the team left are the departure's own to end). `account_deleted`: the person
    is on no team any more, and their own rows stay, as an account deletion keeps them for the
    other side. Returns how many rows ended.
    """
    from origin.services.chat_note_access import revoke_membership_roles

    pairs = {p.channel_id: p for p in locked_pairs_of(user_id)}
    if not pairs:
        return 0
    rows = list(
        ChannelMember.objects.filter(
            channel_id__in=pairs, is_deleted=False, user__is_deleted=False
        ).select_related("channel")
    )
    teams = _live_teams({str(u) for p in pairs.values() for u in (p.user_lo, p.user_hi)})
    if account_deleted:
        teams[str(user_id)] = set()
        rows = [r for r in rows if str(r.user_id) != str(user_id)]
    left = departures([r.user_id for r in rows], {r.channel.team_id for r in rows})

    lost: dict = {}  # (user id, host team id) -> the chats they lose
    with transaction.atomic():
        for row in rows:
            pair, person = pairs[row.channel_id], str(row.user_id)
            if teams[person] & teams[_partner(pair, person)]:
                continue
            if (person, str(row.channel.team_id)) not in left:
                continue
            # `save`, not a queryset update: the search ACL and change feed receivers run.
            row.is_deleted = True
            row.save(update_fields=["is_deleted", "ts_updated_at"])
            revoke_membership_roles(
                user_id=row.user_id, channel_id=row.channel_id, joined_at=row.ts_joined_at
            )
            chat_drafts.erase_for_member(row.user_id, row.channel_id)
            chat = (int(row.channel.kind), str(row.channel_id))
            lost.setdefault((person, str(row.channel.team_id)), []).append(chat)
        if lost:
            huddles.after_access_lost([person for person, _ in lost])
            push_memberships_removed(
                [
                    {"user_id": person, "team_id": team, "scope": "channel", "channels": chats}
                    for (person, team), chats in lost.items()
                ]
            )
    return sum(len(chats) for chats in lost.values())


def rehome_before_purge(team_id) -> int:
    """Move the direct chats hosted by `team_id`, whose data is about to be deleted, whose two
    people share another live team: each goes to the oldest such team, with its messages, files and
    Activity rows. The team's chat notes on it are the team's and go with the team. Returns how
    many chats moved. Call inside the purge's transaction, before anything is counted or deleted.
    """
    hosted = Channel.objects.filter(team_id=team_id, kind=ChannelKind.DM)
    pairs = list(
        ChannelDirectPair.objects.filter(channel_id__in=hosted.values("id"))
        .order_by("channel_id")
        .select_for_update(no_key=True)
    )
    if not pairs:
        return 0
    teams = _live_teams({str(u) for p in pairs for u in (p.user_lo, p.user_hi)})
    order = list(
        TeamMaster.objects.filter(
            team_id__in=set().union(*teams.values()), is_deleted=False, is_demo=False
        )
        .exclude(team_id=team_id)
        .order_by("ts_created_at", "team_id")
        .values_list("team_id", flat=True)
    )
    moves: dict = {}  # new host team -> chats
    for pair in pairs:
        shared = teams[str(pair.user_lo)] & teams[str(pair.user_hi)]
        target = next((t for t in order if str(t) in shared), None)
        if target is not None:
            moves.setdefault(target, []).append(pair.channel_id)
    for target, channel_ids in moves.items():
        # Queryset updates: the chats must not read as changed, only as filed elsewhere. The
        # search ACL mark below makes the next reindex write their chunks again.
        Channel.objects.filter(id__in=channel_ids).update(team_id=target)
        Activity.objects.filter(channel_id__in=channel_ids).update(team_id=target)
        # The stored time is about the team the chat was in.
        ChannelDirectPair.objects.filter(channel_id__in=channel_ids).update(host_left_at=None)
        mark_channels_dirty(channel_ids)
        transaction.on_commit(lambda t=target: change_feed.bump_team(t), robust=True)
    return sum(len(ids) for ids in moves.values())


def notice_team_id(channel, user_id):
    """The team to file a person's own notice about `channel` under: its host team, or, for a
    direct chat whose host team they have left, the oldest live team they still share it through."""
    if channel.kind != ChannelKind.DM or not departures([user_id], [channel.team_id]):
        return channel.team_id
    pair = ChannelDirectPair.objects.filter(channel_id=channel.id).first()
    if pair is None:
        return channel.team_id
    teams = _live_teams([pair.user_lo, pair.user_hi])
    shared = teams[str(pair.user_lo)] & teams[str(pair.user_hi)]
    oldest = (
        TeamMaster.objects.filter(team_id__in=shared)
        .order_by("ts_created_at", "team_id")
        .values_list("team_id", flat=True)
        .first()
    )
    return oldest or channel.team_id


def openable_team_ids(user_ids, team_id) -> dict:
    """`{user id: openable_team_id(user id, team_id)}`: one query, two more when somebody left."""
    ids = [str(uid) for uid in user_ids]
    left = {uid for uid, _ in departures(ids, [team_id])}
    teams = _live_teams(left) if left else {}
    return {
        uid: team_id
        if uid not in left
        else next(iter(teams[uid]))
        if len(teams[uid]) == 1
        else None
        for uid in ids
    }


def openable_team_id(user_id, team_id):
    """`team_id`, unless the person has left it: then their one live team, or None when they are
    on several or none (a count across every team of theirs)."""
    if not departures([user_id], [team_id]):
        return team_id
    return only_team_id(user_id)


def only_team_id(user_id) -> str | None:
    """The one live team of a person who is on one; None for several or none."""
    teams = _live_teams([user_id])[str(user_id)]
    return next(iter(teams)) if len(teams) == 1 else None


def mark_chats_with_team_notes(team_id, user_id) -> None:
    """Ask search to refresh the direct chats of `user_id` that have chat notes of `team_id`: who
    reads those notes follows whether the person is on that team (`channel_scope.departures`)."""
    mine = ChannelMember.objects.filter(user_id=user_id, is_deleted=False).values("channel_id")
    mark_channels_dirty(
        ChatNoteMaster.objects.filter(
            team_id=team_id, chat_type=ChannelKind.DM, channel_id__in=mine
        ).values_list("channel_id", flat=True)
    )
