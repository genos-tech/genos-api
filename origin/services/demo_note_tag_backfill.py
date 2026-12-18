"""Give the demo workspaces that already exist their default note tags (MIP-3307).

New v2 demo workspaces are tagged as they are seeded (`demo_seeder._tag_demo_notes`, MIP-3304).
This brings the older ones level, with the same rules: the title prefix ("Decision:", "Findings:",
"Plan:"), the seeded notes in `demo_seeder._DEMO_NOTE_TAGS` whose titles the prefix cannot see, and
the launch plan's decision note in every language.

Only v2 demo teams. v1 is the eval corpus and stays untagged. A team counts as v2 when it is a demo
team (`is_demo`), not deleted, and has the launch-plan project, which only the v2 seed creates
(`demo_launch_plan.create_launch_plan`). A visitor can rename a team, so the name is not used.

Additive and idempotent: it only adds a link that is missing (so a default tag a visitor removed
from a seeded note comes back on a run). A dry run writes nothing, not even
the team's default tags. Reports counts and note ids, never a title.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.db import transaction

from origin.models.common.team_models import TeamMaster
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NoteTag, NoteTagLink
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster
from origin.services import demo_launch_plan, demo_seeder, note_tags
from origin.views.utils.note_role import NOTE_TYPE_CHAT, NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK

_FAMILIES = (
    ("personal", NOTE_TYPE_PERSONAL, PersonalNoteMaster),
    ("task", NOTE_TYPE_TASK, TaskNoteMaster),
    ("chat", NOTE_TYPE_CHAT, ChatNoteMaster),
)


class NotV2DemoTeam(Exception):
    """The team is not a v2 demo workspace (a message with no title in it)."""


@dataclass
class TeamReport:
    team_id: str
    # family -> default key -> note ids that were (apply) or would be (dry run) tagged
    found: dict[str, dict[str, list[int]]] = field(default_factory=dict)
    already_tagged: int = 0

    @property
    def total(self) -> int:
        return sum(len(ids) for keys in self.found.values() for ids in keys.values())


@dataclass
class DemoBackfillReport:
    teams: list[TeamReport] = field(default_factory=list)
    skipped_not_v2: int = 0

    @property
    def total(self) -> int:
        return sum(t.total for t in self.teams)

    @property
    def already_tagged(self) -> int:
        return sum(t.already_tagged for t in self.teams)


def _launch_project_names() -> set[str]:
    return {copy["project"] for copy in demo_launch_plan.COPY.values()}


def _decision_title_prefixes() -> tuple[str, ...]:
    return tuple(copy["note_title"].split("{")[0] for copy in demo_launch_plan.COPY.values())


def _seeded_note_titles() -> list[dict]:
    """The seeded `NOTE_TITLES` of both languages. They carry no quarter ("Q2"), so the v2 quarter
    shift never changes them (a test pins that)."""
    return [demo_seeder._content(lang).NOTE_TITLES for lang in demo_seeder.DEMO_LANGUAGES]


def _launch_project_ids(team) -> list[int]:
    return list(
        ProjectMaster.objects.filter(
            team=team, project_name__in=_launch_project_names()
        ).values_list("project_id", flat=True)
    )


def is_v2_demo_team(team: TeamMaster) -> bool:
    """Both v2 signs must hold, so a team is skipped when in doubt: v1 is always named
    "Demo Team <slug>" (v2 takes a human name), and only v2 has the launch-plan project."""
    return bool(
        team.is_demo
        and not team.is_deleted
        and not team.team_name.startswith(demo_seeder.V1_TEAM_NAME_PREFIX)
        and _launch_project_ids(team)
    )


def _wanted(team, titles) -> dict[str, dict[str, int]]:
    """family -> note id -> default key, for the notes of `team` that take a default tag."""
    prefixes = _decision_title_prefixes()
    wanted: dict[str, dict[str, int]] = {}
    for family, _code, model in _FAMILIES:
        for note_id, title in model.objects.filter(team=team).values_list("note_id", "title"):
            key = demo_seeder.demo_note_key(model, title, titles)
            if key is None and model is TaskNoteMaster and title.startswith(prefixes):
                key = "decision"
            if key is not None:
                wanted.setdefault(family, {})[note_id] = key
    return wanted


def backfill_team(team: TeamMaster, *, apply: bool, titles=None) -> TeamReport:
    if not is_v2_demo_team(team):
        raise NotV2DemoTeam("This is not a v2 demo team.")
    titles = titles if titles is not None else _seeded_note_titles()
    report = TeamReport(team_id=str(team.team_id))
    wanted = _wanted(team, titles)
    if apply and wanted:
        note_tags.ensure_default_tags(team.team_id)
    tag_ids = {
        t.default_key: t.tag_id
        for t in NoteTag.objects.filter(team=team, default_key__isnull=False)
    }
    codes = {family: code for family, code, _model in _FAMILIES}
    with transaction.atomic():
        _tag(report, wanted, tag_ids, codes, apply)
    if apply and report.total:
        note_tags.bump_all_families(team.team_id)
    return report


def _tag(report, wanted, tag_ids, codes, apply) -> None:
    for family, notes in wanted.items():
        for note_id, key in sorted(notes.items()):
            tag_id = tag_ids.get(key)
            if (
                tag_id is not None
                and NoteTagLink.objects.filter(
                    tag_id=tag_id, note_type=codes[family], note_id=note_id
                ).exists()
            ):
                report.already_tagged += 1
                continue
            report.found.setdefault(family, {}).setdefault(key, []).append(note_id)
            if apply:
                demo_seeder.tag_demo_note(codes[family], note_id, _TagRef(tag_id))


@dataclass
class _TagRef:
    tag_id: int


def backfill_demo_note_tags(*, apply: bool, team_id=None) -> DemoBackfillReport:
    """Every v2 demo team, or one (`team_id`, which must be a v2 demo team: else `NotV2DemoTeam`)."""
    report = DemoBackfillReport()
    teams = TeamMaster.objects.filter(is_demo=True, is_deleted=False)
    if team_id is not None:
        team = TeamMaster.objects.filter(team_id=team_id).first()
        if team is None or not is_v2_demo_team(team):
            raise NotV2DemoTeam("That team is not a v2 demo team; nothing was changed.")
        teams = teams.filter(team_id=team_id)
    titles = _seeded_note_titles()
    for team in teams.order_by("team_id"):
        if not is_v2_demo_team(team):
            report.skipped_not_v2 += 1
            continue
        report.teams.append(backfill_team(team, apply=apply, titles=titles))
    return report
