"""Tag the notes that already carry a default tag in their title (MIP-3276).

The Genos MCP skills and agents have written decisions, findings and plans as notes titled
"Decision: ...", "Findings: ..." and "Plan: ...". Those prefixes are the only pattern the tags are
backfilled from: a title that STARTS with a default tag's name and a colon. Nothing is guessed from
a note's body or from other words in its title, and a note that was not written that way stays
untagged until someone tags it.

Additive and idempotent: it adds the default tag a title names and never removes or replaces a tag,
so a second run finds nothing, and a note a person already tagged keeps what it has. The body of a
Genos Skill (a note in a hidden skill folder) is left alone. Dry run unless `apply=True`.

Reports counts and note ids only: a title is what a person wrote, and a report that lands in a log
should not carry it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NoteTag, NoteTagLink
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.services import note_tags
from origin.views.utils.note_role import NOTE_TYPE_CHAT, NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK

# A title that starts with a default tag's name and a colon (ASCII or full-width), in any case.
_TITLE_REGEX = r"^\s*(decision|findings|plan)\s*[:：]"

_FAMILIES = (
    ("personal", NOTE_TYPE_PERSONAL, PersonalNoteMaster),
    ("task", NOTE_TYPE_TASK, TaskNoteMaster),
    ("chat", NOTE_TYPE_CHAT, ChatNoteMaster),
)


@dataclass
class BackfillReport:
    """`family -> default key -> note ids` that were (apply) or would be (dry run) tagged."""

    found: dict[str, dict[str, list[int]]] = field(default_factory=dict)
    already_tagged: int = 0

    @property
    def total(self) -> int:
        return sum(len(ids) for keys in self.found.values() for ids in keys.values())


def _candidates(model, team_id):
    notes = model.objects.filter(title__iregex=_TITLE_REGEX)
    if team_id is not None:
        notes = notes.filter(team=team_id)
    if model is PersonalNoteMaster:
        notes = notes.exclude(folder_id__in=PersonalNoteFolder.skill_folder_ids()).exclude(
            note_id__in=PersonalNoteMaster.skill_subtree_ids()
        )
    return notes.exclude(team__isnull=True).values_list("note_id", "team_id", "title")


def backfill_title_tags(*, apply: bool, team_id=None) -> BackfillReport:
    report = BackfillReport()
    seeded: set[str] = set()
    by_team: dict[tuple[str, str], int | None] = {}
    for family, code, model in _FAMILIES:
        for note_id, note_team, title in _candidates(model, team_id).iterator():
            key = note_tags.default_key_for_title(title)
            if key is None:
                continue
            team = str(note_team)
            if apply and team not in seeded:
                note_tags.ensure_default_tags(team)
                seeded.add(team)
            if (team, key) not in by_team:
                # A dry run seeds nothing: a team without the default has no note with it.
                by_team[(team, key)] = (
                    NoteTag.objects.filter(team=team, default_key=key)
                    .values_list("tag_id", flat=True)
                    .first()
                )
            tag_id = by_team[(team, key)]
            if (
                tag_id is not None
                and NoteTagLink.objects.filter(
                    tag_id=tag_id, note_type=code, note_id=note_id
                ).exists()
            ):
                report.already_tagged += 1
                continue
            report.found.setdefault(family, {}).setdefault(key, []).append(note_id)
            if apply:
                NoteTagLink.objects.get_or_create(tag_id=tag_id, note_type=code, note_id=note_id)
    if apply and report.total:
        for team in seeded:
            note_tags.bump_all_families(team)
    return report
