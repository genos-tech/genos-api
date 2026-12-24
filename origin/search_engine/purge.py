"""Purge deleted entities' chunks from OpenSearch + the RagChunk table.

Ingestion (`ingestion.py`) only cleans up chunks when an entity is
*regenerated* — and every chunker filters deleted rows out of iteration,
so an entity that is deleted (hard `.delete()` or an `is_deleted` /
`deleted_at` soft flag) is simply never revisited and its chunks stay
searchable forever. This module is the missing delete path. Two layers:

  * `purge_entities(pairs)` / `purge_chunks(ids)` — exact removal for
    callers that already know what died. The `purge_*` wrappers below
    are best-effort (never raise) so the delete views can call them
    in-request without adding a failure mode; a lost purge is retried
    by the sweep.
  * `sweep_orphans()` — walk every entity tracked in `RagChunk`, verify
    the backing row still exists (and is live where the model
    soft-deletes), and purge the dead ones. Runs after every
    `opensearch_reindex` pass, so cleanup lag is bounded by the cron
    cadence even for paths with no hook (project-delete cascades,
    channel soft-deletes, demo-user cleanup, ...).

Fail-safe rules the sweep MUST keep:
  * An entity id that doesn't parse, or an entity_type the sweep doesn't
    know, is KEPT and logged — never purged. A parser bug must not be
    able to empty the index.
  * OpenSearch deletes run before the RagChunk rows are removed, and only
    the rows of chunks whose delete SUCCEEDED (or 404'd) are removed, so a
    failed delete leaves its tracking row in place and the next sweep
    retries.

Known limitation: a `spotlight_answer` / `conversation` chunk is purged
only when its `AgentRun` row is gone (a `spotlight_answer` chunk also when its
asker withdrew it or opted out of sharing, or it was asked from a thread / note:
the cheap, DB-only half of the collection rule, `shared_answers.still_shareable`).
An old answer whose *sources* were since deleted keeps its (already-collected)
text until the run itself is deleted — re-auditing every run's source ACLs per
sweep is deliberately out of scope (see `source_visibility.py` for the
rule). That includes the run's @/# mentions (MIP-980): the sweep will not narrow
or remove an already-collected answer because of a mention; the
`rejudge_team_answers` command does that on demand. What the index still holds
is not shown for that: the search view judges every answer hit again before it
returns it (`shared_answers.readable_hits`, MIP-3074).
"""

from __future__ import annotations

import logging
import uuid as uuid_mod
from collections import defaultdict
from typing import Iterable, Optional

from opensearchpy import helpers as os_helpers

from origin.search_engine import bulk_errors
from origin.search_engine.models import RagChunk
from origin.search_engine.opensearch_client import get_client, get_index_alias

log = logging.getLogger(__name__)

_BATCH = 500


# --------------------------------------------------------------------------- #
# Core purge                                                                  #
# --------------------------------------------------------------------------- #


def purge_chunks(chunk_ids: list[str], *, refresh: bool = True) -> int:
    """Delete specific chunks from OpenSearch and RagChunk. Returns the
    number of tracking rows removed.

    A chunk whose OpenSearch delete failed KEEPS its tracking row (a 404
    is success: the doc is already gone). `sweep_orphans` walks `RagChunk`,
    so a row dropped after a failed delete would leave a document in the
    index that nothing can ever find again; with the row kept, the next
    sweep retries. Does not raise on a per-document or transport failure
    (the rows are kept and the error is logged); the best-effort hooks
    below rely on that."""
    if not chunk_ids:
        return 0
    alias = get_index_alias()
    actions = [{"_op_type": "delete", "_index": alias, "_id": cid} for cid in chunk_ids]
    _, errors = os_helpers.bulk(
        get_client(),
        actions,
        chunk_size=_BATCH,
        raise_on_error=False,
        raise_on_exception=False,
        refresh=refresh,
    )
    # A 404 means the doc was already gone (e.g. tracking drift) — that's
    # the outcome we wanted; only report real failures.
    real_errors = [e for e in errors if bulk_errors.error_info(e)[0] != 404]
    failed = bulk_errors.failed_ids(real_errors, chunk_ids)
    if real_errors:
        log.error("Purge bulk reported %d errors", len(real_errors))
        for err in real_errors[:5]:
            status, etype = bulk_errors.error_info(err)
            log.warning("  status=%s type=%s", status, etype)
    deleted = 0
    deletable = [cid for cid in chunk_ids if cid not in failed]
    for i in range(0, len(deletable), _BATCH):
        batch = deletable[i : i + _BATCH]
        deleted += RagChunk.objects.filter(chunk_id__in=batch).delete()[0]
    return deleted


def purge_entities(pairs: Iterable[tuple[str, str]], *, refresh: bool = True) -> int:
    """Delete every chunk tracked under the given (entity_type, entity_id)
    pairs. Returns the number of chunks removed."""
    return purge_chunks(_tracked_chunk_ids(pairs), refresh=refresh)


def _tracked_chunk_ids(pairs: Iterable[tuple[str, str]]) -> list[str]:
    """Every chunk id `RagChunk` tracks under the given (entity_type,
    entity_id) pairs."""
    by_type: dict[str, list[str]] = defaultdict(list)
    for etype, eid in pairs:
        by_type[etype].append(eid)

    chunk_ids: list[str] = []
    for etype, eids in by_type.items():
        for i in range(0, len(eids), _BATCH):
            chunk_ids.extend(
                RagChunk.objects.filter(
                    entity_type=etype, entity_id__in=eids[i : i + _BATCH]
                ).values_list("chunk_id", flat=True)
            )
    return chunk_ids


# --------------------------------------------------------------------------- #
# Best-effort hooks for the delete views                                      #
# --------------------------------------------------------------------------- #
#
# All of these swallow every exception: a purge failure must never fail
# the user's delete. The orphan sweep retries anything a hook missed.

_NOTE_TYPE_CODE = {"personal": 1, "task": 2, "chat": 3}


def purge_task(task_id) -> None:
    """Task deleted (hard delete, or milestone-path soft delete)."""
    try:
        purge_entities([("task", f"task:{task_id}")])
    except Exception:  # noqa: BLE001
        log.exception("Best-effort purge failed for task %s", task_id)


def purge_chat(channel_id, kind) -> None:
    """A chat deleted (soft or hard): drop its main-timeline, thread and thread-summary chunks.

    Without this a deleted chat's messages stay searchable until the next reindex's orphan sweep
    finds the channel gone (`sweep_orphans`), which is up to a cron cadence later. Matched by
    entity-id prefix, so every thread of the chat goes with it.
    """
    try:
        from django.db.models import Q

        from origin.search_engine.chunkers.base import CHAT_TYPE_LABEL

        label = CHAT_TYPE_LABEL.get(int(kind))
        if label is None:
            return
        main = f"{label}:{channel_id}"
        summaries = f"thread_summary:{int(kind)}:{channel_id}:"
        ids = list(
            RagChunk.objects.filter(
                Q(entity_type="chat", entity_id=main)
                | Q(entity_type="chat", entity_id__startswith=f"{main}:thread:")
                | Q(entity_type="thread_summary", entity_id__startswith=summaries)
            ).values_list("chunk_id", flat=True)
        )
        if ids:
            purge_chunks(ids)
    except Exception:  # noqa: BLE001
        log.exception("Best-effort purge failed for chat %s", channel_id)


def purge_own_chat_copies(user_id: str, channel_ids) -> None:
    """The copies of these direct messages that only `user_id` finds (`own_chunk_id`), with their
    threads: the account is gone."""
    try:
        from origin.models.chat.unified_models import ChannelKind
        from origin.search_engine.chunkers.base import CHAT_TYPE_LABEL, own_chunk_id

        label = CHAT_TYPE_LABEL[ChannelKind.DM]
        ids: list[str] = []
        for channel_id in channel_ids:
            ids += RagChunk.objects.filter(
                entity_type="chat",
                entity_id__startswith=f"{label}:{channel_id}",
                chunk_id__startswith=own_chunk_id(user_id, ""),
            ).values_list("chunk_id", flat=True)
        if ids:
            purge_chunks(ids)
    except Exception:  # noqa: BLE001
        log.exception("Best-effort purge of a deleted account's own chat copies failed")


def purge_thread_summaries(triples) -> None:
    """Thread summaries deleted (MIP-1802): drop their `thread_summary:<kind>:<chat>:<thread>` chunk.

    `triples` is `(chat_type, chat_id, thread_id)` of rows the caller has already deleted. The
    chunk id IS the entity id (`thread_summary_chunker`), so the deterministic id is targeted as
    well as the tracked ones: a delete a person asked for must not depend on `RagChunk` having
    kept up with the index. A 404 counts as success in `purge_chunks`. Best-effort like its
    siblings; `sweep_orphans` retries what this misses (the summary row is gone, so it reads dead).
    """
    eids = [f"thread_summary:{int(kind)}:{chat}:{thread}" for kind, chat, thread in triples]
    if not eids:
        return
    try:
        chunk_ids = dict.fromkeys(_tracked_chunk_ids([("thread_summary", eid) for eid in eids]))
        chunk_ids.update(dict.fromkeys(eids))
        purge_chunks(list(chunk_ids))
    except Exception:  # noqa: BLE001
        log.exception("Best-effort purge failed for %d thread summar(ies)", len(eids))


def purge_milestone(milestone_id) -> None:
    try:
        purge_entities([("milestone", f"milestone:{milestone_id}")])
    except Exception:  # noqa: BLE001
        log.exception("Best-effort purge failed for milestone %s", milestone_id)


def purge_note(note_type_label: str, note_id) -> None:
    """Note deleted. Also purges the note's summary chunks — the
    `NoteSummary` row is keyed (note_type, note_id) with no FK, so it
    survives the note's hard delete."""
    code = _NOTE_TYPE_CODE.get(note_type_label)
    pairs = [("note", f"note:{note_type_label}:{note_id}")]
    if code is not None:
        pairs.append(("note_summary", f"note_summary:{code}:{note_id}"))
    try:
        purge_entities(pairs)
    except Exception:  # noqa: BLE001
        log.exception("Best-effort purge failed for note %s:%s", note_type_label, note_id)


def purge_note_folders(folder_ids) -> None:
    """Folders deleted, or their access narrowed (the reindexer restores a
    narrowed folder with its new, smaller ACL). Best-effort, like the note
    purge beside it; the sweep retries a delete this misses."""
    pairs = [("note_folder", f"note_folder:{fid}") for fid in folder_ids]
    if not pairs:
        return
    try:
        purge_entities(pairs)
    except Exception:  # noqa: BLE001
        log.exception("Best-effort purge failed for note folders %s", sorted(folder_ids))


def purge_todo_item(item_id) -> None:
    """Todo item deleted. The entity id embeds the group's local_date
    (`todo:<date>:item:<id>`) which the caller no longer has after the
    delete, so match on the stable `:item:<id>` suffix instead."""
    try:
        pairs = [
            ("todo", eid)
            for eid in RagChunk.objects.filter(
                entity_type="todo", entity_id__endswith=f":item:{item_id}"
            )
            .values_list("entity_id", flat=True)
            .distinct()
        ]
        if pairs:
            purge_entities(pairs)
    except Exception:  # noqa: BLE001
        log.exception("Best-effort purge failed for todo item %s", item_id)


def purge_task_comment(task_id, comment_id) -> None:
    """Task comment soft-deleted. Chunk-level (not entity-level): the
    task entity stays live, only the one comment chunk dies."""
    try:
        purge_chunks([f"task:{task_id}:comment:{comment_id}"])
    except Exception:  # noqa: BLE001
        log.exception("Best-effort purge failed for task %s comment %s", task_id, comment_id)


# The two index lanes an `AgentRun` can feed. Both name their single chunk
# after the entity (`<lane>:<run_id>`; see the two chunkers).
AGENT_RUN_LANES = ("conversation", "spotlight_answer")


def purge_agent_runs(run_ids, *, lanes: Iterable[str] = AGENT_RUN_LANES) -> None:
    """Agent runs deleted (or, with `lanes`, withdrawn from one lane): drop
    their `conversation:<run_id>` and `spotlight_answer:<run_id>` chunks.

    The caller passes ids it has already deleted, so this does not look the
    runs up. It targets the tracked chunks AND the deterministic chunk ids:
    a delete the user asked for must not depend on `RagChunk` having kept up
    with the index (a document with no tracking row is invisible to the
    sweep). Deleting an id that was never indexed is a 404, which
    `purge_chunks` counts as success.

    Best-effort like its siblings: OpenSearch being down must not fail the
    caller. When the runs are gone, `sweep_orphans` retries what this
    missed (the tracking rows of failed deletes are kept).
    """
    ids = [str(r) for r in run_ids]
    lanes = tuple(lanes)
    if not ids or not lanes:
        return
    try:
        pairs = [(lane, f"{lane}:{rid}") for lane in lanes for rid in ids]
        chunk_ids = dict.fromkeys(_tracked_chunk_ids(pairs))
        chunk_ids.update(dict.fromkeys(eid for _, eid in pairs))
        purge_chunks(list(chunk_ids))
    except Exception:  # noqa: BLE001
        log.exception("Best-effort purge failed for %d agent run(s)", len(ids))


# --------------------------------------------------------------------------- #
# Deleted teams                                                               #
# --------------------------------------------------------------------------- #


def purge_team_chunks(team_id) -> None:
    """A team row was deleted: drop every chunk tracked under its `team_id`.

    Best-effort like its siblings (never raises); `sweep_orphans` retries what this misses, because
    the team no longer exists (`dead_team_ids`). Targets the tracked chunks only: the team's agent
    runs are deleted by the team purge itself, and a chunk with no tracking row is invisible to
    every sweep (healed by a recreate + full reindex).
    """
    try:
        ids = list(RagChunk.objects.filter(team_id=team_id).values_list("chunk_id", flat=True))
        if ids:
            purge_chunks(ids)
    except Exception:  # noqa: BLE001
        log.exception("Best-effort purge failed for the chunks of a deleted team")


def dead_team_ids() -> list:
    """Team ids that have chunks in `RagChunk` but no `TeamMaster` row (hard-deleted teams).

    A soft-closed team (`is_deleted`) still has its row: it is `purge_closed_teams`' job, which
    removes the chunks together with the rest of the team. Only a team that is GONE is dead here.
    """
    from origin.models.common.team_models import TeamMaster

    tracked = set(RagChunk.objects.values_list("team_id", flat=True).distinct())
    if not tracked:
        return []
    live = set()
    ids = list(tracked)
    for i in range(0, len(ids), _BATCH):
        live.update(
            TeamMaster._base_manager.filter(team_id__in=ids[i : i + _BATCH]).values_list(
                "team_id", flat=True
            )
        )
    return sorted(tracked - live, key=str)


# --------------------------------------------------------------------------- #
# Orphan sweep                                                                #
# --------------------------------------------------------------------------- #


def sweep_orphans(*, dry_run: bool = False) -> dict:
    """Purge chunks whose backing entity no longer exists (or is
    soft-deleted). Driven by the RagChunk tracking table — an OpenSearch
    doc with no tracking row is invisible here (that drift is healed by
    `opensearch_setup --recreate` + full reindex, not by this sweep).

    Returns a stats dict; with `dry_run` nothing is deleted and the
    stats report what *would* be purged.
    """
    stats = {
        "entities_scanned": 0,
        "entities_purged": 0,
        "chunks_purged": 0,
        "kept_unparseable": 0,
        "kept_unknown_type": 0,
        "dead_teams": 0,
        "dead_team_chunks": 0,
        "purged_by_type": defaultdict(int),
    }

    # A team that no longer exists takes all its chunks with it, whatever their entity still says
    # (an agent run of a deleted team survives its team: the run row has no foreign key to it).
    dead_teams = dead_team_ids()
    stats["dead_teams"] = len(dead_teams)
    dead_team_chunk_ids: list[str] = []
    for i in range(0, len(dead_teams), _BATCH):
        dead_team_chunk_ids.extend(
            RagChunk.objects.filter(team_id__in=dead_teams[i : i + _BATCH]).values_list(
                "chunk_id", flat=True
            )
        )
    stats["dead_team_chunks"] = len(dead_team_chunk_ids)
    team_chunks_purged = 0
    if dead_team_chunk_ids and not dry_run:
        team_chunks_purged = purge_chunks(dead_team_chunk_ids, refresh=False)

    ids_by_type: dict[str, list[str]] = defaultdict(list)
    entity_rows = RagChunk.objects.values_list("entity_type", "entity_id").distinct()
    if dead_teams:
        entity_rows = entity_rows.exclude(team_id__in=dead_teams)
    for etype, eid in entity_rows.iterator():
        ids_by_type[etype].append(eid)
        stats["entities_scanned"] += 1

    dead_pairs: list[tuple[str, str]] = []
    for etype, eids in ids_by_type.items():
        resolver = _RESOLVERS.get(etype)
        if resolver is None:
            # Unknown type (e.g. a chunker added without updating the
            # sweep): keep, loudly. Purging here would delete live data.
            log.warning(
                "Orphan sweep: unknown entity_type %r (%d entities) — skipped",
                etype,
                len(eids),
            )
            stats["kept_unknown_type"] += len(eids)
            continue
        for i in range(0, len(eids), _BATCH):
            batch = eids[i : i + _BATCH]
            dead, unparseable = resolver(batch)
            stats["kept_unparseable"] += unparseable
            for eid in dead:
                dead_pairs.append((etype, eid))
                stats["purged_by_type"][etype] += 1

    stats["entities_purged"] = len(dead_pairs)
    if dry_run:
        stats["chunks_purged"] = stats["dead_team_chunks"] + sum(
            RagChunk.objects.filter(entity_type=etype, entity_id=eid).count()
            for etype, eid in dead_pairs
        )
    else:
        # Defer per-batch refresh; one refresh at the end (mirrors
        # ingest_all's deferred-refresh policy).
        stats["chunks_purged"] = team_chunks_purged + (
            purge_entities(dead_pairs, refresh=False) if dead_pairs else 0
        )
    if not dry_run and (dead_pairs or dead_team_chunk_ids):
        try:
            get_client().indices.refresh(index=get_index_alias())
        except Exception:  # noqa: BLE001 — refresh failure is non-fatal
            log.exception("Post-sweep refresh failed; deletes apply on next refresh.")

    stats["purged_by_type"] = dict(stats["purged_by_type"])
    return stats


# --------------------------------------------------------------------------- #
# Per-type liveness resolvers                                                 #
#                                                                             #
# Each takes a batch of entity ids and returns (dead_ids, unparseable_count). #
# "Live" mirrors the corresponding chunker's iteration filter — an entity     #
# the chunker would still emit must never be reported dead.                   #
# --------------------------------------------------------------------------- #


def _int_after(eid: str, prefix: str) -> Optional[int]:
    if not eid.startswith(prefix):
        return None
    try:
        return int(eid[len(prefix) :])
    except ValueError:
        return None


def _uuid(value: str):
    try:
        return uuid_mod.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None


def _resolve_tasks(eids: list[str]) -> tuple[set[str], int]:
    from origin.models.task.task_models import TaskMaster

    by_pk: dict[int, str] = {}
    unparseable = 0
    for eid in eids:
        pk = _int_after(eid, "task:")
        if pk is None:
            unparseable += 1
        else:
            by_pk[pk] = eid
    live = set(
        TaskMaster.objects.filter(
            task_id__in=by_pk.keys(), is_deleted=False, is_init_task=False
        ).values_list("task_id", flat=True)
    )
    return {eid for pk, eid in by_pk.items() if pk not in live}, unparseable


def _resolve_milestones(eids: list[str]) -> tuple[set[str], int]:
    from origin.models.task.milestone_models import MilestoneMaster

    by_pk: dict[int, str] = {}
    unparseable = 0
    for eid in eids:
        pk = _int_after(eid, "milestone:")
        if pk is None:
            unparseable += 1
        else:
            by_pk[pk] = eid
    live = set(
        MilestoneMaster.objects.filter(milestone_id__in=by_pk.keys(), is_deleted=False).values_list(
            "milestone_id", flat=True
        )
    )
    return {eid for pk, eid in by_pk.items() if pk not in live}, unparseable


def _note_model(code_or_label):
    from origin.models.note.chat_note_models import ChatNoteMaster
    from origin.models.note.personal_note_models import PersonalNoteMaster
    from origin.models.note.task_note_models import TaskNoteMaster

    return {
        "personal": PersonalNoteMaster,
        "task": TaskNoteMaster,
        "chat": ChatNoteMaster,
        1: PersonalNoteMaster,
        2: TaskNoteMaster,
        3: ChatNoteMaster,
    }.get(code_or_label)


def _resolve_notes(eids: list[str]) -> tuple[set[str], int]:
    # note:<label>:<id>
    by_label: dict[str, dict[int, str]] = defaultdict(dict)
    unparseable = 0
    for eid in eids:
        parts = eid.split(":")
        pk = None
        if len(parts) == 3 and parts[0] == "note":
            try:
                pk = int(parts[2])
            except ValueError:
                pk = None
        if pk is None or _note_model(parts[1]) is None:
            unparseable += 1
            continue
        by_label[parts[1]][pk] = eid

    dead: set[str] = set()
    for label, by_pk in by_label.items():
        model = _note_model(label)
        live = set(model.objects.filter(note_id__in=by_pk.keys()).values_list("note_id", flat=True))
        if label == "personal":
            live -= _skill_note_ids(by_pk.keys())
        dead.update(eid for pk, eid in by_pk.items() if pk not in live)
    return dead, unparseable


def _skill_note_ids(note_ids) -> set[int]:
    """The personal notes among `note_ids` that are a Genos Skill's body (filed in the hidden
    skills folder). They are never indexed (MIP-2121), so a chunk already in the index from before
    that rule is dead here and the sweep removes it."""
    from origin.models.note.personal_note_models import PersonalNoteMaster

    return PersonalNoteMaster.skill_body_ids(note_ids)


def _resolve_note_folders(eids: list[str]) -> tuple[set[str], int]:
    from origin.models.note.personal_note_models import PersonalNoteFolder

    by_pk: dict[int, str] = {}
    unparseable = 0
    for eid in eids:
        pk = _int_after(eid, "note_folder:")
        if pk is None:
            unparseable += 1
        else:
            by_pk[pk] = eid
    # The hidden Genos-Skills folder is never indexed (MIP-2121), so an old chunk of it is dead.
    live = set(
        PersonalNoteFolder.objects.filter(folder_id__in=by_pk.keys())
        .exclude(scope=PersonalNoteFolder.SCOPE_SKILL)
        .values_list("folder_id", flat=True)
    )
    return {eid for pk, eid in by_pk.items() if pk not in live}, unparseable


def _resolve_note_summaries(eids: list[str]) -> tuple[set[str], int]:
    # note_summary:<code>:<id> — live iff the NoteSummary row AND the
    # underlying note both still exist (the summary row has no FK, so it
    # survives the note's hard delete).
    from origin.search_engine.models import NoteSummary

    by_code: dict[int, dict[int, str]] = defaultdict(dict)
    unparseable = 0
    for eid in eids:
        parts = eid.split(":")
        code = pk = None
        if len(parts) == 3 and parts[0] == "note_summary":
            try:
                code, pk = int(parts[1]), int(parts[2])
            except ValueError:
                code = pk = None
        if pk is None or _note_model(code) is None:
            unparseable += 1
            continue
        by_code[code][pk] = eid

    dead: set[str] = set()
    for code, by_pk in by_code.items():
        model = _note_model(code)
        live_notes = set(
            model.objects.filter(note_id__in=by_pk.keys()).values_list("note_id", flat=True)
        )
        live_summaries = set(
            NoteSummary.objects.filter(note_type=code, note_id__in=by_pk.keys()).values_list(
                "note_id", flat=True
            )
        )
        if code == 1:
            live_notes -= _skill_note_ids(by_pk.keys())
        live = live_notes & live_summaries
        dead.update(eid for pk, eid in by_pk.items() if pk not in live)
    return dead, unparseable


def _live_channel_uuids(by_kind: dict[int, set]) -> set:
    from origin.models.chat.unified_models import Channel

    live: set = set()
    for kind, cuuids in by_kind.items():
        live.update(
            Channel.objects.filter(kind=kind, id__in=cuuids, is_deleted=False).values_list(
                "id", flat=True
            )
        )
    return live


def _roots_with_live_replies(root_uuids: set) -> set:
    """Roots that still anchor a chat *thread entity*. Mirrors
    chat_chunker emission exactly: a thread entity exists iff at least
    one live reply points at the root (a live root with no live replies
    is a plain main-timeline message — its old thread chunks are dead)."""
    from origin.models.chat.unified_models import Message

    return set(
        Message.all_rows.filter(thread_root_id__in=root_uuids, deleted_at__isnull=True).values_list(
            "thread_root_id", flat=True
        )
    )


def _roots_with_any_live_message(root_uuids: set) -> set:
    """Roots whose thread still has ANY live message (root or reply).
    Used for `thread_summary` liveness — the summary text derives from
    the thread's messages, so it dies only when they're all gone."""
    from origin.models.chat.unified_models import Message

    live = set(
        Message.objects.filter(id__in=root_uuids, deleted_at__isnull=True).values_list(
            "id", flat=True
        )
    )
    live.update(_roots_with_live_replies(root_uuids - live))
    return live


def _chat_kind_by_label() -> dict[str, int]:
    from origin.search_engine.chunkers.base import CHAT_TYPE_LABEL

    return {label: code for code, label in CHAT_TYPE_LABEL.items()}


def _resolve_chats(eids: list[str]) -> tuple[set[str], int]:
    # <label>:<channel-uuid>                  (main timeline)
    # <label>:<channel-uuid>:thread:<uuid>    (thread)
    kind_by_label = _chat_kind_by_label()
    unparseable = 0
    parsed: list[tuple[str, int, object, Optional[object]]] = []
    for eid in eids:
        parts = eid.split(":")
        kind = kind_by_label.get(parts[0])
        cuuid = _uuid(parts[1]) if len(parts) >= 2 else None
        root = None
        if len(parts) == 4 and parts[2] == "thread":
            root = _uuid(parts[3])
            ok = kind is not None and cuuid is not None and root is not None
        else:
            ok = len(parts) == 2 and kind is not None and cuuid is not None
        if not ok:
            unparseable += 1
            continue
        parsed.append((eid, kind, cuuid, root))

    by_kind: dict[int, set] = defaultdict(set)
    root_uuids: set = set()
    for _, kind, cuuid, root in parsed:
        by_kind[kind].add(cuuid)
        if root is not None:
            root_uuids.add(root)

    live_channels = _live_channel_uuids(by_kind)
    live_roots = _roots_with_live_replies(root_uuids) if root_uuids else set()

    dead: set[str] = set()
    for eid, _kind, cuuid, root in parsed:
        if cuuid not in live_channels:
            dead.add(eid)
        elif root is not None and root not in live_roots:
            dead.add(eid)
    return dead, unparseable


def _resolve_thread_summaries(eids: list[str]) -> tuple[set[str], int]:
    # thread_summary:<chat_type>:<channel-uuid>:<thread-uuid> — live iff
    # the ThreadSummary row exists AND the channel is live AND the thread
    # still has a live message.
    from origin.search_engine.models import ThreadSummary

    unparseable = 0
    parsed: list[tuple[str, int, object, object]] = []
    for eid in eids:
        parts = eid.split(":")
        ok = len(parts) == 4 and parts[0] == "thread_summary"
        code = cuuid = root = None
        if ok:
            try:
                code = int(parts[1])
            except ValueError:
                ok = False
        if ok:
            cuuid, root = _uuid(parts[2]), _uuid(parts[3])
            ok = cuuid is not None and root is not None
        if not ok:
            unparseable += 1
            continue
        parsed.append((eid, code, cuuid, root))

    if not parsed:
        return set(), unparseable

    triples = {(code, cuuid, root) for _, code, cuuid, root in parsed}
    existing = set(
        ThreadSummary.objects.filter(
            chat_type__in={t[0] for t in triples},
            chat_id__in={t[1] for t in triples},
            thread_id__in={t[2] for t in triples},
        ).values_list("chat_type", "chat_id", "thread_id")
    )

    by_kind: dict[int, set] = defaultdict(set)
    for _, code, cuuid, _root in parsed:
        by_kind[code].add(cuuid)
    live_channels = _live_channel_uuids(by_kind)
    live_roots = _roots_with_any_live_message({root for _, _, _, root in parsed})

    dead: set[str] = set()
    for eid, code, cuuid, root in parsed:
        if (
            (code, cuuid, root) not in existing
            or cuuid not in live_channels
            or root not in live_roots
        ):
            dead.add(eid)
    return dead, unparseable


def _resolve_todos(eids: list[str]) -> tuple[set[str], int]:
    # todo:<YYYY-MM-DD>:item:<id>
    from origin.models.chat.todo_models import ToDoItem

    by_pk: dict[int, list[str]] = defaultdict(list)
    unparseable = 0
    for eid in eids:
        parts = eid.split(":")
        pk = None
        if len(parts) == 4 and parts[0] == "todo" and parts[2] == "item":
            try:
                pk = int(parts[3])
            except ValueError:
                pk = None
        if pk is None:
            unparseable += 1
            continue
        by_pk[pk].append(eid)
    live = set(ToDoItem.objects.filter(item_id__in=by_pk.keys()).values_list("item_id", flat=True))
    dead: set[str] = set()
    for pk, ids in by_pk.items():
        if pk not in live:
            dead.update(ids)
    return dead, unparseable


def _resolve_agent_runs(prefix: str, *, keep=None):
    """Resolver for the two lanes built off `AgentRun`: a chunk is dead once
    its run is gone. `keep`, when given, narrows the live runs further (it
    receives the queryset of existing runs and returns the ones the lane
    would still collect), so a chunk of a run that still exists but is no
    longer collected is reported dead as well."""

    def resolve(eids: list[str]) -> tuple[set[str], int]:
        from origin.search_engine.models import AgentRun

        by_pk: dict[object, str] = {}
        unparseable = 0
        for eid in eids:
            run_uuid = _uuid(eid[len(prefix) :]) if eid.startswith(prefix) else None
            if run_uuid is None:
                unparseable += 1
            else:
                by_pk[run_uuid] = eid
        runs = AgentRun.objects.filter(run_id__in=by_pk.keys())
        if keep is not None:
            runs = keep(runs)
        live = set(runs.values_list("run_id", flat=True))
        return {eid for pk, eid in by_pk.items() if pk not in live}, unparseable

    return resolve


def _still_shareable(runs):
    # Lazy: the shared rule lives with the chunker's package.
    from origin.search_engine import shared_answers

    return shared_answers.still_shareable(runs)


_RESOLVERS = {
    "task": _resolve_tasks,
    "milestone": _resolve_milestones,
    "note": _resolve_notes,
    "note_folder": _resolve_note_folders,
    "note_summary": _resolve_note_summaries,
    "chat": _resolve_chats,
    "thread_summary": _resolve_thread_summaries,
    "todo": _resolve_todos,
    "conversation": _resolve_agent_runs("conversation:"),
    # Also dead: the asker withdrew the answer or opted out of sharing. The
    # immediate purge on those actions can miss (OpenSearch down), and the run
    # row survives, so without this the chunk would outlive the choice.
    "spotlight_answer": _resolve_agent_runs("spotlight_answer:", keep=_still_shareable),
}
