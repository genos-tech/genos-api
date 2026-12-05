"""Resolve viewer-friendly chat titles for search/source rows.

The chunker writes a viewer-agnostic placeholder into the chat `title`
field at index time (e.g. "DM 9", because a DM has no shared name — the
"name" is just the other participant, which depends on who's looking).
This module turns those placeholders into something a person can read:

  * DM  → the partner's username
  * GM  → the group's `group_name`
  * MDM → the group's `display_name`
  * PM  → the project's `project_name`

Used by:
  * `search.py` — after `_group_by_entity`, so typeahead responses
    show friendly names in result rows.
  * `agent/controller.py` — after each source-emitting tool call, so
    spotlight citation chips show friendly names.

Both call sites pass the requesting user's id (the viewer). DM
resolution is the only one that's viewer-dependent — the others
return the same name regardless — but threading user_id through the
single API keeps the call sites symmetric.
"""

from __future__ import annotations

import uuid
from typing import Any

# `chat_type` label on an index row → `Channel.kind`.
_KIND_BY_LABEL = {"dm": 1, "gm": 2, "pm": 3, "mdm": 4}


def friendly_chat_titles(viewer_user_id: str, chats: list[tuple[Any, Any]]) -> list[str | None]:
    """`friendly_chat_title` for many `(chat_type_label, chat_id)` pairs at once, in order.

    At most four queries however many chats are asked for: channels, DM members, DM partners,
    projects. Chat identity is the v3 `Channel.id` UUID the index/search rows carry.
    """
    wanted: list[tuple[int, uuid.UUID] | None] = []
    for label, chat_id in chats:
        kind = _KIND_BY_LABEL.get(str(label).lower()) if label and chat_id else None
        try:
            wanted.append((kind, uuid.UUID(str(chat_id))) if kind else None)
        except ValueError:
            wanted.append(None)
    channel_ids = {pair[1] for pair in wanted if pair}
    if not channel_ids:
        return [None] * len(wanted)

    # Lazy imports — keep this module dependency-free at import time and
    # avoid circular-import surprises during Django startup.
    from origin.models.chat.unified_models import Channel, ChannelMember
    from origin.models.common.user_models import CustomUser
    from origin.models.project.prj_models import ProjectMaster

    channels = {c.id: c for c in Channel.objects.filter(id__in=channel_ids, is_deleted=False)}
    of_kind = [
        channels[i] for k, i in filter(None, wanted) if i in channels and channels[i].kind == k
    ]

    # The DM partner is the *other* member; self-DM falls back to self.
    members: dict[uuid.UUID, list] = {}
    dm_ids = {c.id for c in of_kind if c.kind == _KIND_BY_LABEL["dm"]}
    if dm_ids:
        rows = ChannelMember.objects.filter(channel_id__in=dm_ids, is_deleted=False)
        for channel_id, user_id in rows.values_list("channel_id", "user_id"):
            members.setdefault(channel_id, []).append(user_id)
    partners = {}
    for channel_id, ids in members.items():
        partners[channel_id] = next((u for u in ids if str(u) != viewer_user_id), ids[0])
    partner_ids = {u for u in partners.values() if u}
    names = (
        dict(CustomUser.objects.filter(id__in=partner_ids).values_list("id", "username"))
        if partner_ids
        else {}
    )

    project_ids = {c.project_id for c in of_kind if c.kind == _KIND_BY_LABEL["pm"] and c.project_id}
    projects = (
        dict(
            ProjectMaster.objects.filter(project_id__in=project_ids).values_list(
                "project_id", "project_name"
            )
        )
        if project_ids
        else {}
    )

    def title(pair) -> str | None:
        if pair is None:
            return None
        kind, channel_id = pair
        channel = channels.get(channel_id)
        if channel is None or channel.kind != kind:
            return None
        if kind == _KIND_BY_LABEL["dm"]:
            return names.get(partners.get(channel_id)) or None
        if kind == _KIND_BY_LABEL["pm"]:
            return projects.get(channel.project_id) or None
        # v3 `Channel.title` holds the group / MDM display name.
        return channel.title or None

    return [title(pair) for pair in wanted]


def friendly_chat_title(
    viewer_user_id: str,
    chat_type_label: Any,
    chat_id: Any,
) -> str | None:
    """Resolve a viewer-facing chat title; returns None on lookup failure.

    Best-effort: callers should treat None as "keep whatever title was
    already on the row" rather than blanking the field. A missing
    partner / soft-deleted chat / unknown chat-type label all return
    None silently.
    """
    return friendly_chat_titles(viewer_user_id, [(chat_type_label, chat_id)])[0]


def apply_friendly_titles(rows: list[dict[str, Any]], viewer_user_id: str) -> list[dict[str, Any]]:
    """Replace placeholder chat titles ('DM 9') with viewer-friendly names.

    Mutates and returns the same list. Only rows with `entity_type ==
    "chat"` are touched. Lookup failures leave the row's existing title
    in place.
    """
    chat_rows = [row for row in rows if row.get("entity_type") == "chat"]
    titles = friendly_chat_titles(
        viewer_user_id, [(row.get("chat_type"), row.get("chat_id")) for row in chat_rows]
    )
    for row, title in zip(chat_rows, titles):
        if title:
            row["title"] = title
    return rows
