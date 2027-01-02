"""`manage_note_sharing` write tool (MIP-883): share a note with a teammate, or stop.

Sharing widens who can read, and edit, a note, so on MCP (no approval card) it needs the
key's opt-in like a delete does; in the app the card names the person and the role.
The page's rules, through `origin.services.note_sharing`: only the note's Owner may,
the person must be on the team, the role is `editor` or `viewer` (never a second
owner), and nobody changes their own. The person is not notified.

Stopping a share is the narrowing half: the note's search entries are purged so the
person can no longer find it there.

Groups (MIP-2941), only while mention group links are on for the team, and only for the notes a
person can share (My Notes and notes shared with them, not task or chat notes): `share_group` shares
with a mention group's people either once (`mode` 'once': each is shared with exactly as `share`
does, nothing is remembered) or kept in sync (`mode` 'sync': a link, so people who join or leave the
group get or lose access). `unlink_group` removes a link. Only the note's Owner may, and both call
the functions the REST endpoints call (`origin.services.group_link_actions`).

Approval flow: `requires_approval=True`.
"""

from __future__ import annotations

import uuid
from typing import Any

from apis.request_id import log_failure
from origin.models.common.mention_group_models import MentionGroupLink
from origin.models.common.user_models import CustomUser
from origin.search_engine.agent.tools import group_access, shared_write
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError
from origin.search_engine.agent.tools.note_access import load_readable_note
from origin.services import group_link_actions as group_actions
from origin.services.note_sharing import SharingRefused, share_note, unshare_note
from origin.views.utils.note_role import ROLE_EDITOR, ROLE_VIEWER

_APP_ACTIONS = ("share", "unshare")
# The group actions are declared on MCP only (`McpTool.mcp_only_args`); see `manage_project_members`.
_ACTIONS = (*_APP_ACTIONS, "share_group", "unlink_group")
_ROLES = {"editor": ROLE_EDITOR, "viewer": ROLE_VIEWER}


def _person(raw: Any) -> tuple[str, str]:
    """`(user_id, username)` for the person named, or a ToolError."""
    text = str(raw or "").strip()
    try:
        user_id = str(uuid.UUID(text))
    except ValueError:
        raise ToolError("`user_id` is required: a person's id from get_team_members.")
    name = CustomUser.objects.filter(id=user_id).values_list("username", flat=True).first()
    return user_id, name or "that person"


def _group_run(action: str, args: dict[str, Any], ctx: ToolContext, ref, title: str):
    """`share_group` / `unlink_group`. Only a note the person can share (a My Notes or shared note,
    which the links carry as 'personal_note')."""
    group = group_access.load_group(args, ctx)
    if ref.family != "personal":
        raise ToolError(
            "Groups can be shared with My Notes and shared notes only. Share a task or chat note "
            "with people one at a time. Nothing was changed."
        )
    name = f"@{group.group_name}"
    out: dict[str, Any] = {
        "note_type": ref.family,
        "note_id": ref.note_id,
        "group_id": group.group_id,
        "action": action,
    }
    if action == "unlink_group":
        keep = args.get("keep_people") is not False
        try:
            removed = group_actions.unlink_group_from_place(
                ctx.user_id, group, MentionGroupLink.PERSONAL_NOTE, ref.note_id, keep_people=keep
            )
        except group_actions.GroupActionRefused as refused:
            raise group_access.refusal(refused, "note")
        except Exception as e:  # noqa: BLE001
            failure = log_failure("manage_note_sharing unlink_group failed", e)
            raise ToolError(f"Failed to unlink the group (ref {failure}).")
        out["removed"] = removed
        out["__summary__"] = f'Unlinked {name} from "{title}". ' + (
            "Everyone keeps their share."
            if keep
            else f"{removed} people who only had it through the group lost access."
        )
        return out

    role = args.get("role")
    if role is not None and role not in _ROLES:
        raise ToolError(f"`role` must be 'editor' or 'viewer' (got {role!r}).")
    mode = group_access.choose_mode(args, group)
    out["mode"] = mode
    if mode == "sync":
        try:
            result = group_actions.create_link(
                ctx.user_id,
                group,
                MentionGroupLink.PERSONAL_NOTE,
                ref.note_id,
                str(_ROLES[role]) if role else None,
            )
        except group_actions.GroupActionRefused as refused:
            raise group_access.refusal(refused, "note")
        except Exception as e:  # noqa: BLE001
            failure = log_failure("manage_note_sharing share_group failed", e)
            raise ToolError(f"Failed to link the group (ref {failure}).")
        out.update(added=result["added"], already_shared=result["already_in"])
        out["__summary__"] = (
            f'Linked {name} to "{title}": {result["added"]} people now have access, '
            f"{result['already_in']} already had it. People who join or leave the group later get "
            "or lose access. They are not notified."
        )
        return out
    shared = 0
    for user_id in group_actions.eligible_members(group):
        if user_id == str(ctx.user_id):
            continue
        try:
            share_note(
                team_id=ctx.team_id,
                granter_id=ctx.user_id,
                note_type=ref.code,
                note_id=ref.note_id,
                target_user_id=user_id,
                role_id=_ROLES[role or "viewer"],
            )
        except SharingRefused as refused:
            raise ToolError(f"{refused.message} Nothing more was changed.")
        shared += 1
    out.update(shared=shared)
    out["__summary__"] = (
        f'Shared "{title}" with {shared} people of {name} as {role or "viewer"}s. '
        "Nothing is kept in sync, and they are not notified."
    )
    return out


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    action = args.get("action")
    if action not in _ACTIONS:
        raise ToolError(f"`action` must be one of {list(_ACTIONS)} (got {action!r}).")
    ref = load_readable_note(args, ctx, writing=shared_write.NOTE_SHARE)
    title = getattr(ref.note, "title", "") or "Untitled"
    if action in ("share_group", "unlink_group"):
        return _group_run(action, args, ctx, ref, title)
    user_id, username = _person(args.get("user_id"))

    if action == "share":
        role = args.get("role")
        if role not in _ROLES:
            raise ToolError(f"`role` must be 'editor' or 'viewer' (got {role!r}).")
    try:
        if action == "share":
            share_note(
                team_id=ctx.team_id,
                granter_id=ctx.user_id,
                note_type=ref.code,
                note_id=ref.note_id,
                target_user_id=user_id,
                role_id=_ROLES[role],
            )
        else:
            unshare_note(
                granter_id=ctx.user_id,
                note_type=ref.code,
                note_id=ref.note_id,
                target_user_id=user_id,
            )
    except SharingRefused as refused:
        raise ToolError(f"{refused.message} Nothing was changed.")
    except Exception as e:  # noqa: BLE001
        failure = log_failure("manage_note_sharing failed", e)
        raise ToolError(f"Failed to change the sharing (ref {failure}).")

    out = {"note_type": ref.family, "note_id": ref.note_id, "user_id": user_id, "action": action}
    if action == "share":
        out["role"] = role
        out["__summary__"] = (
            f'Shared "{title}" with {username} as {"an" if role == "editor" else "a"} {role}. '
            f"{username} is not notified."
        )
    else:
        out["__summary__"] = f'Stopped sharing "{title}" with {username}.'
    return out


MANAGE_NOTE_SHARING = Tool(
    name="manage_note_sharing",
    description=(
        "Share a note with a teammate, or stop sharing it. REQUIRES USER APPROVAL — it changes "
        "who can read, and edit, the note, and the person is not notified. Call "
        "`list_note_access` FIRST for the note's current shares and whether the caller may "
        "change them (only its owner may), and `get_team_members` for the user_id. action "
        "'share' gives the person `role` 'editor' or 'viewer' (never owner), or changes the "
        "one they have; action 'unshare' takes their share away. A note in a Team Notes "
        "folder is also open to whoever that folder is open to."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": list(_APP_ACTIONS),
                "description": "'share' with a person, or 'unshare'.",
            },
            "note_type": {
                "type": "STRING",
                "enum": ["personal", "team", "shared", "task", "chat"],
                "description": "Which kind of note (personal = My Notes).",
            },
            "note_id": {"type": "INTEGER", "description": "The note's id."},
            "user_id": {
                "type": "STRING",
                "description": "The person (from get_team_members).",
            },
            "role": {
                "type": "STRING",
                "enum": list(_ROLES),
                "description": "share: 'editor' or 'viewer'.",
            },
        },
        "required": ["action", "note_type", "note_id", "user_id"],
    },
    run=_run,
    requires_approval=True,
)
