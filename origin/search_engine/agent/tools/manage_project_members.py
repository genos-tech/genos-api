"""`manage_project_members` write tool (MIP-882): add a member, change a role, or remove one (MIP-1371).

Who can see and edit a project is access, and MCP has no approval card, so this is
its own tool: on MCP it needs the key's opt-in (as a delete does), which creating or
renaming a project (`manage_project`) does not.

The page's rules, kept. Any member of the project may add someone, and the person
added must already be on the team. Adding a member also gives them the project's chat
channel (a signal mirrors the membership). Changing a role is for the owner or an
editor; the role is `editor` or `viewer`, never `owner`, and the owner's own role is
never changed (that is a transfer). Removing someone else (`remove`) is the owner's, or an
editor's for a viewer or guest only; yourself is Leave, and the owner can't be removed.
`unassign_open_tasks` also takes them off their open tasks in this project.

Groups (MIP-2941), only while mention group links are on for the team: `add_group` brings in a
mention group's people either once (`mode` 'once': each is added exactly as `add` would, nothing is
remembered) or kept in sync (`mode` 'sync': a link, so people who join or leave the group get or lose
access; the owner or an editor only, as in the app). `unlink_group` removes a link. Both call the same
functions as the REST endpoints (`origin.services.group_link_actions`).

Approval flow: `requires_approval=True`.
"""

from __future__ import annotations

from typing import Any

from apis.request_id import log_failure
from origin.models.common.mention_group_models import MentionGroupLink
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMembers
from origin.search_engine.agent.tools import group_access
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError
from origin.search_engine.agent.tools.project_access import (
    load_project,
    require_manager,
    require_member,
)
from origin.services import group_link_actions as group_actions
from origin.services.project_manage import (
    ProjectRefused,
    change_member_role,
    record_member_added,
    remove_member,
)
from origin.views.utils.scope_guards import is_team_member

_ACTIONS = ("add", "set_role", "remove", "add_group", "unlink_group")


def _user_id(raw: Any) -> str:
    value = str(raw or "").strip()
    if not value:
        raise ToolError("`user_id` is required (from get_team_members or list_project_members).")
    return value


def _add_one(project, user_id: str, ctx: ToolContext) -> None:
    """Add one person exactly as a hand invite does (the project's chat follows, the event is
    recorded). Callers have checked the person is not a member yet."""
    try:
        # Plain `.create()`: the signal that gives the member the project's chat
        # channel only fires on a save.
        ProjectMembers.objects.create(team=project.team, project=project, attendee_id=user_id)
        record_member_added(
            project, user_id, via="direct", actor=CustomUser.objects.filter(id=ctx.user_id).first()
        )
    except Exception as e:  # noqa: BLE001
        ref = log_failure("manage_project_members add failed", e)
        raise ToolError(f"Failed to add the member (ref {ref}).")


def _add(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    project = load_project(args.get("project_id"), ctx)
    require_member(project, ctx)
    user_id = _user_id(args.get("user_id"))
    if not is_team_member(ctx.team_id, user_id):
        raise ToolError(
            f"User {user_id} is not a member of this team, so they can't be added to a project."
        )
    if ProjectMembers.objects.filter(project=project, attendee_id=user_id).exists():
        return {
            "project_id": project.project_id,
            "user_id": user_id,
            "already_member": True,
            "__summary__": f'That person is already a member of "{project.project_name}".',
        }
    _add_one(project, user_id, ctx)
    return {
        "project_id": project.project_id,
        "user_id": user_id,
        "already_member": False,
        "__summary__": f'Added a member to "{project.project_name}"',
    }


def _set_role(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    project = load_project(args.get("project_id"), ctx)
    require_manager(project, ctx, "change member roles")
    user_id = _user_id(args.get("user_id"))
    try:
        previous = change_member_role(
            project,
            user_id,
            args.get("role"),
            actor=CustomUser.objects.filter(id=ctx.user_id).first(),
        )
    except ProjectRefused as refused:
        raise ToolError(f"{refused.message} Nothing was changed.")
    except Exception as e:  # noqa: BLE001
        ref = log_failure("manage_project_members set_role failed", e)
        raise ToolError(f"Failed to change the role (ref {ref}).")
    return {
        "project_id": project.project_id,
        "user_id": user_id,
        "role": args.get("role"),
        "previous_role": previous,
        "__summary__": f'Changed a member of "{project.project_name}" from {previous} to '
        f"{args.get('role')}",
    }


def _remove(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    project = load_project(args.get("project_id"), ctx)
    require_member(project, ctx)
    user_id = _user_id(args.get("user_id"))
    actor = CustomUser.objects.filter(id=ctx.user_id).first()
    try:
        unassigned = remove_member(
            project,
            user_id,
            actor_id=ctx.user_id,
            unassign=args.get("unassign_open_tasks") is True,
            actor=actor,
        )
    except ProjectRefused as refused:
        raise ToolError(f"{refused.message} Nothing was changed.")
    except Exception as e:  # noqa: BLE001
        ref = log_failure("manage_project_members remove failed", e)
        raise ToolError(f"Failed to remove the member (ref {ref}).")
    return {
        "project_id": project.project_id,
        "user_id": user_id,
        "unassigned": unassigned,
        "__summary__": f'Removed a member from "{project.project_name}"',
    }


def _add_group(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    group = group_access.load_group(args, ctx)
    project = load_project(args.get("project_id"), ctx)
    require_member(project, ctx)
    mode = group_access.choose_mode(args, group)
    name = f"@{group.group_name}"
    if mode == "sync":
        try:
            result = group_actions.create_link(
                ctx.user_id,
                group,
                MentionGroupLink.PROJECT,
                project.project_id,
                args.get("role"),
            )
        except group_actions.GroupActionRefused as refused:
            raise group_access.refusal(refused, "project")
        except Exception as e:  # noqa: BLE001
            ref = log_failure("manage_project_members add_group failed", e)
            raise ToolError(f"Failed to link the group (ref {ref}).")
        return {
            "project_id": project.project_id,
            "group_id": group.group_id,
            "mode": "sync",
            "role": result["link"].role,
            "added": result["added"],
            "already_members": result["already_in"],
            "__summary__": (
                f'Linked {name} to "{project.project_name}" as '
                f"{result['link'].role}s: {result['added']} added now, {result['already_in']} "
                "already members. People who join or leave the group later get or lose access."
            ),
        }
    # Once: the people the group has now, each added exactly as `add` adds one. Nothing is kept.
    added = already = 0
    for user_id in group_actions.eligible_members(group):
        if ProjectMembers.objects.filter(project=project, attendee_id=user_id).exists():
            already += 1
            continue
        _add_one(project, user_id, ctx)
        added += 1
    return {
        "project_id": project.project_id,
        "group_id": group.group_id,
        "mode": "once",
        "added": added,
        "already_members": already,
        "__summary__": (
            f'Added {added} people of {name} to "{project.project_name}" ({already} were already '
            "members). Nothing is kept in sync."
        ),
    }


def _unlink_group(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    group = group_access.load_group(args, ctx)
    project = load_project(args.get("project_id"), ctx)
    require_member(project, ctx)
    keep = args.get("keep_people") is not False
    try:
        removed = group_actions.unlink_group_from_place(
            ctx.user_id, group, MentionGroupLink.PROJECT, project.project_id, keep_people=keep
        )
    except group_actions.GroupActionRefused as refused:
        raise group_access.refusal(refused, "project")
    except Exception as e:  # noqa: BLE001
        ref = log_failure("manage_project_members unlink_group failed", e)
        raise ToolError(f"Failed to unlink the group (ref {ref}).")
    return {
        "project_id": project.project_id,
        "group_id": group.group_id,
        "removed": removed,
        "__summary__": (
            f'Unlinked @{group.group_name} from "{project.project_name}". '
            + (
                "Everyone stays as a member."
                if keep
                else f"{removed} people who were only there through the group were removed."
            )
        ),
    }


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    action = args.get("action")
    if action not in _ACTIONS:
        raise ToolError(f"`action` must be one of {list(_ACTIONS)} (got {action!r}).")
    return {
        "add": _add,
        "set_role": _set_role,
        "remove": _remove,
        "add_group": _add_group,
        "unlink_group": _unlink_group,
    }[action](args, ctx)


MANAGE_PROJECT_MEMBERS = Tool(
    name="manage_project_members",
    description=(
        "Add a person to a project, change a member's role, or remove one. REQUIRES USER "
        "APPROVAL. Call `list_projects` FIRST for project_id and `get_team_members` for "
        "user_id. 'add': any member may add a teammate. 'set_role': owner or editor sets "
        "'editor' or 'viewer'. 'remove': takes someone ELSE out; the owner anyone but "
        "themselves, an editor only viewers and guests. 'add_group' brings in a mention group "
        "(`group_id` from `list_mention_groups`): `mode` 'once' adds its people now and stops, "
        "'sync' links the group so people who join or leave it get or lose access (owner or "
        "editor only; `role` editor or viewer, default viewer). 'unlink_group' removes a link "
        "(`keep_people` true by default). Can't be undone from here."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": list(_ACTIONS),
                "description": "'add' a member, 'set_role' to change one's role, 'remove' one, 'add_group' to bring "
                "in a mention group, or 'unlink_group' to stop keeping one in sync.",
            },
            "project_id": {
                "type": "INTEGER",
                "description": "The project (from list_projects).",
            },
            "user_id": {
                "type": "STRING",
                "description": "The person (from get_team_members or list_project_members).",
            },
            "role": {
                "type": "STRING",
                "enum": ["editor", "viewer"],
                "description": "set_role: the new role. add_group with mode 'sync': the role the "
                "group's people get (default viewer).",
            },
            "group_id": {
                "type": "INTEGER",
                "description": "add_group, unlink_group: the mention group (from list_mention_groups).",
            },
            "mode": {
                "type": "STRING",
                "enum": list(group_access.MODES),
                "description": "add_group: 'once' adds the group's people now; 'sync' keeps the "
                "project in step with the group.",
            },
            "keep_people": {
                "type": "BOOLEAN",
                "description": "unlink_group: true (default) leaves everyone as a member; false "
                "removes people who were only there through the group.",
            },
            "unassign_open_tasks": {
                "type": "BOOLEAN",
                "description": "remove: also unassign their open work in this project.",
            },
        },
        "required": ["action", "project_id"],
    },
    run=_run,
    requires_approval=True,
)
