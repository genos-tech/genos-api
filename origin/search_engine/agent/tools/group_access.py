"""Shared pieces for the tools that take a mention group (MIP-2941).

The rules live in `origin.services.group_link_actions` (the same functions the REST endpoints
call); this module only turns them into what a tool says. Everything here is behind the links
switch: while it is off for the caller's team every group parameter answers "not available for this
team yet" and nothing else changes.

Wording follows the genos-mcp rules: a refusal suggests the next step instead of stopping, and says
"not found" in one voice for a group or place the caller may not see.
"""

from __future__ import annotations

from typing import Any

from origin.models.common.mention_group_models import MentionGroupMaster
from origin.search_engine.agent.tools.base import ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.task_access import as_int
from origin.services import group_link_actions as actions
from origin.services import mention_group_access as access

MODES = ("once", "sync")

NOT_AVAILABLE = (
    "Inviting a mention group is not available for this team yet. Add people one at a time instead."
)


def require_links(ctx: ToolContext) -> None:
    """Refuse every group parameter while the links switch is off for the caller's team."""
    if not access.links_enabled(ctx.team_id):
        raise ToolError(NOT_AVAILABLE)


def load_group(args: dict[str, Any], ctx: ToolContext) -> MentionGroupMaster:
    """The group named by `group_id`, in the caller's team. One answer for a missing group, one in
    another team and one the caller may not use."""
    require_links(ctx)
    group_id = as_int(args.get("group_id"), "group_id")
    group = actions.load_group(ctx.user_id, group_id)
    if group is None or str(group.team_id) != ctx.team_id:
        raise ToolForbidden(
            f"Mention group {group_id} not found. Get ids from `list_mention_groups`."
        )
    return group


def choose_mode(args: dict[str, Any], group: MentionGroupMaster) -> str:
    """`once` or `sync`. A missing mode is not guessed: a link is lasting access, so the answer
    says what each choice does, with the number of people, and changes nothing."""
    mode = args.get("mode")
    if mode in MODES:
        return mode
    people = len(actions.eligible_members(group))
    if mode in (None, ""):
        raise ToolError(
            f"Choose `mode` for @{group.group_name} ({people} people now): 'once' adds them now "
            "and stops there; 'sync' links the group, so people who join or leave it later get "
            "or lose access too. Nothing was changed."
        )
    raise ToolError(f"`mode` must be 'once' or 'sync' (got {mode!r}). Nothing was changed.")


def refusal(refused: actions.GroupActionRefused, place: str) -> ToolError:
    """A refused group action, in words that say what to do next."""
    if refused.status == 404:
        return ToolForbidden(f"That group is not linked to this {place}, or it cannot be found.")
    if refused.status == 403:
        return ToolForbidden(
            f"{refused.message} You can add the people now with `mode` 'once' instead. "
            "Nothing was changed."
        )
    return ToolError(f"{refused.message} Nothing was changed.")


def via_by_user(ctx: ToolContext, target_type: str, target_id) -> dict[str, dict[str, Any]]:
    """For a place the caller is already in: per person held through a linked group,
    `{via_groups: [names], also_added_by_hand}`. Empty (and no query) while the links switch is
    off, so a roster answers exactly as it did."""
    if not access.links_enabled(ctx.team_id):
        return {}
    _, members, _ = actions.links_on_place(ctx.team_id, target_type, str(target_id))
    return {
        m["userId"]: {
            "via_groups": [f"@{v['groupName']}" for v in m["via"]],
            "also_added_by_hand": m["alsoByHand"],
        }
        for m in members
    }
