"""`list_mention_groups` read tool (MIP-2941): the team's mention groups (@design), so an AI app can
pick one by name and use its `group_id` in `manage_project_members`, `manage_note_sharing` and
`manage_mention_group`.

Every non-guest member of the team may see every group (as the app does), so this lists them all.
While group links are on for the team, each group also shows the caller's role, who may change its
members, whether that is locked, and how many places it is linked to. The linked places themselves
are named only to the group's owners and team admins, and only the ones they can see: a place they
cannot see is counted, never named. Read only, no approval.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Count

from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupMaster,
    MentionGroupMembers,
)
from origin.models.common.user_models import CustomUser
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.task_access import as_int
from origin.services import group_link_actions as actions
from origin.services import mention_group_access as access

MAX_GROUPS = 100


def _linked_places(group, ctx: ToolContext) -> dict[str, Any]:
    """The group's linked places the caller can see, and a count of the rest."""
    places, hidden = [], 0
    for link in MentionGroupLink.objects.filter(group=group).order_by("pk"):
        adapter, place = actions.load_place(
            group.team_id, ctx.user_id, link.target_type, link.target_id
        )
        if place is None:
            hidden += 1
            continue
        places.append({"type": link.target_type, "name": adapter.name(place), "role": link.role})
    out: dict[str, Any] = {"linked_places": places}
    if hidden:
        out["hidden_places"] = hidden
    return out


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if not actions.is_group_member_of_team(ctx.team_id, ctx.user_id):
        # A guest, or someone off the team: groups are a team directory.
        raise ToolForbidden("Mention groups are not available to you in this team.")
    on = access.links_enabled(ctx.team_id)
    groups = MentionGroupMaster.objects.filter(team_id=ctx.team_id, is_deleted=False)
    if args.get("group_id") not in (None, ""):
        groups = groups.filter(group_id=as_int(args.get("group_id"), "group_id"))
    query = str(args.get("query") or "").strip().lstrip("@").lower()
    if query:
        groups = groups.filter(group_name__icontains=query)
    groups = list(groups.order_by("group_name")[:MAX_GROUPS])
    counts = dict(
        MentionGroupMembers.objects.filter(group_id__in=[g.group_id for g in groups])
        .values_list("group_id")
        .annotate(n=Count("id"))
    )
    states = access.group_states(groups, ctx.user_id) if on else {}
    out_groups = []
    for g in groups:
        item: dict[str, Any] = {
            "group_id": g.group_id,
            "name": g.group_name,
            "description": g.description or "",
            "member_count": counts.get(g.group_id, 0),
        }
        if on:
            st = states[g.group_id]
            item.update(
                your_role=st["myRole"],
                members_policy=st["membersPolicy"],
                effective_policy=st["effectivePolicy"],
                locked=st["locked"],
                link_count=st["linkCount"],
            )
            if st["locked"]:
                item["lock_reason"] = st["lockReason"]
            if access.may_administer(st):
                item.update(_linked_places(g, ctx))
                names = dict(
                    CustomUser.objects.filter(
                        id__in=[r["userId"] for r in st["roles"]]
                    ).values_list("id", "username")
                )
                item["roles"] = [
                    {
                        "user_id": r["userId"],
                        "username": names.get(r["userId"]) or "",
                        "role": r["role"],
                    }
                    for r in st["roles"]
                ]
        out_groups.append(item)
    if args.get("group_id") not in (None, "") and not out_groups:
        raise ToolError(
            f"Mention group {args.get('group_id')} not found. Leave `group_id` out to list them."
        )
    return {
        "groups": out_groups,
        "links_available": on,
        "__summary__": f"{len(out_groups)} mention group(s)",
    }


LIST_MENTION_GROUPS = Tool(
    name="list_mention_groups",
    description=(
        "The team's mention groups (like @design): `group_id`, name, description and member "
        "count. Use it to turn a group's name into the `group_id` that `manage_project_members` "
        "('add_group'), `manage_note_sharing` ('share_group') and `manage_mention_group` take. "
        "`query` narrows by name; `group_id` returns one group. Where group links are on for the "
        "team it also shows the caller's role (owner, manager, admin), who may change members "
        "(`effective_policy`, `locked`) and how many places the group is linked to; a group's "
        "owners also see the places they can open and the people with roles. People in a group "
        "are not listed here: use `get_team_members` for names."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "query": {
                "type": "STRING",
                "description": "Part of a group's name, with or without the @.",
            },
            "group_id": {"type": "INTEGER", "description": "Return only this group."},
        },
        "required": [],
    },
    run=_run,
    requires_approval=False,
)
