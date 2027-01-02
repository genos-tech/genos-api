from origin.services.mention_extractor import AI_APP_MENTION_ID, table_cells


class extractMentionedUsers:
    """BlockNote-body walker for the Django side. Originally only
    collected `type: "mention"` user ids; extended to also collect
    `type: "mentionGroup"` group ids so the task-body save path can
    fan-out group mentions to their members (see
    `resolve_group_members` below)."""

    def __init__(self):
        self.mentioned_user_ids = set()
        self.mentioned_group_ids = set()

    def _check(self, content):
        for c in content:
            if not isinstance(c, dict):
                continue
            t = c.get("type")
            if t == "mention":
                uid = (c.get("props") or {}).get("userId")
                # The "AI app" mention is no person (MIP-4335).
                if uid and uid != AI_APP_MENTION_ID:
                    self.mentioned_user_ids.add(uid)
            elif t == "mentionGroup":
                gid = (c.get("props") or {}).get("groupId")
                if gid is not None:
                    # Coerce to string to dedupe with whatever the
                    # frontend wrote (BlockNote stores prop values as
                    # strings even when numeric).
                    self.mentioned_group_ids.add(str(gid))

    def extract(self, message):
        # A body is a list of blocks. Anything else holds no mention; a number or `true`
        # was a TypeError (500) in every view that walks a body.
        if not isinstance(message, list):
            return
        for m in message:
            if isinstance(m, dict):
                if "content" in m and isinstance(m["content"], list):
                    self._check(m["content"])
                for nodes in table_cells(m.get("content")):
                    self._check(nodes)
                if m.get("children"):
                    self.extract(m["children"])


def resolve_group_members(group_ids, *, team_id):
    """Local (in-process) group→user resolver for Django views. Returns
    a set of user ids (str).

    Resolved for ONE team, at the moment of sending (MIP-1030): only that
    team's live groups, and only the people who are members of that team NOW.
    A group id from another team, a soft-deleted group, a malformed id, and a
    member who was added before the team check existed or has since left the
    team all drop out, so a group mention never notifies someone the team no
    longer counts as its own. `team_id` is required on purpose: a caller that
    forgets it must fail, not silently expand any team's group.

    Empty input → empty set, no query."""
    if not group_ids:
        return set()
    # Lazy imports — keep this module dependency-light for tests that only
    # need the extractor.
    from origin.models.common.mention_group_models import (
        MentionGroupMaster,
        MentionGroupMembers,
    )
    from origin.views.utils.request_validators import as_int, as_uuid

    team = as_uuid(team_id)
    # Block editors store prop values as text; a malformed one names no group.
    keys = {key for key in (as_int(g) for g in group_ids) if key is not None}
    if team is None or not keys:
        return set()
    live_groups = MentionGroupMaster.objects.filter(
        group_id__in=keys, team_id=team, is_deleted=False
    ).values("group_id")
    in_groups = MentionGroupMembers.objects.filter(group_id__in=live_groups).values_list(
        "user_id", flat=True
    )
    return people_of_team(in_groups, team_id=team)


def people_of_team(user_ids, *, team_id, include_guests=False) -> set[str]:
    """Of `user_ids`, the ones who belong to `team_id` right now, as canonical UUID strings.

    A member (a `TeamMembers` row that is not soft-deleted) or the team's owner: the owner's
    own row can be missing from `TeamMembers` in old data, and `scope_guards.is_team_member`
    counts them, so this does too. With `include_guests`, also an external collaborator (a
    `ProjectMembers` row in the team and no member row, `scope_guards.is_guest`), who is a
    legitimate person to @mention in a shared project.

    Ids that are not UUIDs, ids of no user, and people with no tie to the team drop out, so
    a hand-written `userId` in a body cannot name a stranger (MIP-1061).
    """
    from origin.models.common.team_models import TeamMaster, TeamMembers
    from origin.models.project.prj_models import ProjectMembers
    from origin.views.utils.request_validators import as_uuid

    team = as_uuid(team_id)
    wanted = {str(u) for u in (as_uuid(raw) for raw in (user_ids or ())) if u is not None}
    if team is None or not wanted:
        return set()
    found = {
        str(uid)
        for uid in TeamMembers.objects.filter(
            team_id=team, attendee_id__in=wanted, is_deleted=False
        ).values_list("attendee_id", flat=True)
    }
    found |= {
        str(uid)
        for uid in TeamMaster.objects.filter(team_id=team, owner_id__in=wanted).values_list(
            "owner_id", flat=True
        )
    }
    if include_guests:
        found |= {
            str(uid)
            for uid in ProjectMembers.objects.filter(
                team_id=team, attendee_id__in=wanted
            ).values_list("attendee_id", flat=True)
        }
    return found


def resolve_mentions(user_ids, group_ids, *, team_id) -> set[str]:
    """Everyone a body @-mentions, for `team_id`: the directly mentioned people who belong to
    the team (members, the owner, guests) plus its groups' current members (MIP-1061).

    The editor's menu only offers the team's people, but the id in a body is whatever the
    client wrote, and each id becomes a feed row and a web push carrying the text. A mention
    of a team member who is not in the project, channel or folder still goes through (that is
    how they find out it exists); a stranger does not."""
    return people_of_team(user_ids, team_id=team_id, include_guests=True) | resolve_group_members(
        group_ids, team_id=team_id
    )


def mentions_in_tables(previous_body, *, team_id) -> set[str]:
    """Everyone a table of `previous_body` mentions. A save adds them to the set it diffs
    against: tables were not read before MIP-2854, so a mention already sitting in one is in no
    stored set, and must not notify as if it were new."""
    from origin.services.mention_extractor import (
        extract_mention_group_ids,
        extract_mentioned_user_ids,
        table_nodes,
    )

    nodes = table_nodes(previous_body)
    if not nodes:
        return set()
    return resolve_mentions(
        extract_mentioned_user_ids(nodes), extract_mention_group_ids(nodes), team_id=team_id
    )


def _direct_ids(body) -> set[str]:
    """The people `body` mentions directly (no groups), as canonical UUID strings."""
    # Lazy imports, as in `resolve_group_members`.
    from origin.services.mention_extractor import extract_mentioned_user_ids
    from origin.views.utils.request_validators import as_uuid

    return {str(u) for u in map(as_uuid, extract_mentioned_user_ids(body)) if u is not None}


def mention_ids_filter(*, team_id, viewer_id, body):
    """What a response may name to `viewer_id` out of a body's expanded mentions.

    Returns a function over a list of user ids (`None` stays `None`). Someone who is not a
    member of `team_id` (a guest) sees no mention groups (MIP-1030), so a group id they, or
    anyone else, wrote into a body must not name its members back to them: only the people
    `body` mentions directly are kept. A member of the team gets the list unchanged. This is
    for responses only: what is stored and who is notified do not change.
    """
    from origin.views.utils.scope_guards import is_team_member

    if is_team_member(team_id, viewer_id):
        return lambda ids: ids
    direct = _direct_ids(body)

    def keep(ids):
        return None if ids is None else [i for i in ids if str(i) in direct]

    return keep


def mention_reader(viewer_id):
    """`mention_ids_filter` for a read that tells many bodies' mentions to one person.

    Returns `keep(ids, *, team_id, body)`: `ids` unchanged for a member of `team_id`, otherwise
    only the people `body` mentions directly. A body with no group mention costs no query;
    otherwise membership is asked once per team, so a list costs the same however long it is
    (MIP-2810)."""
    from origin.services.mention_extractor import extract_mention_group_ids
    from origin.views.utils.scope_guards import is_team_member

    member: dict[str, bool] = {}

    def keep(ids, *, team_id, body):
        if not ids or not extract_mention_group_ids(body):
            return ids
        key = str(team_id)
        if key not in member:
            member[key] = is_team_member(team_id, viewer_id)
        if member[key]:
            return ids
        direct = _direct_ids(body)
        return [i for i in ids if str(i) in direct]

    return keep


def author_mention_ids(ids, *, team_id, author_id, body):
    """The rows of a comment as its AUTHOR reads them, for the diff genos-sockets takes after an
    edit: everything stored, so a removed mention is still listed and can be deleted. An author
    who is no longer a member of `team_id` is not told who a group still in the body reaches
    (MIP-2810): they wrote those rows when they could see the group."""
    from origin.services.mention_extractor import extract_mention_group_ids
    from origin.views.utils.scope_guards import is_team_member

    group_ids = extract_mention_group_ids(body)
    if not ids or not group_ids or is_team_member(team_id, author_id):
        return ids
    hidden = resolve_group_members(group_ids, team_id=team_id) - _direct_ids(body)
    return [i for i in ids if str(i) not in hidden]


def mention_delta_for_viewer(*, team_id, viewer_id, previous_body, body, newly, current, removed):
    """The `(newly, current, removed)` lists of a save, as `viewer_id` may read them.

    A member of `team_id` gets them unchanged. For anyone else, filtering the lists is not
    enough: they are differences of the stored, group-expanded sets, so a direct mention that
    is missing from `newly` would say the person is in a group the body already named. The
    difference is taken again between the DIRECT mentions of the two bodies.
    """
    from origin.views.utils.scope_guards import is_team_member

    if is_team_member(team_id, viewer_id):
        return newly, current, removed
    # The stored set before this save, from the three lists.
    stored_before = (set(current) - set(newly)) | set(removed)
    now = set(current) & _direct_ids(body)
    before = stored_before & _direct_ids(previous_body)
    return list(now - before), list(now), list(before - now)
