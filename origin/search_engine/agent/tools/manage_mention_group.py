"""`manage_mention_group` write tool (MIP-2941): give or take a group role, or change who may change
a mention group's members.

Roles (owner, manager) and the members policy decide who can put people into a group, and through
a linked group into places, so this changes access. On MCP (no approval card) it needs the key's
opt-in like `manage_project_members`; in the app the card names the group and the change. Only the
group's owners and team admins may, a group keeps an owner, and a group linked to a private place
cannot be loosened (the lock). It calls the same functions as the REST endpoints
(`origin.services.group_link_actions`). Not available while group links are off for the team.

Approval flow: `requires_approval=True`.
"""

from __future__ import annotations

import uuid
from typing import Any

from apis.request_id import log_failure
from origin.models.common.user_models import CustomUser
from origin.search_engine.agent.tools import group_access
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError
from origin.services import group_link_actions as actions
from origin.services import mention_group_access as access

_ACTIONS = ("set_role", "set_policy")
_ROLES = ("owner", "manager", "none")


def _set_role(args: dict[str, Any], ctx: ToolContext, group) -> dict[str, Any]:
    text = str(args.get("user_id") or "").strip()
    try:
        user_id = str(uuid.UUID(text))
    except ValueError:
        raise ToolError("`user_id` is required: a person's id from get_team_members.")
    role = args.get("role")
    if role not in _ROLES:
        raise ToolError(f"`role` must be one of {list(_ROLES)} ('none' clears it; got {role!r}).")
    username = CustomUser.objects.filter(id=user_id).values_list("username", flat=True).first()
    try:
        actions.set_member_role(ctx.user_id, group, user_id, None if role == "none" else role)
    except actions.GroupActionRefused as refused:
        raise ToolError(
            f"{refused.message} Ask one of the group's owners or a team admin. Nothing was changed."
        )
    except Exception as e:  # noqa: BLE001
        ref = log_failure("manage_mention_group set_role failed", e)
        raise ToolError(f"Failed to change the role (ref {ref}).")
    who = username or "that person"
    return {
        "group_id": group.group_id,
        "user_id": user_id,
        "role": role,
        "__summary__": (
            f"Cleared {who}'s role in @{group.group_name}."
            if role == "none"
            else f"Made {who} {'an' if role == 'owner' else 'a'} {role} of @{group.group_name}."
        ),
    }


def _set_policy(args: dict[str, Any], ctx: ToolContext, group) -> dict[str, Any]:
    policy = args.get("policy")
    try:
        actions.set_members_policy(ctx.user_id, group, policy)
    except actions.GroupActionRefused as refused:
        if refused.extra.get("locked"):
            raise ToolError(
                f"{refused.message} Unlink the group from its private places first, or choose "
                "'managers'. Nothing was changed."
            )
        raise ToolError(f"{refused.message} Nothing was changed.")
    except Exception as e:  # noqa: BLE001
        ref = log_failure("manage_mention_group set_policy failed", e)
        raise ToolError(f"Failed to change the policy (ref {ref}).")
    state = access.group_state(group, ctx.user_id)
    return {
        "group_id": group.group_id,
        "members_policy": state["membersPolicy"],
        "effective_policy": state["effectivePolicy"],
        "__summary__": (
            f"@{group.group_name}: members can now be changed by "
            + ("anyone in the team." if policy == "anyone" else "owners and managers only.")
        ),
    }


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    action = args.get("action")
    if action not in _ACTIONS:
        raise ToolError(f"`action` must be one of {list(_ACTIONS)} (got {action!r}).")
    group = group_access.load_group(args, ctx)
    return {"set_role": _set_role, "set_policy": _set_policy}[action](args, ctx, group)


MANAGE_MENTION_GROUP = Tool(
    name="manage_mention_group",
    description=(
        "Give or take a role in a mention group, or change who may change its members. REQUIRES "
        "USER APPROVAL. Roles decide who can put people into a group, and through a linked group "
        "into projects and notes, so only the group's owners and team admins may. Call "
        "`list_mention_groups` FIRST for `group_id`, the caller's role and the current policy, "
        "and `get_team_members` for `user_id`. action 'set_role': `role` 'owner' (rename, "
        "delete, roles, links, members), 'manager' (add and remove members) or 'none' to clear "
        "it; a group keeps at least one owner. action 'set_policy': `policy` 'anyone' (every "
        "member of the team may change members, today's default) or 'managers' (owners and "
        "managers only); a group linked to a private place stays on 'managers'. Only where group "
        "links are on for the team."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": list(_ACTIONS),
                "description": "'set_role' for a person, or 'set_policy' for the group.",
            },
            "group_id": {
                "type": "INTEGER",
                "description": "The mention group (from list_mention_groups).",
            },
            "user_id": {
                "type": "STRING",
                "description": "set_role: the person (from get_team_members).",
            },
            "role": {
                "type": "STRING",
                "enum": list(_ROLES),
                "description": "set_role: 'owner', 'manager', or 'none' to clear.",
            },
            "policy": {
                "type": "STRING",
                "enum": list(access.POLICIES),
                "description": "set_policy: who may change the group's members.",
            },
        },
        "required": ["action", "group_id"],
    },
    run=_run,
    requires_approval=True,
    # MCP only: the in-app agent's prompt is at its size budget, and group roles are an admin task
    # for an AI app (Ken: "through AI apps"); the app has its own settings page for them.
    mcp_only=True,
)
