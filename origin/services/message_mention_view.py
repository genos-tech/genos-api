"""Who may be told the people a chat message mentions only through a group (MIP-2809).

A guest (anyone not a member of the chat's team) sees no mention groups (MIP-1030), while
`MessageMention` holds a group's members next to the directly mentioned people. The rows,
and the notifications worked out from them, stay as they are: the difference is taken when
a message is serialised, from its own body.

Two readers:

* one known person (a REST read, an activity row): a member of the team reads every row,
  anyone else the direct mentions;
* nobody in particular (a send or edit response, which genos-sockets relays to the whole
  room, and `realtime_push.push_messages`): the direct mentions when the chat holds anyone
  who is not a member of the team, otherwise every row. This is the default, so a new
  caller that names no reader cannot leak.

So that the team's members in such a chat are still told live, genos-sockets may ask for
their copy as well (`member_copy`, MIP-2821).

A message whose body has no group mention costs no query. Otherwise the answer is asked
once per (team, reader) or per chat and kept in `cache` for the whole serialisation.
"""

from origin.services.mention_extractor import (
    extract_mention_group_ids,
    extract_mentioned_user_ids,
)
from origin.views.utils.request_validators import as_uuid


def _room_has_outsider(channel) -> bool:
    from origin.models.common.team_models import TeamMaster, TeamMembers
    from origin.services.channel_scope import chat_member_rows

    return (
        chat_member_rows(channel)
        .exclude(
            user_id__in=TeamMembers.objects.filter(
                team_id=channel.team_id, is_deleted=False
            ).values("attendee_id")
        )
        .exclude(
            user_id__in=TeamMaster.objects.filter(
                team_id=channel.team_id, owner_id__isnull=False
            ).values("owner_id")
        )
        .exists()
    )


def visible_mentions(message, mentions: list, *, viewer_id, cache: dict) -> list:
    """`mentions` (serialised rows of `message`) as `viewer_id`, or the whole room, reads them."""
    from origin.views.utils.scope_guards import is_team_member

    if not mentions or not extract_mention_group_ids(message.body):
        return mentions
    if viewer_id is None:
        key = ("room", message.channel_id)
        if key not in cache:
            cache[key] = not _room_has_outsider(message.channel)
    else:
        key = ("viewer", message.channel.team_id, str(viewer_id))
        if key not in cache:
            cache[key] = is_team_member(message.channel.team_id, viewer_id)
    if cache[key]:
        return mentions
    direct = {str(as_uuid(u)) for u in extract_mentioned_user_ids(message.body) if as_uuid(u)}
    return [m for m in mentions if str(m["mentionedUserId"]) in direct]


def member_copy(message, room_mentions: list, *, actor_id):
    """The full mentions for the members the room copy left out, or None if it left out nobody.

    `{"userIds": [...], "mentions": [...], "actor": bool}`: the team members who are mentioned
    only through a group, the `mentions[]` they read, and whether the actor is one of them.
    genos-sockets sends them their own copy instead of the room's (MIP-2821). Never built for
    an actor outside the team, so a response cannot name a group's members to a guest.
    """
    from origin.serializers.chat.unified_serializers import MessageSerializer
    from origin.services.channel_scope import chat_member_rows
    from origin.views.utils.scope_guards import is_team_member

    # The room copy already holds every (prefetched) row, as in any chat without a guest.
    if len(room_mentions) == len(message.mentions.all()):
        return None
    team_id = message.channel.team_id
    if not extract_mention_group_ids(message.body) or not is_team_member(team_id, actor_id):
        return None
    full = MessageSerializer(message, context={"mention_viewer_id": actor_id}).data["mentions"]
    in_room = {str(m["mentionedUserId"]) for m in room_mentions}
    dropped = {str(m["mentionedUserId"]) for m in full} - in_room
    if not dropped:
        return None
    # Chat members only: they are sent the message itself, and a re-sent correlation id answers
    # with the stored rows, whose people may have left since.
    in_chat = {
        str(u)
        for u in chat_member_rows(message.channel)
        .filter(user_id__in=dropped)
        .values_list("user_id", flat=True)
    }
    left_out = sorted(in_chat & _team_users(team_id, in_chat))
    if not left_out:
        return None
    return {"userIds": left_out, "mentions": full, "actor": str(actor_id) in left_out}


def _team_users(team_id, user_ids) -> set:
    """Which of `user_ids` own or belong to the team, in two queries however many there are."""
    from origin.models.common.team_models import TeamMaster, TeamMembers

    members = TeamMembers.objects.filter(
        team_id=team_id, is_deleted=False, attendee_id__in=user_ids
    ).values_list("attendee_id", flat=True)
    owners = TeamMaster.objects.filter(team_id=team_id, owner_id__in=user_ids).values_list(
        "owner_id", flat=True
    )
    return {str(u) for u in members} | {str(u) for u in owners}


def hand_over_activities(activities, *, request, team_id, body) -> bool:
    """True when the response to `request` must not carry the activity rows of this write.

    The recipients of `_v3_activities` include a mentioned group's members, so a caller who
    is not a member of `team_id` would read them there. Their rows go to genos-sockets over
    the internal push instead (each serialised for its recipient), and the response's list
    is left empty. Anyone else keeps getting them in the response. Where the internal push
    is not configured, the rows are stored and show at the recipient's next sync.

    With blocking on, the rows go only to a verified genos-sockets: who was told is not the
    caller's to read.
    """
    from origin.services import block_effects
    from origin.services.realtime_push import push_activities
    from origin.views.utils.scope_guards import is_team_member

    if not activities:
        return False
    if not block_effects.rows_for_response(request, activities):
        return True
    if not extract_mention_group_ids(body) or is_team_member(team_id, request.user.id):
        return False
    push_activities(activities)
    return True
