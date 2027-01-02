"""`update_note` write tool — edit an existing note of any family.

Symmetric with `update_task`: partial-update title and/or body text of a
note the requesting user already has edit rights to. `note_type` takes the
three tables (personal, task, chat) plus 'team' and 'shared', which are
aliases of personal (sidebar spaces over the same table, MIP-749).

ACL contract (UI parity — mirrors the REST layer's `require_write_role`):
  * Tenant guard: note.team_id must equal ctx.team_id.
  * WRITE access: the note owner always may edit; otherwise the user's
    effective role must be Editor or stronger (`get_effective_role`:
    explicit NotePermissionMaster row first, then implicit access —
    task-note project members and chat members are implicit Editors,
    personal notes only through a Team Notes folder). An explicit Viewer
    row wins over the implicit
    fallback, so a deliberately-downgraded member stays read-only. This
    matches exactly what the same user could do through the note UI.
  * Folder moves (personal family) go through the same authorization as
    the REST move (`personal_note_move`).

Every successful title/body change also writes a version snapshot so agent
edits show up in the note's version history and can be restored. Unlike the
REST PUT it never coalesces into the newest row, and it first makes sure the
text it replaces is kept (`keep_current_state`): the row a coalescing write
would overwrite is the only copy of what the edit replaced (MIP-883).

All ids used for the ACL checks come from `ctx` or from the database
record itself — never from the LLM's function-call arguments.
"""

from __future__ import annotations

import logging
from typing import Any

from apis.request_id import log_failure
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.search_engine.agent.acl import may_read_note
from origin.search_engine.agent.chip_syntax import CHIP_SYNTAX_HINT
from origin.search_engine.agent.tools import note_body_add
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.blocknote_md import markdown_to_blocks
from origin.search_engine.agent.tools.body_limits import check_body_size
from origin.search_engine.agent.tools.body_mentions import notify_note_mentions
from origin.search_engine.agent.tools.entity_chips import chip_resolver
from origin.search_engine.agent.tools.entity_links import resolve_note_entity_link
from origin.search_engine.agent.tools.field_limits import NOTE_TITLE_MAX, check_text_length
from origin.search_engine.agent.tools.html_note_guard import refuse_html_text_edit
from origin.search_engine.agent.tools.note_access import (
    has_write_permission,
    note_not_found,
    other_team_note,
)
from origin.search_engine.agent.tools.note_body_hash import note_body_hash
from origin.search_engine.agent.tools.note_decision_args import (
    apply_decision,
    parse_decision,
    with_decision_tag,
)
from origin.search_engine.agent.tools.note_tag_args import apply_tag_names, parse_tag_names
from origin.search_engine.agent.tools.note_targets import (
    PERSONAL_FAMILY,
    chat_note_parent_context,
    normalize_note_type,
)
from origin.search_engine.agent.undo import UNDO_KEY, note_edit_capture, update_note_blocker
from origin.search_engine.chunkers.base import NOTE_TYPE_CHAT, NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK
from origin.services.archive import archived_note_refusal
from origin.services.collab_push import PushOutcome, push_note_body_now
from origin.views.utils.note_version import keep_current_state, snapshot_note_version
from origin.views.utils.personal_note_move import (
    NoteMoveRefused,
    apply_personal_note_move,
    authorize_personal_note_move,
)

log = logging.getLogger(__name__)

_NOTE_TYPE_CODE = {"personal": NOTE_TYPE_PERSONAL, "task": NOTE_TYPE_TASK, "chat": NOTE_TYPE_CHAT}


def _wrap_blocknote(text: str, ctx: ToolContext, stored: Any = None) -> list[dict[str, Any]]:
    """Parse the agent's markdown into structured BlockNote blocks so an
    updated note keeps headings / lists / emphasis instead of collapsing
    to one flat paragraph. Citation tokens (`[prose](task:12)`, bare
    `[task:12]`) become working in-app links, resolved team-scoped —
    see `blocknote_md` / `entity_links`. `@` and `#` tokens become the
    editor's chips (`entity_chips`, MIP-708)."""
    return markdown_to_blocks(
        text,
        entity_link_resolver=lambda token: resolve_note_entity_link(
            token, team_id=ctx.team_id, user_id=ctx.user_id
        ),
        entity_chip_resolver=chip_resolver(team_id=ctx.team_id, user_id=ctx.user_id, stored=stored),
    )


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    check_body_size(args.get("content_text"), "content_text")
    note_type = normalize_note_type(args.get("note_type"))
    if note_type in PERSONAL_FAMILY:
        note_type = "personal"

    raw_note_id = args.get("note_id")
    try:
        note_id = int(raw_note_id)
    except (TypeError, ValueError):
        raise ToolError(f"`note_id` must be an integer (got {raw_note_id!r}).")

    has_title = "title" in args and args["title"] is not None
    # `body_append` / `body_prepend` change the body too (MIP-4248, MCP only).
    has_body = ("content_text" in args and args["content_text"] is not None) or (
        note_body_add.requested(args, ctx) is not None
    )
    # `folder_id` present (incl. explicit null → unfile to top level) is a
    # move. Folders hold personal-family notes only.
    has_folder = "folder_id" in args
    if has_folder and note_type != "personal":
        raise ToolError("`folder_id` is only valid for personal, team and shared notes.")
    # MCP only (MIP-3276): the in-app declaration has no `tags`, and the argument is ignored there.
    has_tags = parse_tag_names(args, ctx) is not None
    # MCP only too (MIP-4234). Checked in `_apply_changes`, after the note's write role.
    has_decision = ctx.surface == "mcp" and (
        args.get("decision") is not None or args.get("replaces") is not None
    )
    if not (has_title or has_body or has_folder or has_tags or has_decision):
        raise ToolError(
            "At least one of `title`, `content_text`, `folder_id`, or `tags` must be provided."
        )

    note_type_code = _NOTE_TYPE_CODE[note_type]

    if note_type == "personal":
        return _update_personal(
            note_id=note_id,
            args=args,
            ctx=ctx,
            note_type_code=note_type_code,
            has_title=has_title,
            has_body=has_body,
        )
    model = TaskNoteMaster if note_type == "task" else ChatNoteMaster
    return _update_shared_surface_note(
        model=model,
        note_type=note_type,
        note_id=note_id,
        args=args,
        ctx=ctx,
        note_type_code=note_type_code,
        has_title=has_title,
        has_body=has_body,
    )


def _refuse_unreadable(note, note_id: int, note_type_code: int, ctx: ToolContext) -> None:
    """A caller who cannot even READ the note is told what a missing note says (MIP-1512). One who
    can read it already knows it exists, so they still hear that they may not edit it."""
    if not may_read_note(
        user_id=ctx.user_id,
        note_type_code=note_type_code,
        note_id=note_id,
        owner_id=getattr(note, "owner_id", None),
    ):
        raise note_not_found(note_id, exists=True)


def _update_personal(
    *,
    note_id: int,
    args: dict[str, Any],
    ctx: ToolContext,
    note_type_code: int,
    has_title: bool,
    has_body: bool,
) -> dict[str, Any]:
    try:
        note = PersonalNoteMaster.objects.get(note_id=note_id)
    except PersonalNoteMaster.DoesNotExist:
        raise note_not_found(note_id)

    # Tenant guard.
    if str(getattr(note, "team_id", "") or "") != ctx.team_id:
        raise note_not_found(note_id, exists=True)

    # Write ACL: owner, editor grant, or editor of its Team Notes folder.
    if not has_write_permission(
        owner_id=getattr(note, "owner_id", None),
        note_id=note_id,
        note_type_code=note_type_code,
        ctx=ctx,
    ):
        _refuse_unreadable(note, note_id, note_type_code, ctx)
        raise ToolForbidden(
            f"Not authorized to edit note {note_id}. You must be the owner, have "
            "editor permission on it, or be an editor of its Team Notes folder."
        )

    # Optional folder move. `folder_id` present in args — including an
    # explicit null — is a move; None unfiles to the top level of My Notes.
    # Authorized up front, by the REST move's own rules, so a refused move
    # can't leave a half-applied title/body edit behind.
    move_plan = None
    if "folder_id" in args:
        # `folder_id` is only meaningful on ROOT notes; child notes ride
        # along with their root (see PersonalNoteMaster.folder_id).
        if getattr(note, "parent_note_id", None) is not None:
            raise ToolError(
                "Only top-level notes can be filed into a folder; this is a "
                "child note — move its parent (root) note instead."
            )
        raw = args.get("folder_id")
        new_folder_id = None
        if raw is not None and raw != "":
            try:
                new_folder_id = int(raw)
            except (TypeError, ValueError):
                raise ToolError(f"`folder_id` must be an integer or null (got {raw!r}).")
        if new_folder_id != note.folder_id:
            try:
                move_plan = authorize_personal_note_move(
                    user_id=ctx.user_id,
                    team_id=ctx.team_id,
                    note=note,
                    target_folder_id=new_folder_id,
                )
            except NoteMoveRefused as e:
                raise ToolError(
                    f"{e} Call list_note_folders to see the folders you can file notes into."
                )

    return _apply_changes(
        note=note,
        args=args,
        ctx=ctx,
        has_title=has_title,
        has_body=has_body,
        note_id=note_id,
        note_type="personal",
        note_type_code=note_type_code,
        move_plan=move_plan,
    )


def _update_shared_surface_note(
    *,
    model,
    note_type: str,
    note_id: int,
    args: dict[str, Any],
    ctx: ToolContext,
    note_type_code: int,
    has_title: bool,
    has_body: bool,
) -> dict[str, Any]:
    """Task and chat notes: shared surfaces of a project or a chat."""
    try:
        note = model.objects.get(note_id=note_id)
    except model.DoesNotExist:
        raise note_not_found(note_id)

    # Tenant guard.
    if str(getattr(note, "team_id", "") or "") != ctx.team_id:
        raise other_team_note(note_type, note, ctx)

    # Write ACL: owner, implicit Editor (project member / chat member), or
    # explicit editor grant — matching the note UI. An explicit Viewer row
    # still locks a member out.
    if not has_write_permission(
        owner_id=getattr(note, "owner_id", None),
        note_id=note_id,
        note_type_code=note_type_code,
        ctx=ctx,
    ):
        _refuse_unreadable(note, note_id, note_type_code, ctx)
        member = "a member of the note's project" if note_type == "task" else "in the chat"
        raise ToolForbidden(
            f"Not authorized to edit {note_type} note {note_id}. "
            f"You must be the note owner, {member}, or have an explicit editor grant."
        )

    if why := archived_note_refusal(note_type, note_id, ctx.user_id):
        raise ToolError(f"{why} Nothing was changed.")

    return _apply_changes(
        note=note,
        args=args,
        ctx=ctx,
        has_title=has_title,
        has_body=has_body,
        note_id=note_id,
        note_type=note_type,
        note_type_code=note_type_code,
    )


def _note_parent_context(note, note_type: str) -> dict[str, Any] | None:
    """Task / chat refs in `fetch_note`'s parent_context shape so the
    controller's `_note_source` chip builder (and the frontend deep link)
    consume the result unchanged."""
    if note_type == "chat":
        return chat_note_parent_context(note)
    if note_type != "task":
        return None
    pc = {
        "project_id": note.project_id or None,
        "task_id": str(note.task_id) if note.task_id else None,
    }
    return {k: v for k, v in pc.items() if v is not None}


def _base_body_hash(args: dict[str, Any], ctx: ToolContext) -> str | None:
    """The `body_hash` the caller read, or None when none applies (not MCP, or not sent)."""
    if ctx.surface != "mcp" or args.get("base_body_hash") is None:
        return None
    value = args["base_body_hash"]
    if not isinstance(value, str) or not value.strip():
        raise ToolError("`base_body_hash` must be the `body_hash` string from get_note.")
    return value.strip()


def _with_body_hash(
    result: dict[str, Any], note, ctx: ToolContext, *, wanted: bool
) -> dict[str, Any]:
    """Add the body's NEW hash over MCP, so the next edit can chain on it without a re-read."""
    if wanted and ctx.surface == "mcp":
        result["body_hash"] = note_body_hash(note.body)
    return result


def _apply_changes(
    *,
    note,
    args: dict[str, Any],
    ctx: ToolContext,
    has_title: bool,
    has_body: bool,
    note_id: int,
    note_type: str,
    note_type_code: int,
    move_plan=None,
) -> dict[str, Any]:
    if has_title or has_body:
        # An HTML note's text is made from its page (MIP-2214): answer with the way to change it
        # and write nothing. Only a folder move, which touches neither, goes on.
        refuse_html_text_edit(note, note_id)
    update_fields: list[str] = []
    changed: list[str] = []
    # Over MCP only (MIP-1647): refuse the WHOLE call, before anything is written, when the body is
    # no longer the one the caller read. `surface` is set by the server, never by the caller; the
    # in-app agent does not declare the argument, so a value sent without it is ignored.
    base_hash = _base_body_hash(args, ctx)
    if base_hash is not None and note_body_hash(note.body) != base_hash:
        raise ToolError(
            "The note body changed since you read it (`base_body_hash` is stale). Read it again "
            "with get_note and redo the edit on the new text. Nothing was changed."
        )
    # What the note holds now, before this edit changes it in memory: the text
    # an agent edit is about to replace, which the version history must keep.
    title_before, body_before = note.title, note.body

    if has_title:
        new_title = (args.get("title") or "").strip()
        if not new_title:
            raise ToolError("`title` must be non-empty if provided.")
        check_text_length(new_title, "title", NOTE_TITLE_MAX, body="content_text")
        if new_title != (note.title or ""):
            note.title = new_title
            update_fields.append("title")
            changed.append("title")

    # MCP only (MIP-4248). `anchor` set: the blocks go into the live document, at save time, so
    # every check below still runs before anything is written.
    added = note_body_add.requested(args, ctx)
    anchor = None
    blocks: list[dict[str, Any]] = []
    if added:
        mode, text = added
        blocks = _wrap_blocknote(text, ctx, note.body)
        if not blocks:
            raise ToolError(f"`{mode}` must be non-empty markdown. Nothing was changed.")
        note_body_add.check_block_count(blocks, mode)
        new_body = note_body_add.spliced(note.body, blocks, mode)
        anchor = note_body_add.live_anchor(note_type, note_id, mode)
        note.body = new_body
        update_fields.append("body")
        changed.append("body")
    elif has_body:
        new_body = _wrap_blocknote((args.get("content_text") or "").strip(), ctx, note.body)
        if new_body != (note.body or []):
            note.body = new_body
            update_fields.append("body")
            changed.append("body")

    if move_plan is not None:
        changed.append("folder")

    parent_context = _note_parent_context(note, note_type)

    # MCP only (MIP-3276, MIP-4234). Checked here, written below once the title and body have
    # saved.
    tag_names = parse_tag_names(args, ctx)
    decision = parse_decision(args, ctx, note_type=note_type, note_id=note_id)
    tag_names = with_decision_tag(decision, tag_names, ctx, note_type=note_type, note_id=note_id)

    if not changed and (tag_names is not None or decision is not None):
        # Tags and the decision are all this call changes: write them now, there is no save to
        # wait for.
        result = {"note_id": note_id, "note_type": note_type, "title": note.title}
        if tag_names is not None:
            result["tags"], tags_changed = apply_tag_names(
                tag_names, ctx=ctx, note_type_code=note_type_code, note_id=note_id
            )
            if tags_changed:
                changed.append("tags")
        if decision is not None:
            result["decision"] = apply_decision(
                decision, ctx=ctx, note_type=note_type, note_id=note_id
            )
            changed.append("decision")
        result["changed_fields"] = changed
        result["__summary__"] = (
            f"Updated {note_type} note #{note_id}: {', '.join(changed)}"
            if changed
            else f"No changes applied to {note_type} note #{note_id}."
        )
        if parent_context:
            result["parent_context"] = parent_context
        return _with_body_hash(result, note, ctx, wanted=base_hash is not None)

    if not changed:
        result = {
            "note_id": note_id,
            "note_type": note_type,
            "title": note.title,
            "changed_fields": [],
            "__summary__": f"No changes applied to {note_type} note #{note_id}.",
        }
        if parent_context:
            result["parent_context"] = parent_context
        return _with_body_hash(result, note, ctx, wanted=base_hash is not None)

    # The version rows that hold what this edit replaced and what it leaves
    # (`agent/undo.py` puts the first back).
    replaced_version = None
    written_version = None
    try:
        if {"title", "body"} & set(update_fields):
            # An edit by an agent or an API key is not a typing session, and the
            # newest version row may hold exactly what it is about to replace (the
            # user's own save a minute ago) or there may be no row at all. Keep
            # the current state first, so the edit can always be walked back.
            replaced_version = keep_current_state(
                team=note.team,
                note_type=note_type_code,
                note_id=note_id,
                title=title_before,
                body=body_before,
            )
        if anchor:
            # The live document's own blocks become the body, what a person has just typed included.
            live_body = note_body_add.insert_live(note_type, note_id, anchor, blocks, added[0])
            if live_body is None:
                anchor = None
            else:
                note.body = live_body
        if update_fields:
            # `auto_now` is written only when listed, and the incremental search reindex picks
            # notes by this stamp. A folder-only move leaves `update_fields` empty and keeps it.
            note.save(update_fields=[*update_fields, "ts_updated_at"])
        if move_plan is not None:
            apply_personal_note_move(team_id=ctx.team_id, note=note, plan=move_plan)
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        # The model and the MCP caller read this; the database error
        # goes to the log with a reference (MIP-622).
        ref = log_failure("update_note tool failed", e)
        if anchor:
            # The live insert is already made: a caller that sends it again would double it.
            raise ToolError(
                "The text was added to the open note, but the note could not be saved "
                f"(ref {ref}). Do not send it again; the editor's next autosave stores it."
            )
        raise ToolError(f"Failed to update note (ref {ref}).")

    # Version snapshot for title/body changes (folder-only moves don't
    # snapshot — parity with the REST layer, whose move path is separate).
    # Post-save state, same coalescing as the REST PUT. Best-effort: a
    # snapshot failure must never fail the already-persisted edit.
    if {"title", "body"} & set(update_fields):
        try:
            from origin.models.common.user_models import CustomUser  # noqa: PLC0415

            written_version = snapshot_note_version(
                team=note.team,
                editor=CustomUser.objects.filter(id=ctx.user_id).first(),
                note_type=note_type_code,
                note_id=note_id,
                title=note.title,
                body=note.body,
                force_new=True,
            )
        except Exception:  # noqa: BLE001
            log.exception("update_note: version snapshot failed for note %s", note_id)

    # The editor renders the note's Yjs doc, not `body`, and seeds from
    # `body` only while that doc is empty; without this push a note that
    # was ever opened kept its old body on screen, and the next keystroke
    # saved the old body back (MIP-697). An MCP write has no browser
    # behind it to do this client-side.
    live_editor = None
    if "body" in update_fields:
        live_editor = (
            PushOutcome.SENT if anchor else push_note_body_now(note_type, note_id, note.body or [])
        )
        # `@` chips ping their people, diffed against the stored set
        # (MIP-708) — the hop the editor's `note_mention` socket makes.
        notify_note_mentions(
            note, note_type=note_type_code, actor_id=ctx.user_id, previous_body=body_before
        )

    tags_now = None
    if tag_names is not None:
        tags_now, tags_changed = apply_tag_names(
            tag_names, ctx=ctx, note_type_code=note_type_code, note_id=note_id
        )
        if tags_changed:
            changed.append("tags")
    decided = None
    if decision is not None:
        decided = apply_decision(decision, ctx=ctx, note_type=note_type, note_id=note_id)
        changed.append("decision")
    summary = f"Updated {note_type} note #{note_id}: {', '.join(changed)}"
    result = {
        "note_id": note_id,
        "note_type": note_type,
        "title": note.title,
        "changed_fields": changed,
    }
    if tags_now is not None:
        result["tags"] = tags_now
    if decided is not None:
        result["decision"] = decided
    if live_editor is not None:
        result["live_editor"] = live_editor.value
    if live_editor == PushOutcome.FAILED:
        # Saved, but not in the open editor: say so, because an editor that is
        # open keeps the old text and its next autosave writes it back.
        summary += (
            ". The edit is saved, but the live editor could not be updated, so an open "
            "editor may still show the old text and overwrite this edit"
        )
    result["__summary__"] = summary
    if parent_context:
        result["parent_context"] = parent_context
    _with_body_hash(result, note, ctx, wanted="body" in update_fields or base_hash is not None)
    # Undo (`agent/undo.py`): the version this edit replaced, put back while the
    # note is still the one this edit wrote. A folder move is not covered.
    if (
        ctx.capture_undo
        and not update_note_blocker(args)
        and (
            image := note_edit_capture(
                note_type,
                note_id,
                note.title,
                before=replaced_version,
                after=written_version,
            )
        )
    ):
        result[UNDO_KEY] = image
    return result


UPDATE_NOTE = Tool(
    name="update_note",
    description=(
        "Update an existing note's title and/or body text, and/or move a "
        "personal or team note between My-Notes and Team Notes folders. "
        "REQUIRES USER APPROVAL — the user sees your proposed changes before "
        "they are saved. Works on every kind of note: personal, team, shared "
        "(someone else's note shared with the user), task and chat. Edit "
        "rights mirror the note UI: the owner, anyone with an editor grant, "
        "an editor of a team note's folder, any member of a task note's "
        "project, and any member of a chat note's chat. "
        "Use fetch_note first to read the current content before proposing "
        "content changes; use list_note_folders to resolve a folder name to "
        "its id before moving a note with folder_id."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "note_id": {
                "type": "INTEGER",
                "description": "Numeric note id to update.",
            },
            "note_type": {
                "type": "STRING",
                "enum": ["personal", "team", "shared", "task", "chat"],
                "description": (
                    "Which kind of note note_id is. 'personal', 'team' and "
                    "'shared' all name the same personal-note ids (fetch_note "
                    "reports them as 'personal'), so any of the three works."
                ),
            },
            "title": {
                "type": "STRING",
                "description": "New title (1 line). Omit to leave unchanged.",
            },
            "content_text": {
                "type": "STRING",
                "description": (
                    "New body text. This REPLACES the whole body — pass the "
                    "FULL new body (everything the note should contain), "
                    "reproducing every section you are not changing, never "
                    "just the edited part. Start from the note's "
                    "`body_markdown`, which keeps its formatting and chips. "
                    "Omit to leave the body unchanged. "
                    "Pass '' to clear the body." + CHIP_SYNTAX_HINT
                ),
            },
            "folder_id": {
                "type": "INTEGER",
                "description": (
                    "Optional (personal, team or shared notes only): move the "
                    "note into this My-Notes or Team Notes folder. Resolve the "
                    "folder NAME to its id with `list_note_folders` first. Pass "
                    "null to move it back to the top level of My Notes. Omit to "
                    "leave the folder unchanged. Only the owner can move a note "
                    "out of Team Notes."
                ),
            },
        },
        "required": ["note_id", "note_type"],
    },
    run=_run,
    requires_approval=True,
)
