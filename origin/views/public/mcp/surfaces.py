"""The MCP endpoints a client may connect to: the full catalog, a curated core, and domains (MIP-1594).

Every endpoint is the same server over the same registry (`tools.CATALOG`). An endpoint is only a
fixed list of tool NAMES: which of the catalog it publishes. Names, titles, descriptions, schemas
and annotations are the catalog's, so a tool looks the same wherever it is connected.

* `full` is `POST /api/public/v1/mcp`, unchanged: every tool in the catalog.
* `core` is `POST /api/public/v1/mcp/core`: the small set a client needs for day-to-day work.
* the domain endpoints each hold a part of the catalog. Together with `core` and `full` they are
  NOT a partition: `core` repeats tools from the domains on purpose.

A surface is fixed per URL. Its list never changes per session or per request (the MCP spec's rule
against a server that varies `tools/list` on one connection), and a call to a name outside the
surface is refused as an unknown tool, exactly as a name nobody publishes is. Scope, the
destructive opt-in and flags are still applied by `tools.visible_tools`, as on the full endpoint.

Adding a tool to the catalog does NOT add it to a surface: a new tool is on `full` only until it is
listed here on purpose. `test_mcp_surfaces` checks that the domains partition the catalog and that
every name listed exists.
"""

from __future__ import annotations

import re

FULL = "full"
CORE = "core"

# The words a tool text carries beside a tool `core` does not have (MIP-4306).
ELSEWHERE = "not on `core`"
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])(?<!e\.g\.)(?<!i\.e\.)(\s+)")

# The core: what the genos-workflow skill calls, plus the tools with the most real use in the
# 2026-11-15..21 log window (MIP-1594, findings note). Not in it on purpose:
# get_note_history and restore_note_version (they are in the domains).
CORE_TOOLS: tuple[str, ...] = (
    "get_my_briefing",
    "search_workspace",
    "list_my_tasks",
    "get_task",
    # MIP-4212: `get_task` and `get_note` name it when there is a picture.
    "get_pictures",
    "list_tasks",
    "get_task_history",
    "get_task_blockers",
    "list_task_dependencies",
    "get_my_blockers",
    "create_task",
    "create_task_plan",
    "update_task",
    "update_tasks_bulk",
    "add_comment",
    # MIP-4343: a comment on a note or on a task's description can ask the reader's AI app, and it
    # answers in that thread.
    "reply_to_note_comment",
    "reply_to_task_body_comment",
    # MIP-3059: a client on `core` (the Claude Code plugin) must be able to fix what it wrote.
    "update_comment",
    # Listed only for a key or connection that opted into destructive tools.
    "delete_comment",
    "restore_task_body",
    "add_task_delivery",
    "find_task_by_delivery",
    "get_milestone_summary",
    "list_project_tags",
    "get_note",
    "create_note",
    "update_note",
    "edit_note_block",
    # MIP-3354: a client on `core` could not find a folder or make one, and `create_note` with
    # `note_type: team` needs a `folder_id` from `list_note_folders`. `manage_note_folder` is a write
    # (create, rename): not a delete tool (`McpTool.destructive` is off, so no opt-in), but still
    # announced as a change a client asks about, and it cannot move, share or delete a folder. The
    # delete tools follow below (MIP-3357). Both stay in the `notes` domain too.
    "list_note_folders",
    "manage_note_folder",
    # MIP-3357: listed only for a key or connection that opted into destructive tools (as
    # `delete_comment`), and only with a write scope. Each call still asks for approval, and the
    # tools' own rules are unchanged (author or owner only, no sub-notes, `include_contents`).
    "delete_note",
    "delete_note_folder",
    # MIP-2343: exists only while `HTML_NOTES` is on (`McpTool.setting`); the plugin and the setup
    # guide hand out `core`, so an agent can only save an HTML note from here if it is listed.
    "save_html_note",
    # MIP-3440: the same save for a page that is a file (`McpTool.setting`, `HTML_NOTE_UPLOAD`).
    "upload_html_note",
    # MIP-2049 (D1 of the skills v2 design): every tool a shipped general skill calls.
    "get_current_user",
    "get_team_members",
    "get_genos_help",
    "list_projects",
    "list_milestones",
    "list_my_inbox",
    "list_my_mentions",
    "get_chat_thread",
    "list_today_todos",
    "create_todo_item",
    # MIP-3082: tick off or move a to-do added earlier. `list_uncompleted_todos` finds the older
    # open ones that `list_today_todos` does not show.
    "list_uncompleted_todos",
    "update_todo_item",
    "list_calendar_events",
    "get_stale_tasks",
    "update_task_dependencies",
    # MIP-2485: the general skills `unread-summary` and `comments-waiting-on-me` (D1 above:
    # every tool a shipped general skill calls).
    "list_my_unread",
    "list_my_waiting_comments",
    # MIP-3285: exists only while `AGENT_QUESTIONS` is on (`McpTool.setting`).
    "record_question_answer",
    # MIP-2764: saved Genos skills run in any AI app (ChatGPT, Codex, Gemini connect to `core`), at no
    # Genos AI credits. Reverses the MIP-2049 "not on core" choice (Ken, 2026-12-05). Exist only while
    # `GENOS_SKILLS` is on (`McpTool.setting`).
    "list_my_skills",
    "get_skill",
    "run_skill",
    # MIP-2801: the core rules every client gets name it ("check what changed"), so a client on
    # `core` must have it.
    "get_progress_history",
    # MIP-4215: a session that resumes work reads the hand-offs in this one call.
    "get_open_work",
    # MIP-3520: exists only while `CHAT_DRAFTS_ENABLED` is on (`McpTool.setting`). The one chat
    # write; apps on `core` find a chat by search, unread, mentions or a pasted link.
    "create_chat_draft",
    # MIP-4344: exists only while `AI_APP_ASKS` is on (`McpTool.setting`). `your_user_asks` of a
    # chat names it.
    "finish_ask",
    # MIP-4107: exists only while `TASK_REPEATS_ENABLED` is on (`McpTool.setting`). A client that
    # reads `repeat` on `get_task` here must be able to change it.
    "manage_task_repeat",
)

# Domain endpoints. Each name here is in exactly one domain, and every catalog tool is in one.
DOMAIN_TOOLS: dict[str, tuple[str, ...]] = {
    "tasks": (
        "get_task",
        "get_pictures",
        "list_tasks",
        "get_task_history",
        "get_change_reads",
        "get_task_blockers",
        "list_task_dependencies",
        "update_task_dependencies",
        "find_task_by_delivery",
        "search_workspace",
        "create_task",
        "create_task_plan",
        "update_task",
        "update_tasks_bulk",
        "assign_task",
        "add_comment",
        "record_question_answer",
        "update_comment",
        "delete_comment",
        "delete_task_attachment",
        "restore_task_body",
        "comment_on_task_body",
        "reply_to_task_body_comment",
        "resolve_task_body_comment",
        "add_task_delivery",
        "remove_task_delivery",
        # MIP-4107: exists only while `TASK_REPEATS_ENABLED` is on.
        "manage_task_repeat",
    ),
    "notes": (
        "get_note",
        "get_note_history",
        "list_note_folders",
        "list_note_access",
        "create_note",
        # MIP-2214: exists only while `HTML_NOTES` is on (`McpTool.setting`). Also on `core` (MIP-2343).
        "save_html_note",
        "upload_html_note",
        "update_note",
        "edit_note_block",
        "manage_note_folder",
        "favorite_note",
        "comment_on_note",
        "reply_to_note_comment",
        "resolve_note_comment",
        "delete_note",
        "delete_note_folder",
        "manage_note_sharing",
        "restore_note_version",
    ),
    "projects": (
        "list_projects",
        "get_project_summary",
        "list_milestones",
        "get_milestone_summary",
        "get_open_work",
        "get_milestone_assignee_counts",
        "manage_milestone",
        "delete_milestone",
        "list_sprints",
        "get_sprint_summary",
        "manage_sprint",
        "delete_sprint",
        "manage_project",
        "manage_project_members",
        "list_project_members",
        "list_mention_groups",
        "manage_group_access",
        "list_project_tags",
        "add_project_tag",
        "manage_project_labels",
        "approve_join_request",
        "decline_join_request",
        "get_project_activity_ranking",
    ),
    "me": (
        "get_my_briefing",
        "list_my_tasks",
        "list_my_unread",
        "list_my_waiting_comments",
        "get_my_blockers",
        "list_my_inbox",
        "get_item_line",
        "get_timeline",
        "get_my_importance",
        "set_item_importance",
        "tune_my_importance",
        "get_my_memory",
        "forget_my_memory",
        "get_my_agent_track_record",
        "list_uncompleted_todos",
        "list_today_todos",
        "create_todo_item",
        "update_todo_item",
        "delete_todo_item",
        "list_my_schedules",
        "create_my_schedule",
        "update_my_schedule",
        "delete_my_schedule",
        "run_my_schedule",
        "get_current_user",
        "get_team_members",
        "get_genos_help",
    ),
    "calendar-chat": (
        "list_calendars",
        "list_calendar_events",
        "get_calendar_event",
        "create_calendar_event",
        "update_calendar_event",
        "delete_calendar_event",
        "list_my_chats",
        "get_chat_thread",
        "finish_ask",  # marks the member's own chat ask Done
        "list_my_mentions",
        "list_channel_members",
        # MIP-3520: exists only while `CHAT_DRAFTS_ENABLED` is on.
        "create_chat_draft",
    ),
    "analytics": (
        "get_my_task_summary",
        "get_team_task_summary",
        "get_my_throughput",
        "get_task_throughput_stats",
        "get_workload_distribution",
        "get_top_task_closers",
        "get_stale_tasks",
        "get_progress_history",
    ),
    "github": (
        "get_pr",
        "list_pr_reviews",
        "list_pr_comments",
        "list_pr_files",
        "list_pr_commits",
    ),
    # MIP-2046: the Genos Skills tools. They exist only while `GENOS_SKILLS` is on (`McpTool.setting`);
    # off, this endpoint lists nothing. Also on `core` (MIP-2764).
    "skills": (
        "list_my_skills",
        "get_skill",
        "run_skill",
    ),
}

# URL segment -> surface key. `full` is the bare path and has no segment.
SURFACE_SEGMENTS: dict[str, str] = {"core": CORE, **{d: d for d in DOMAIN_TOOLS}}

_SURFACE_TOOLS: dict[str, frozenset[str]] = {
    CORE: frozenset(CORE_TOOLS),
    **{d: frozenset(names) for d, names in DOMAIN_TOOLS.items()},
}


# MIP-3263: tools a plugin hook calls (`hook_tools`). They are NOT in the catalog and in no list above,
# so no `tools/list` shows them and the partition test still holds; a surface in this set only
# ACCEPTS a call to them. `core` is where the Claude Code plugin connects.
HOOK_SURFACES: frozenset[str] = frozenset({CORE})


def is_hook_call(surface: str | None, name: str) -> bool:
    """Is `name` a callable-but-not-listed hook tool on this surface?"""
    from origin.views.public.mcp import hook_tools  # noqa: PLC0415 - hook_tools imports services

    return surface in HOOK_SURFACES and name in hook_tools.HOOK_TOOL_NAMES


def tool_names(surface: str | None) -> frozenset[str] | None:
    """The names a surface publishes, or None for the full catalog (no filter)."""
    if surface is None or surface == FULL:
        return None
    return _SURFACE_TOOLS[surface]


def publishes(surface: str | None, name: str) -> bool:
    """Is `name` on this surface? The full catalog publishes every name."""
    names = tool_names(surface)
    return names is None or name in names


def say_where(text: str, names: re.Pattern) -> str:
    """`text`, a `core` tool's, with each sentence that names a tool `core` does not have
    (`names`) saying so: a client of `core` is not offered that tool (MIP-4306). Done to the
    published text, so the texts the in-app agent shares stay what they are."""
    parts = _SENTENCE_BREAK.split(text)
    for i in range(0, len(parts), 2):
        named = list(dict.fromkeys(names.findall(parts[i])))
        if not named or ELSEWHERE in parts[i]:
            continue
        end = parts[i][-1] if parts[i][-1] in ".!?" else ""
        said = ", ".join(f"`{name}`" for name in named)
        parts[i] = f"{parts[i].removesuffix(end)} ({ELSEWHERE}: {said}){end}"
    return "".join(parts)
