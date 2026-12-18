"""Tags on notes (MIP-3276): the one place that reads and writes `NoteTag` / `NoteTagLink`.

The REST views, the in-app agent tools, the MCP tools and the backfill command all go through
here, so a tag means the same thing on every surface:

* the vocabulary is the TEAM's (`NoteTag`); a note of any family — personal, team, shared, task or
  chat — carries any number of its team's tags (`NoteTagLink`, keyed on `(note_type, note_id)`);
* a team starts with the defaults Decision, Findings and Plan, seeded on first use
  (`ensure_default_tags`), never in a migration or a signal, so a team created tomorrow gets them
  too and no team-creation path has to remember;
* names are matched case-insensitively, so "decision" from an agent lands on "Decision";
* assigning is a SET (the caller sends the tags the note should end up with), like folder tags.

Who may do what is decided by the callers (`views/note/note_tag_views.py`, the tools): this module
checks only that every tag belongs to the note's team.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from typing import Any

from django.db import IntegrityError, transaction

from origin.models.note.common_note_models import NoteTag, NoteTagLink
from origin.services import after_save, change_feed
from origin.views.utils.note_role import NOTE_TYPE_CHAT, NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK

log = logging.getLogger(__name__)

MAX_TAG_NAME = 40
# More than this on one note is clutter, not classification.
MAX_TAGS_PER_NOTE = 10

# (default_key, name, background, text colour). The colours are entries of the shared tag palette.
DEFAULT_TAGS: tuple[tuple[str, str, str, str], ...] = (
    ("decision", "Decision", "#ffa823", "#000000"),
    ("findings", "Findings", "#4682b4", "#ffffff"),
    ("plan", "Plan", "#2e8b57", "#ffffff"),
)

NOTE_TYPES = (NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK, NOTE_TYPE_CHAT)


class NoteTagError(Exception):
    """A refusal with words for the caller (a 400 over REST, a tool error elsewhere)."""


def clean_name(raw: Any) -> str:
    """A tag name as stored: trimmed, 1 to `MAX_TAG_NAME` characters."""
    name = " ".join(str(raw or "").split())
    if not name or len(name) > MAX_TAG_NAME:
        raise NoteTagError(f"A tag name must be 1-{MAX_TAG_NAME} characters.")
    return name


def tag_dict(tag: NoteTag) -> dict[str, Any]:
    return {
        "tagId": tag.tag_id,
        "name": tag.name,
        "color": tag.color,
        "textColor": tag.text_color,
        "isDefault": tag.default_key is not None,
        "createdBy": tag.created_by_id,
    }


def ensure_default_tags(team_id) -> None:
    """Give the team its default tags if it has not got them. Cheap when it has: one query.

    A team that already made a tag called "Decision" keeps it: the row is adopted as the default
    rather than a second one being added next to it."""
    if team_id is None:
        return
    have = set(
        NoteTag.objects.filter(team=team_id, default_key__isnull=False).values_list(
            "default_key", flat=True
        )
    )
    for key, name, color, text_color in DEFAULT_TAGS:
        if key in have:
            continue
        try:
            with transaction.atomic():
                adopted = NoteTag.objects.filter(
                    team=team_id, name__iexact=name, default_key__isnull=True
                ).first()
                if adopted is not None:
                    adopted.default_key = key
                    adopted.save(update_fields=["default_key", "ts_updated_at"])
                else:
                    NoteTag.objects.create(
                        team_id=team_id,
                        name=name,
                        color=color,
                        text_color=text_color,
                        default_key=key,
                    )
        except IntegrityError:
            # A concurrent request seeded it first, or a tag of that name exists under a
            # different case: either way the team has what it needs.
            continue


def vocabulary(team_id) -> list[NoteTag]:
    """The team's tags, defaults first, then by name."""
    ensure_default_tags(team_id)
    tags = list(NoteTag.objects.filter(team=team_id))
    tags.sort(key=lambda t: (t.default_key is None, t.name.casefold()))
    return tags


def usage_counts(tag_ids: Iterable[int]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for tag_id in NoteTagLink.objects.filter(tag_id__in=list(tag_ids)).values_list(
        "tag_id", flat=True
    ):
        counts[tag_id] = counts.get(tag_id, 0) + 1
    return counts


def match_names(team_id, names: Iterable[Any]) -> list[NoteTag]:
    """The team's tags for a list of names (any case), repeats collapsed.

    A name the team does not have is REFUSED, never created (an agent that writes "Retro" once and
    "retrospective" the next time would otherwise grow the vocabulary by one a call). The error lists
    the tags there are. New tags are made in the app, where a person picks the colour."""
    ensure_default_tags(team_id)
    by_name = {t.name.casefold(): t for t in NoteTag.objects.filter(team=team_id)}
    tags: dict[int, NoteTag] = {}
    unknown: list[str] = []
    for raw in names:
        name = clean_name(raw)
        tag = by_name.get(name.casefold())
        if tag is None:
            unknown.append(name)
        else:
            tags[tag.tag_id] = tag
    if unknown:
        valid = ", ".join(t.name for t in vocabulary(team_id))
        raise NoteTagError(
            f"Not a tag of this team: {', '.join(repr(n) for n in dict.fromkeys(unknown))}. "
            f"The team's tags: {valid}. A new tag is made in the app (a note's Tags dialog)."
        )
    return list(tags.values())


def resolve_ids(team_id, tag_ids: Iterable[Any]) -> list[NoteTag]:
    """Tags for a list of ids. An id that is not one of the team's tags is refused rather than
    skipped: the caller named a tag that is not there, and a silent drop would leave the note
    without the tag they believe it has."""
    wanted: list[int] = []
    for raw in tag_ids:
        try:
            wanted.append(int(raw))
        except (TypeError, ValueError):
            raise NoteTagError(f"{raw!r} is not a tag id.")
    found = {t.tag_id: t for t in NoteTag.objects.filter(team=team_id, tag_id__in=wanted)}
    missing = [t for t in wanted if t not in found]
    if missing:
        raise NoteTagError(f"Not a tag of this team: {', '.join(str(m) for m in missing)}.")
    return [found[t] for t in dict.fromkeys(wanted)]


def tags_of_note(note_type: int, note_id: int) -> list[NoteTag]:
    links = NoteTagLink.objects.filter(note_type=note_type, note_id=note_id).select_related("tag")
    return sorted((link.tag for link in links), key=lambda t: t.name.casefold())


def tags_by_note(note_type: int, note_ids: Iterable[int]) -> dict[int, list[NoteTag]]:
    """Each note's tags, for many notes of one family in one query."""
    out: dict[int, list[NoteTag]] = {}
    ids = list({int(n) for n in note_ids})
    if not ids:
        return out
    links = NoteTagLink.objects.filter(note_type=note_type, note_id__in=ids).select_related("tag")
    for link in links:
        out.setdefault(link.note_id, []).append(link.tag)
    for tags in out.values():
        tags.sort(key=lambda t: t.name.casefold())
    return out


def tag_names_by_note(note_type: int, note_ids: Iterable[int]) -> dict[int, list[str]]:
    """Each note's tag names, case-folded: what the search index stores (MIP-3277)."""
    return {
        note_id: [t.name.casefold() for t in tags]
        for note_id, tags in tags_by_note(note_type, note_ids).items()
    }


# Up to this many notes a tag change refreshes in the request itself; more go to the after-save
# thread (MIP-3295). A default tag can sit on hundreds of notes, and the chunker must not run for
# that long in a web request.
INLINE_REINDEX_NOTES = 25


def reindex_notes(pairs: Iterable[tuple[int, int]]) -> None:
    """Put the notes' current tags into the search index once the surrounding transaction commits.
    `pairs` are `(note_type, note_id)`. A tag shows in the index as a keyword on the note's chunks
    and moves no text, so it is the cheap metadata-only refresh. Above `INLINE_REINDEX_NOTES`
    notes it runs on the after-save thread (where there are none, as in tests and crons, at once);
    a failure is logged and never fails the rename or delete that caused it."""
    by_type: dict[int, set[int]] = {}
    for note_type, note_id in pairs:
        by_type.setdefault(int(note_type), set()).add(int(note_id))
    if not by_type:
        return
    total = sum(len(ids) for ids in by_type.values())

    def _refresh() -> None:
        from origin.search_engine.chunkers.note_chunker import refresh_notes  # noqa: PLC0415

        for note_type, ids in by_type.items():
            refresh_notes(note_type, ids)

    def _run() -> None:
        try:
            if total <= INLINE_REINDEX_NOTES:
                _refresh()
            else:
                after_save.submit(after_save.REINDEX, "note-tags", _refresh)
        except Exception:  # noqa: BLE001 - the tag change is committed; a full reindex reconciles
            log.warning("note tag re-index failed", exc_info=True)

    transaction.on_commit(_run)


def linked_notes(tag_ids: Iterable[int]) -> list[tuple[int, int]]:
    """`(note_type, note_id)` of every note carrying any of the tags."""
    return list(
        NoteTagLink.objects.filter(tag_id__in=list(tag_ids)).values_list("note_type", "note_id")
    )


def _bump(team_id, note_type: int) -> None:
    change_feed.bump_notes(
        team_id,
        personal=note_type == NOTE_TYPE_PERSONAL,
        task=note_type == NOTE_TYPE_TASK,
        chat=note_type == NOTE_TYPE_CHAT,
    )


def bump_all_families(team_id) -> None:
    """A tag was renamed, recoloured or deleted: it shows on notes of every family."""
    change_feed.bump_notes(team_id, personal=True, task=True, chat=True)


def set_note_tags(team_id, note_type: int, note_id: int, tags: Iterable[NoteTag]) -> list[NoteTag]:
    """Make `tags` exactly the tags of the note. Every tag must be the team's own."""
    wanted = list({t.tag_id: t for t in tags}.values())
    if len(wanted) > MAX_TAGS_PER_NOTE:
        raise NoteTagError(f"A note can carry at most {MAX_TAGS_PER_NOTE} tags.")
    if any(str(t.team_id) != str(team_id) for t in wanted):
        raise NoteTagError("A tag from another team cannot be put on this note.")
    want_ids = {t.tag_id for t in wanted}
    with transaction.atomic():
        have = set(
            NoteTagLink.objects.filter(note_type=note_type, note_id=note_id).values_list(
                "tag_id", flat=True
            )
        )
        NoteTagLink.objects.filter(
            note_type=note_type, note_id=note_id, tag_id__in=have - want_ids
        ).delete()
        NoteTagLink.objects.bulk_create(
            [
                NoteTagLink(tag_id=tag_id, note_type=note_type, note_id=note_id)
                for tag_id in want_ids - have
            ],
            ignore_conflicts=True,
        )
    if have != want_ids:
        _bump(team_id, note_type)
        reindex_notes([(note_type, note_id)])
    return sorted(wanted, key=lambda t: t.name.casefold())


def add_note_tags(team_id, note_type: int, note_id: int, tags: Iterable[NoteTag]) -> list[NoteTag]:
    """Put `tags` on the note on top of the ones it has (the MCP `tags` argument appends)."""
    merged = {t.tag_id: t for t in tags_of_note(note_type, note_id)}
    merged.update({t.tag_id: t for t in tags})
    return set_note_tags(team_id, note_type, note_id, merged.values())


# A title that starts "Decision:", "Findings -" ... is the pattern the tags were asked for
# (MIP-3276): the Genos MCP skills write notes under those prefixes.
TITLE_PREFIX = re.compile(r"^\s*(decision|findings|plan)\s*[:：]", re.IGNORECASE)


def default_key_for_title(title: str | None) -> str | None:
    """The default tag a note's title names ("Decision: use X" -> "decision"), or None."""
    match = TITLE_PREFIX.match(title or "")
    return match.group(1).lower() if match else None
