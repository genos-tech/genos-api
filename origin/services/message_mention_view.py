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


def hand_over_activities(activities, *, actor_id, team_id, body) -> bool:
    """True when `actor_id`'s response must not carry the activity rows of this write.

    The recipients of `_v3_activities` include a mentioned group's members, so a caller who
    is not a member of `team_id` would read them there. Their rows go to genos-sockets over
    the internal push instead (each serialised for its recipient), and the response's list
    is left empty. Anyone else keeps getting them in the response. Where the internal push
    is not configured, the rows are stored and show at the recipient's next sync.
    """
    from origin.services.realtime_push import push_activities
    from origin.views.utils.scope_guards import is_team_member

    if not activities or not extract_mention_group_ids(body) or is_team_member(team_id, actor_id):
        return False
    push_activities(activities)
    return True
