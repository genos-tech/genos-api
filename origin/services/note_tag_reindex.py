"""Put the tags of notes that already carry one into the search index (MIP-3297).

`backfill_note_tags` (MIP-3276) wrote tags to Postgres; a note's search chunks only carry
`note_tags` after they are re-indexed (MIP-3277). This walks the tagged notes, and only those,
through the metadata-only lane (`note_chunker.ingest_notes`): no embedding while the text is
unchanged, `ts_updated_at` untouched.

Built to be run in production by hand:

* a dry run is the default and writes nothing; it counts per family and per team;
* notes go in small batches of ids (the chunker holds one batch in memory, never the whole set),
  with a pause between batches;
* it refuses to run when more notes than `max_notes` would be touched, so a typo cannot start a
  full reindex;
* it stops on the first error and says where; running it again is safe, because a note whose index
  already carries its tags changes nothing;
* it reports counts and team ids only, never a title.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from django.db.models import Count

from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NoteTagLink
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.views.utils.note_role import NOTE_TYPE_CHAT, NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK

DEFAULT_BATCH_SIZE = 25
DEFAULT_MAX_NOTES = 2000

_FAMILIES = (
    ("personal", NOTE_TYPE_PERSONAL, PersonalNoteMaster),
    ("task", NOTE_TYPE_TASK, TaskNoteMaster),
    ("chat", NOTE_TYPE_CHAT, ChatNoteMaster),
)


class NoteTagReindexError(Exception):
    """The run stopped; the message has counts and a family, never a title."""


@dataclass
class ReindexReport:
    # family -> team id -> number of tagged notes
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    processed: int = 0
    metadata_only: int = 0
    changed: int = 0
    unchanged: int = 0

    @property
    def total(self) -> int:
        return sum(n for teams in self.counts.values() for n in teams.values())

    def family_total(self, family: str) -> int:
        return sum(self.counts.get(family, {}).values())


def _tagged_notes(code: int, model, team_id):
    """The notes of one family that carry a tag and that the indexer would index."""
    notes = model.objects.filter(
        note_id__in=NoteTagLink.objects.filter(note_type=code).values("note_id")
    ).exclude(team__isnull=True)
    if team_id is not None:
        notes = notes.filter(team_id=team_id)
    if model is PersonalNoteMaster:
        notes = notes.exclude(folder_id__in=PersonalNoteFolder.skill_folder_ids()).exclude(
            note_id__in=PersonalNoteMaster.skill_subtree_ids()
        )
    return notes


def plan(team_id=None) -> ReindexReport:
    report = ReindexReport()
    for family, code, model in _FAMILIES:
        rows = (
            _tagged_notes(code, model, team_id)
            .order_by()
            .values("team_id")
            .annotate(n=Count("note_id"))
        )
        counts = {str(r["team_id"]): r["n"] for r in rows if r["n"]}
        if counts:
            report.counts[family] = counts
    return report


def reindex_tagged_notes(
    *,
    apply: bool,
    team_id=None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    sleep: float = 1.0,
    max_notes: int = DEFAULT_MAX_NOTES,
    progress: Callable[[str], None] = lambda line: None,
    sleeper: Callable[[float], None] | None = None,
) -> ReindexReport:
    from origin.search_engine.chunkers.note_chunker import ingest_notes  # noqa: PLC0415
    from origin.search_engine.ingestion import IngestionStats  # noqa: PLC0415

    sleeper = sleeper or time.sleep
    if batch_size < 1:
        raise NoteTagReindexError("--batch-size must be at least 1.")
    report = plan(team_id)
    if not apply:
        return report
    if report.total > max_notes:
        raise NoteTagReindexError(
            f"{report.total} tagged notes would be re-indexed, more than --max-notes "
            f"({max_notes}). Nothing was written. Limit it with --team, or raise --max-notes "
            "on purpose."
        )

    done_overall = 0
    first_batch = True
    for family, code, model in _FAMILIES:
        total = report.family_total(family)
        if not total:
            continue
        last_id = 0
        done = 0
        batch_no = 0
        while True:
            ids = list(
                _tagged_notes(code, model, team_id)
                .filter(note_id__gt=last_id)
                .order_by("note_id")
                .values_list("note_id", flat=True)[:batch_size]
            )
            if not ids:
                break
            if not first_batch and sleep:
                sleeper(sleep)
            first_batch = False
            batch_no += 1
            stats = IngestionStats()
            try:
                ingest_notes(code, ids, stats, abort_after_errors=1)
            except Exception as exc:  # noqa: BLE001
                raise NoteTagReindexError(
                    f"Stopped at {family} batch {batch_no} after {done_overall} note(s): "
                    f"{type(exc).__name__}. Fix it and run again (safe)."
                ) from exc
            if stats.errors:
                raise NoteTagReindexError(
                    f"Stopped at {family} batch {batch_no} after {done_overall} note(s): "
                    f"{len(stats.errors)} error(s), first: {stats.errors[0][:200]}. "
                    "Fix it and run again (safe)."
                )
            last_id = ids[-1]
            done += len(ids)
            done_overall += len(ids)
            report.processed += stats.entities_processed
            report.metadata_only += stats.chunks_metadata_only
            report.changed += stats.chunks_changed
            report.unchanged += stats.chunks_unchanged
            progress(
                f"  {family}: {done}/{total} notes "
                f"(chunks: {stats.chunks_metadata_only} metadata-only, "
                f"{stats.chunks_changed} changed, {stats.chunks_unchanged} unchanged)"
            )
    return report
