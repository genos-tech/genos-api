"""Genos Skills (MIP-2040): who may read a skill, and every change to one.

ONE place for the rules, so the REST views (and later the runner, the MCP tools and the Hub)
cannot disagree about them. A view translates `SkillError` to a status code and a sentence.

Access, in one table. "Published" means `published_version_no > 0`; `status` must be `active` for
anyone but the owner.

| visibility | read, run (when running ships)             | text, details, publish    | rename, share, delete, editors |
| private    | the owner, the co-editors                   | the owner, the co-editors | the owner |
| team       | a member of the skill's team, NOT a guest   | the owner, the co-editors | the owner |
| specific   | a member of the skill's team, NOT a guest,  | the owner, the co-editors | the owner |
|            | AND named by a grant (see below)            |                           |           |
| public     | any signed-in user (needs a version)        | the owner, the co-editors | the owner |

Team sharing (MIP-2043):

* A CO-EDITOR is a member of the skill's team the owner invited: an Editor row
  (`NotePermissionMaster`, role 2) on the skill's body note, valid only while the person is on the
  team. They read the owner's live draft, edit the text and the details, and publish a new
  version. They cannot rename the skill, change who it is shared with, delete it or add editors.
* The TEAM OWNER may hide a team skill from the team (`hidden_by_team`) and show it again. A hidden
  skill is a 404 for every member but its owner and co-editors; the team owner still sees it, to
  unhide it. Moving the skill private and back does not clear the hide.
* The body note answers to the skill, not to the note rules (`skill_note_role`): the owner is its
  Owner, a co-editor its Editor, everybody else (a stray Viewer row too) has no role.
* When a member leaves the team or deletes the account, their team skills move to the team owner
  (`hand_over_team_skills`); their private skills are deleted with the account.

Sharing with chosen people (MIP-2212): a `specific` skill is read and run by the team members its
`SkillGrant` rows name: a person, or a LIVE link to a mention group, a group chat or a project (who is
in the group is asked at every read and run, so a person who joins gains the skill and one who leaves
loses it). A grant never reaches outside the team: a group chat's guests from another team, or a
person who left the team, cannot read it. It reads like a team skill (published version, a version is
cut when it is first shared, the same status rules: hidden or taken down is a 404), and the ONE rule
for it is `granted_skill_ids` / `shared_readers` below: `can_read`, `visible_to`, the `/name` lookup,
the picker and the MCP tools all go through them.

A stranger's id is the same "not found" as a missing one (`get_readable`), so an id never
confirms that a private or other team's skill exists.

READING THE TEXT. The owner reads the LIVE note (what the editor shows). Everybody else reads the
published version: a team or public skill's text moves under a reader only when a new version is
cut (`cut_version`), and that happens only when the owner publishes or first shares the skill.
Saving (`update`) keeps the edit as the owner's draft for a team skill too (MIP-2177, Ken
2026-11-23): the live note and the skill row ARE the draft, the version is the published copy, and
`unpublished_changes` says how they differ.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    When,
)
from django.utils import timezone

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.mention_group_models import MentionGroupMaster, MentionGroupMembers
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.skills.skill_models import (
    CONFIRM_COPIED,
    CONFIRM_HARMFUL,
    CONFIRM_OUTSIDE,
    EFFORT_CHOICES,
    SOURCE_CHOICES,
    STATUS_ACTIVE,
    STATUS_HIDDEN_BY_TEAM,
    STATUS_IN_REVIEW,
    STATUS_REPORTED_HIDDEN,
    STATUS_TAKEN_DOWN,
    TOOL_LEVEL_ACT,
    TOOL_LEVEL_READ,
    VISIBILITY_PRIVATE,
    VISIBILITY_PUBLIC,
    VISIBILITY_SPECIFIC,
    VISIBILITY_TEAM,
    Skill,
    SkillGrant,
    SkillInstall,
    SkillRunConfirmation,
    SkillStar,
    SkillVersion,
)
from origin.search_engine.agent.tools.blocknote_md import markdown_to_blocks
from origin.search_engine.agent.tools.blocknote_render import blocks_to_markdown
from origin.services import collab_push
from origin.services.note_delete import DeleteRefused, delete_note
from origin.services.skills import guard, text
from origin.views.utils.note_role import NOTE_TYPE_PERSONAL, ROLE_EDITOR, ROLE_OWNER
from origin.views.utils.scope_guards import (
    is_live_team_member,
    is_project_member,
    is_team_member,
)

logger = logging.getLogger(__name__)

# How many co-editors one skill may have. A skill is a short document one team works on.
MAX_EDITORS = 20

SKILL_FOLDER_NAME = "Skills"

# How many skills a member may own, by their EFFECTIVE tier (design K9; money and product
# numbers the maintainer confirmed on 2026-11-23). None = unlimited. Kept here until the plan
# table (`TIER_QUOTAS`, the billing page) grows a `skills_max` key.
SKILLS_MAX_BY_TIER: dict[str, int | None] = {
    "free": 3,
    "core": 25,
    "pro": 100,
    "max": None,
    "enterprise": None,
}

# The states an operator (or the publish-time scan) has put a skill in. Readers and runs stop at
# once (`can_read` wants `active`); the owner cannot move the skill out of one by editing, and
# cannot share it again, until an operator restores it (MIP-2044, `moderation.py`).
MODERATED_STATUSES = frozenset({STATUS_IN_REVIEW, STATUS_REPORTED_HIDDEN, STATUS_TAKEN_DOWN})

# `settings.GENOS_SKILLS_PUBLIC_REVIEW` (MIP-2665), and what the author of a version held by it is
# told. The sentence is the owner's approved wording; it is also how such a hold is recognised
# (`is_first_review_hold`), so change it only together with a data fix of the rows that carry it.
REVIEW_FIRST_VERSION = "first_public_version"
REVIEW_AUTHOR_FIRST_SKILL = "author_first_skill"
REVIEW_OFF = "off"
FIRST_REVIEW_REASON = (
    "Thanks! New public skills get a short review before they're listed in Genos Hub. "
    "We'll list it once it's checked; nothing for you to do."
)

_VISIBILITIES = (VISIBILITY_PRIVATE, VISIBILITY_TEAM, VISIBILITY_SPECIFIC, VISIBILITY_PUBLIC)

# How many grants one skill may carry (people and groups together).
MAX_GRANTS = 50
# The wire names of a grant's kind, in the order the editor lists them.
GRANT_USER = "user"
GRANT_MENTION_GROUP = "mentionGroup"
GRANT_GROUP_CHAT = "groupChat"
GRANT_PROJECT = "project"
_GRANT_KINDS = (GRANT_USER, GRANT_MENTION_GROUP, GRANT_GROUP_CHAT, GRANT_PROJECT)
_TOOL_LEVELS = (TOOL_LEVEL_READ, TOOL_LEVEL_ACT)
_EFFORTS = tuple(value for value, _label in EFFORT_CHOICES)
_SOURCES = tuple(value for value, _label in SOURCE_CHOICES)

# What a PUBLIC skill's body may not contain (design section 3): media and attachments (tracking
# pixels, other people's hosting) and chips (they leak titles and mean nothing to another team).
_MEDIA_BLOCKS = frozenset({"image", "video", "audio", "file"})
_CHIP_NODES = frozenset(
    {"mention", "mentionGroup", "hashTask", "hashProject", "hashNote", "hashChat"}
)
_INTERNAL_SCHEMES = ("task:", "user:", "group:", "project:", "note:", "chat:", "milestone:")


# -- errors ---------------------------------------------------------------------------------------


class SkillError(Exception):
    """A refusal, worded for the person. `status` is the HTTP answer a view gives."""

    status = 400
    code = ""

    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.extra = extra


class SkillNotFound(SkillError):
    status = 404

    def __init__(self, message: str = "Skill not found.") -> None:
        super().__init__(message)


class SkillForbidden(SkillError):
    status = 403


class SkillConflict(SkillError):
    status = 409


class SkillNeedsConfirmation(SkillError):
    """The person has not yet read and confirmed this skill (MIP-2192): an outside author's version
    (once per version), a copy of an outside author's skill (MIP-2646) or a copy of a skill an
    operator took down as harmful. A 409 with the ids the
    client needs to open the card (`GET /skills/<id>/run-card/`) and confirm it."""

    status = 409
    code = "skill_needs_confirmation"

    def __init__(
        self, skill_id: Any, version_no: int, *, outside: bool, harmful: bool, copied: bool = False
    ) -> None:
        super().__init__(
            "Before this skill runs, read it and confirm it in Genos.",
            skillId=str(skill_id),
            versionNo=version_no,
            outside=outside,
            harmful=harmful,
            copied=copied,
        )


class SkillNameTaken(SkillError):
    """The name is already used in the place it has to be unique (MIP-2210). A 400 with the field
    it is about, so the editor shows the sentence under the name."""

    status = 400
    code = "name_taken"
    field = "slug"


class SkillLimitReached(SkillError):
    """The plan's count of skills is used up."""

    status = 429
    code = "plan_limit"

    def __init__(self, limit: int, used: int) -> None:
        super().__init__(
            f"Your plan keeps up to {limit} skills and you have {used}. Delete one or upgrade.",
            limit=limit,
            used=used,
        )


class SkillDisabled(SkillError):
    """The feature switch is off: the same 404 as an unknown route."""

    status = 404

    def __init__(self) -> None:
        super().__init__("Not found.")


def enabled() -> bool:
    return bool(getattr(settings, "GENOS_SKILLS", False))


def public_enabled() -> bool:
    return bool(getattr(settings, "GENOS_SKILLS_PUBLIC", False))


def require_enabled() -> None:
    if not enabled():
        raise SkillDisabled


def stopped_with_public(skill: Skill) -> bool:
    """A copy of an outside author's skill carries a stranger's text, so the public kill switch
    stops it too (MIP-2646). Its owner still sees, edits and deletes it; nobody runs it."""
    return skill.outside_source_at is not None and not public_enabled()


def refuse_stopped_copy(skill: Skill) -> None:
    if stopped_with_public(skill):
        raise SkillNotFound(
            "This skill is a copy of a public skill, and public skills are switched off."
        )


def refuse_if_moderated(skill: Skill) -> None:
    """The owner of a held, hidden or taken-down skill may not share it again themselves."""
    if is_first_review_hold(skill):
        raise SkillForbidden(FIRST_REVIEW_REASON)  # nothing is wrong with it: no "Reason:"
    if skill.status in MODERATED_STATUSES:
        raise SkillForbidden(
            "This skill is waiting for a Genos operator, so it cannot be shared right now."
            + (f" Reason: {skill.moderation_reason}" if skill.moderation_reason else "")
        )


# -- access ---------------------------------------------------------------------------------------


def is_owner(skill: Skill, user_id: Any) -> bool:
    return str(skill.owner_id) == str(user_id)


def held_audience(skill: Skill) -> str:
    """ "team" or "specific" while a first-public-version review holds a skill that the team already
    had (MIP-2676): those readers go on as before it was made public. Else "". A flagged text, a
    report, a takedown, and a skill that was private before all stop everybody."""
    if skill.visibility == VISIBILITY_PUBLIC and is_first_review_hold(skill):
        return skill.review_audience
    return ""


def shared_as(skill: Skill) -> str:
    """Who reads the skill: its visibility, except during `held_audience`."""
    return held_audience(skill) or skill.visibility


def open_to_readers(skill: Skill) -> bool:
    """Whether somebody other than the author may be given it: not stopped, or held for the Hub
    listing only. WHO that is, `shared_as` says."""
    return skill.status == STATUS_ACTIVE or bool(held_audience(skill))


def held_for_team_q() -> Q:
    """`held_audience(skill) != ""` as a `Skill` filter."""
    return Q(
        visibility=VISIBILITY_PUBLIC,
        status=STATUS_IN_REVIEW,
        moderation_reason=FIRST_REVIEW_REASON,
        review_audience__in=(VISIBILITY_TEAM, VISIBILITY_SPECIFIC),
    )


def kept_team_installs(user_id: Any) -> QuerySet[SkillInstall]:
    """This person's installs of public skills that stay a teammate's skill for them (MIP-2679):
    made while it was shared with them in its team (`from_team`), and both they and its author are
    still on that team. They run the version they had, older than the public ones included, and its
    author is not an outside author to them. Everybody else gets the public rules."""
    teams = TeamMembers.objects.filter(is_deleted=False)
    mine = Q(skill__team_id__in=teams.filter(attendee_id=user_id).values("team_id")) | Q(
        skill__team__owner_id=user_id
    )
    authors = Q(
        Exists(
            teams.filter(
                team_id=OuterRef("skill__team_id"), attendee_id=OuterRef("skill__owner_id")
            )
        )
    ) | Q(skill__team__owner_id=F("skill__owner_id"))
    return SkillInstall.objects.filter(
        mine, authors, user_id=user_id, from_team=True, skill__visibility=VISIBILITY_PUBLIC
    )


def kept_from_team(skill: Skill, user_id: Any, team_id: Any = None) -> bool:
    """Whether `kept_team_installs` holds this skill. `team_id`: the team it is run or copied in,
    when there is one; in any other team it is a public skill like any other, so a teammate's trust
    never carries to another team's data. No query unless it is public."""
    if shared_as(skill) != VISIBILITY_PUBLIC:
        return False
    if team_id is not None and str(team_id) != str(skill.team_id):
        return False
    return kept_team_installs(user_id).filter(skill_id=skill.pk).exists()


def mark_team_installs(skill: Skill, audience: str) -> None:
    """Record which installs of a skill going public belong to the people it was shared with
    (`audience`: "team", or "specific" for the chosen people). Inside a transaction."""
    # Members only: a stranger's install from an earlier time it was public is left out.
    members = TeamMembers.objects.filter(team_id=skill.team_id, is_deleted=False)
    owners = TeamMaster.objects.filter(team_id=skill.team_id)
    kept = list(
        skill.installs.filter(
            Q(user_id__in=members.values("attendee_id")) | Q(user_id__in=owners.values("owner_id"))
        ).values_list("user_id", flat=True)
    )
    if audience == VISIBILITY_SPECIFIC:
        grants = SkillGrant.objects.filter(skill_id=skill.pk)
        kept = [user_id for user_id in kept if grants.filter(_grant_match(user_id)).exists()]
    skill.installs.update(from_team=Case(When(user_id__in=kept, then=True), default=False))


def _published(skill: Skill) -> bool:
    return skill.published_version_no > 0 and open_to_readers(skill)


def _editor_rows(note_id: Any):
    return NotePermissionMaster.objects.filter(
        note_type=NOTE_TYPE_PERSONAL, note_id=note_id, role_id=ROLE_EDITOR
    )


def is_editor(skill: Skill, user_id: Any) -> bool:
    """A co-editor: an Editor row on the body note, held by someone who is still on the skill's
    team (and, for a PRIVATE skill, only while its owner is too). The row alone is not enough (a
    person who left the team keeps no access even if a row survived), and the owner is not counted
    here."""
    if skill.note_id is None or user_id is None or is_owner(skill, user_id):
        return False
    if not _editor_rows(skill.note_id).filter(user_id=user_id).exists():
        return False
    if not is_team_member(skill.team_id, user_id):
        return False
    # A private skill answers to its owner: once they have left the team nobody is left to be
    # accountable for the draft, so its co-editors lose access with them (MIP-2190).
    return skill.visibility != VISIBILITY_PRIVATE or is_team_member(skill.team_id, skill.owner_id)


def is_team_owner(skill: Skill, user_id: Any) -> bool:
    return TeamMaster.objects.filter(team_id=skill.team_id, owner_id=user_id).exists()


def can_edit(skill: Skill, user_id: Any) -> bool:
    """May this member change the text and details and publish: the owner and the co-editors."""
    return is_owner(skill, user_id) or (
        skill.status != STATUS_TAKEN_DOWN and is_editor(skill, user_id)
    )


def reads_draft(skill: Skill, user_id: Any) -> bool:
    """Whose reading is the live note and the owner's metadata, not the published version."""
    return is_owner(skill, user_id) or is_editor(skill, user_id)


def can_hide(skill: Skill, user_id: Any) -> bool:
    """May this member hide the skill from, or show it to, the team: the team owner, for a team
    skill someone else wrote, that no operator has taken over."""
    return (
        (
            # a skill shared with chosen people can be hidden by the team owner too: a group chat of
            # the whole team would otherwise make it a team skill nobody could moderate (MIP-2212)
            skill.visibility in (VISIBILITY_TEAM, VISIBILITY_SPECIFIC)
            and skill.status in (STATUS_ACTIVE, STATUS_HIDDEN_BY_TEAM)
        )
        and not is_owner(skill, user_id)
        and is_team_owner(skill, user_id)
    )


def skill_note_role(user_id: Any, note_id: Any) -> tuple[bool, int | None]:
    """`(is_skill_body, role)` for the note rules (`note_role.get_effective_role`). The body of a
    skill answers to the skill: its owner is the note's Owner, a co-editor its Editor, and nobody
    else has a role, whatever row they hold (a Viewer row, a share, an access request)."""
    skill = Skill.objects.filter(note_id=note_id).first()
    if skill is None:
        return False, None
    if is_owner(skill, user_id):
        # An owner who has left the team may only delete (`get_owned`), not write into it.
        return True, ROLE_OWNER if is_team_member(skill.team_id, user_id) else None
    if skill.status != STATUS_TAKEN_DOWN and is_editor(skill, user_id):
        return True, ROLE_EDITOR
    return True, None


def skill_body_ids(note_ids: Any) -> set[int]:
    """Which of these note ids are skill bodies, in one query."""
    ids = list(note_ids)
    if not ids:
        return set()
    return set(Skill.objects.filter(note_id__in=ids).values_list("note_id", flat=True))


def skill_body_reader_pairs(user_ids: Any, note_ids: Any) -> tuple[set[int], set[tuple[str, int]]]:
    """`(skill body note ids among note_ids, the (user id, note id) pairs that can read them)`:
    `skill_note_role(...)[1] is not None` for many people and notes at once, in four queries at
    most however many (MIP-2190). The batch checks of `note_role` use it, so they cannot disagree
    with the single-note rule: the owner reads while on the team, a co-editor while on the team
    and the skill is not taken down, nobody else does, whatever row they hold."""
    who = {str(u) for u in user_ids if u}
    wanted = _note_ids(note_ids)
    if not who or not wanted:
        return set(), set()
    skills = list(
        Skill.objects.filter(note_id__in=wanted).values(
            "note_id", "owner_id", "team_id", "status", "visibility"
        )
    )
    bodies = {row["note_id"] for row in skills}
    if not skills:
        return bodies, set()
    teams = {row["team_id"] for row in skills}
    # the owners too: a private skill's co-editors count only while its owner is on the team
    asked = who | {str(row["owner_id"]) for row in skills}
    on_team = {
        (str(team), str(user))
        for team, user in TeamMembers.objects.filter(
            team_id__in=teams, attendee_id__in=asked, is_deleted=False
        ).values_list("team_id", "attendee_id")
    } | {
        (str(team), str(user))
        for team, user in TeamMaster.objects.filter(
            team_id__in=teams, owner_id__in=asked
        ).values_list("team_id", "owner_id")
    }
    editing = {
        (str(user), note)
        for user, note in NotePermissionMaster.objects.filter(
            note_type=NOTE_TYPE_PERSONAL, note_id__in=bodies, role_id=ROLE_EDITOR, user_id__in=who
        ).values_list("user_id", "note_id")
    }
    pairs: set[tuple[str, int]] = set()
    for row in skills:
        note, team, owner = row["note_id"], str(row["team_id"]), str(row["owner_id"])
        if owner in who and (team, owner) in on_team:
            pairs.add((owner, note))
        owner_present = (team, owner) in on_team
        if row["status"] != STATUS_TAKEN_DOWN and (
            owner_present or row["visibility"] != VISIBILITY_PRIVATE
        ):
            pairs |= {
                (user, note)
                for user in who
                if user != owner and (user, note) in editing and (team, user) in on_team
            }
    return bodies, pairs


def skill_body_acl_user_ids(note_id: Any) -> set[str] | None:
    """The people the search index stamps as readers of a skill body note, or None when the note
    is not a skill body (MIP-2190). The same rule as `skill_note_role`: the owner and the live
    co-editors on the team, nobody else, and no co-editor of a taken-down skill."""
    skill = Skill.objects.filter(note_id=note_id).values("owner_id", "team_id").first()
    if skill is None:
        return None
    _, pairs = skill_body_reader_pairs(_reader_candidates(note_id, skill["owner_id"]), [note_id])
    return {user for user, _ in pairs}


def _reader_candidates(note_id: Any, owner_id: Any) -> set[str]:
    rows = _editor_rows(note_id).values_list("user_id", flat=True)
    return {str(u) for u in rows if u} | {str(owner_id)}


def _note_ids(note_ids: Any) -> set[int]:
    out: set[int] = set()
    for n in note_ids:
        try:
            out.add(int(n))
        except (TypeError, ValueError):
            continue
    return out


def _grant_match(user_id: Any) -> Q:
    """The grants (a `SkillGrant` filter) that name this person TODAY: the person, a live mention
    group they are in, a live group chat (not a DM) they are still in, or a project they are in or own.
    Asked at every read and run, never copied, so a membership change is felt at once."""
    return (
        Q(user_id=user_id)
        | Q(
            mention_group_id__in=MentionGroupMembers.objects.filter(
                user_id=user_id, group__is_deleted=False
            ).values("group_id")
        )
        | Q(
            channel_id__in=ChannelMember.objects.filter(
                user_id=user_id,
                is_deleted=False,
                channel__kind=ChannelKind.GM,
                channel__is_deleted=False,
            ).values("channel_id")
        )
        | Q(
            project_id__in=ProjectMembers.objects.filter(
                attendee_id=user_id, project__is_deleted=False
            ).values("project_id")
        )
        | Q(project__owner_id=user_id, project__is_deleted=False)
    )


def granted_skill_ids(user_id: Any) -> QuerySet:
    """The ids of the `specific` skills a grant names this person for: a subquery for lists, so a
    list stays one query."""
    return SkillGrant.objects.filter(_grant_match(user_id)).values("skill_id")


def is_granted(skill: Skill, user_id: Any) -> bool:
    return (
        shared_as(skill) == VISIBILITY_SPECIFIC
        and user_id is not None
        and SkillGrant.objects.filter(skill_id=skill.pk).filter(_grant_match(user_id)).exists()
    )


def shared_readers(user_id: Any) -> Q:
    """The skills a TEAMMATE reads from the team's side, as a `Skill` filter: every team skill, and
    the `specific` skills this person is named for, active or held for the Hub listing only
    (`held_audience`, MIP-2676). The caller adds the team, a published version and "not mine":
    `visible_to` and the `/name` lookup use this one rule, so they cannot disagree about who a
    skill is shared with."""
    granted = granted_skill_ids(user_id)
    active = Q(status=STATUS_ACTIVE) & (
        Q(visibility=VISIBILITY_TEAM) | Q(visibility=VISIBILITY_SPECIFIC, pk__in=granted)
    )
    held = held_for_team_q() & (
        Q(review_audience=VISIBILITY_TEAM) | Q(review_audience=VISIBILITY_SPECIFIC, pk__in=granted)
    )
    return active | held


def can_read(skill: Skill, user_id: Any) -> bool:
    """May this member see the skill (its metadata and its published text)."""
    if is_owner(skill, user_id):
        return True
    if stopped_with_public(skill):
        return False
    if is_editor(skill, user_id) and skill.status != STATUS_TAKEN_DOWN:
        return True  # an invited co-editor reads the draft, private or not
    if (
        skill.visibility in (VISIBILITY_TEAM, VISIBILITY_SPECIFIC)
        and skill.status == STATUS_HIDDEN_BY_TEAM
        and skill.published_version_no > 0
        and is_team_owner(skill, user_id)
    ):
        return True  # the team owner sees what they hid, to show it again
    if not _published(skill):
        return False
    visibility = shared_as(skill)
    if visibility == VISIBILITY_PUBLIC:
        # GENOS_SKILLS_PUBLIC is the kill switch: off, public skills are readable by their
        # owners only, whenever they were made public.
        return public_enabled()
    if visibility == VISIBILITY_TEAM:
        return is_team_member(skill.team_id, user_id)
    if visibility == VISIBILITY_SPECIFIC:
        # Named by a grant AND still on the skill's team: a grant never reaches outside it.
        return is_team_member(skill.team_id, user_id) and is_granted(skill, user_id)
    return False


def visible_to(user_id: Any) -> Q:
    """The `can_read` rule as a filter, for lists: one query however many skills."""
    in_my_teams = Q(
        team_id__in=TeamMembers.objects.filter(attendee_id=user_id, is_deleted=False).values(
            "team_id"
        )
    ) | Q(team_id__in=TeamMaster.objects.filter(owner_id=user_id).values("team_id"))
    published = Q(published_version_no__gt=0)
    public = (
        Q(visibility=VISIBILITY_PUBLIC, status=STATUS_ACTIVE) if public_enabled() else Q(pk__in=[])
    )
    # A co-editor (an Editor row on the body note, still on the team) reads the draft, private or
    # not; the team owner sees the team skills they hid. The same two rules as `can_read`.
    editing = (
        Q(
            note_id__in=NotePermissionMaster.objects.filter(
                user_id=user_id, note_type=NOTE_TYPE_PERSONAL, role_id=ROLE_EDITOR
            ).values("note_id")
        )
        & in_my_teams
        & ~Q(status=STATUS_TAKEN_DOWN)
    )
    moderating = Q(
        visibility__in=(VISIBILITY_TEAM, VISIBILITY_SPECIFIC),
        status=STATUS_HIDDEN_BY_TEAM,
        published_version_no__gt=0,
        team_id__in=TeamMaster.objects.filter(owner_id=user_id).values("team_id"),
    )
    others = editing | moderating | (published & (public | (shared_readers(user_id) & in_my_teams)))
    if not public_enabled():  # `stopped_with_public`, as `can_read`
        others &= Q(outside_source_at__isnull=True)
    return Q(owner_id=user_id) | others


def get_readable(user_id: Any, skill_id: Any) -> Skill:
    """The skill when the member may read it, else the same "not found" a missing id gets."""
    try:
        skill = (
            Skill.objects.select_related("owner", "owner__skill_profile")
            .filter(pk=skill_id)
            .first()
        )
    except (ValueError, TypeError):  # not a UUID
        skill = None
    if skill is None or not can_read(skill, user_id):
        raise SkillNotFound
    return skill


def get_owned(user_id: Any, skill_id: Any, *, lock: bool = False, need_team: bool = True) -> Skill:
    """The skill when the member may CHANGE it. A reader gets a 403 (they already know it
    exists); a stranger gets the "not found". An owner who has left the skill's team may only
    delete it (`need_team=False`): they must not keep publishing text into a team they are not in."""
    skill = get_readable(user_id, skill_id)
    if not is_owner(skill, user_id):
        raise SkillForbidden("Only the owner can change this skill.")
    if need_team and not is_live_team_member(skill.team_id, user_id):
        raise SkillForbidden("You are no longer a member of this skill's team.")
    if lock:
        skill = Skill.objects.select_for_update().get(pk=skill.pk)
    return skill


def get_editable(user_id: Any, skill_id: Any, *, lock: bool = False) -> Skill:
    """The skill when the member may change its text and details and publish it: the owner or a
    co-editor, both still on the team. A reader gets a 403, a stranger the "not found". With
    `lock`, the row is locked and the check is made again on the locked row, so a removal that
    raced the call is honoured."""
    skill = get_readable(user_id, skill_id)

    def check(row: Skill) -> None:
        if not can_edit(row, user_id):
            raise SkillForbidden("Only the owner and the editors can change this skill.")
        if not is_live_team_member(row.team_id, user_id):
            raise SkillForbidden("You are no longer a member of this skill's team.")

    check(skill)
    if lock:
        skill = Skill.objects.select_for_update().get(pk=skill.pk)
        check(skill)
    return skill


# -- plan limits ----------------------------------------------------------------------------------


def skills_limit(user_id: Any) -> int | None:
    """How many skills this member may own: their plan's count (None = unlimited). An error while
    reading the plan reads as unlimited, like the other plan gates: a member is never blocked by
    our failure."""
    from origin.search_engine import quota  # noqa: PLC0415 - search_engine is heavy

    try:
        tier = quota.get_effective_tier(str(user_id))
    except Exception:  # noqa: BLE001
        logger.exception("skills_limit: tier lookup failed for user=%s", user_id)
        return None
    return SKILLS_MAX_BY_TIER.get(tier)


def _require_room(user_id: Any) -> None:
    limit = skills_limit(user_id)
    if limit is None:
        return
    used = Skill.objects.filter(owner_id=user_id).count()
    if used >= limit:
        raise SkillLimitReached(limit, used)


# -- the body note --------------------------------------------------------------------------------


def _skill_folder(user: CustomUser, team_id: Any) -> PersonalNoteFolder:
    folder = PersonalNoteFolder.objects.filter(
        team_id=team_id, owner=user, scope=PersonalNoteFolder.SCOPE_SKILL
    ).first()
    if folder is None:
        folder = PersonalNoteFolder.objects.create(
            team_id=team_id,
            owner=user,
            name=SKILL_FOLDER_NAME,
            scope=PersonalNoteFolder.SCOPE_SKILL,
        )
    return folder


def _create_note(
    user: CustomUser, team_id: Any, title: str, blocks: list[dict]
) -> PersonalNoteMaster:
    folder = _skill_folder(user, team_id)
    return PersonalNoteMaster.objects.create(
        team_id=team_id, owner=user, title=title, body=blocks, folder_id=folder.folder_id
    )


def _live_blocks(skill: Skill) -> list[dict]:
    if skill.note_id is None:
        return []
    body = (
        PersonalNoteMaster.objects.filter(note_id=skill.note_id)
        .values_list("body", flat=True)
        .first()
    )
    return body if isinstance(body, list) else []


def live_markdown(skill: Skill) -> str:
    return blocks_to_markdown(_live_blocks(skill))


def _save_note(note_id: int, **fields: Any) -> None:
    """Write the body note through `save()` so `ts_updated_at` moves: the indexer picks a note up
    by that column, and the owner's search must not keep returning the old text."""
    note = PersonalNoteMaster.objects.get(note_id=note_id)
    for name, value in fields.items():
        setattr(note, name, value)
    note.save(update_fields=[*fields, "ts_updated_at"])


def _push_to_editor(note_id: int, blocks: list[dict]) -> None:
    """Best-effort: an editor that has the note open converges on the new text."""
    try:
        collab_push.push_note_body("personal", note_id, blocks)
    except Exception:  # noqa: BLE001 - the body is saved; a collab outage must not fail the call
        logger.exception("skills: collab push failed for note %s", note_id)


# -- versions -------------------------------------------------------------------------------------


def _hash(blocks: list[dict], meta: dict[str, Any]) -> str:
    payload = json.dumps([blocks, meta], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


# The metadata a version freezes (the same names on `Skill` and `SkillVersion`). The text is the
# other half of a version.
_VERSIONED_FIELDS = (
    "slug",
    "title",
    "description",
    "tags",
    "icon",
    "tool_level",
    "argument_hint",
    "effort",
    "language",
)


def unpublished_changes(skill: Skill, *, live_text: str | None = None) -> list[str]:
    """How the owner's draft differs from what readers get: the `Skill` field names that changed
    since the published version, plus `"body_markdown"` when the text did. Empty for a private
    skill (nobody reads it, there is nothing to publish) and for one with nothing new. Compared on
    the markdown, not the block JSON, so opening the editor never counts as an edit.
    `live_text` saves rendering the note again when the caller has done it."""
    if skill.visibility == VISIBILITY_PRIVATE or skill.published_version_no <= 0:
        return []
    version = skill.versions.filter(version_no=skill.published_version_no).first()
    if version is None:
        return []
    changed = [name for name in _VERSIONED_FIELDS if getattr(skill, name) != getattr(version, name)]
    live = live_markdown(skill) if live_text is None else live_text
    # A version keeps its text as rendered when it was cut. Its blocks rendered now tell an edit
    # from a change of rendering.
    if live != version.body_markdown and live != blocks_to_markdown(version.body):
        changed.append("body_markdown")
    return changed


def cut_version(skill: Skill, user: CustomUser, *, changelog: str = "") -> SkillVersion | None:
    """Snapshot the live note and metadata as the next immutable version, and make it the
    skill's current AND published one. Returns None when nothing changed since the newest
    version (the same text and metadata twice is not a new version). Call inside a transaction
    with the skill row locked."""
    blocks = _live_blocks(skill)
    # The editor can grow the note past the limit that the API enforces: a sentence, not a 500.
    markdown = _wrap(lambda: text.check_body_markdown(blocks_to_markdown(blocks)))
    meta = {name: getattr(skill, name) for name in _VERSIONED_FIELDS}
    digest = _hash(blocks, meta)
    newest = skill.versions.order_by("-version_no").first()
    if newest is not None and newest.content_hash == digest:
        return None
    # What a scan of the text finds is kept on the version (MIP-2044): it is what an operator reads
    # when a PUBLIC version is held, and what a later reader of the version can be told.
    scan = guard.scan(markdown, extra=(meta["title"], meta["description"]))
    version = SkillVersion.objects.create(
        skill=skill,
        version_no=(newest.version_no if newest else 0) + 1,
        body=blocks,
        body_markdown=markdown,
        content_hash=digest,
        changelog=" ".join(str(changelog or "").split())[: text.DESCRIPTION_MAX],
        created_by=user,
        scan_result=scan.as_json(),
        **meta,
    )
    skill.current_version_no = version.version_no
    skill.published_version_no = version.version_no
    if skill.published_at is None:
        skill.published_at = timezone.now()
    skill.save(update_fields=["current_version_no", "published_version_no", "published_at"])
    from origin.services.skills import hub  # noqa: PLC0415 - hub imports this module

    hub.refresh_listing(skill, version)  # the directory reads the published version's columns
    return version


def operator_restored(skill: Skill, version: SkillVersion) -> bool:
    """Whether an operator looked at this version and let it out. Only `moderation.restore` leaves an
    `active` skill with a moderation time (a hold, a hide and a takedown each leave another status),
    and a held skill cannot cut a version, so a version cut before that time is one they judged."""
    return (
        skill.status == STATUS_ACTIVE
        and skill.moderated_at is not None
        and version.created_at <= skill.moderated_at
    )


def hold_finding(skill: Skill) -> tuple[SkillVersion, dict] | None:
    """The newest version and its scan, when this PUBLIC skill is to be held for it; else None.
    Reads only: `hold_if_flagged` and the operator's rescan (`skills_moderate --rescan`) decide the
    same way. A version not recorded as held is scanned again with the patterns of today (MIP-2647):
    its stored result may be older than the patterns, or absent (cut before the scan existed). A
    version an operator restored is never held again."""
    if skill.visibility != VISIBILITY_PUBLIC or skill.status != STATUS_ACTIVE:
        return None
    newest = skill.versions.order_by("-version_no").first()
    if newest is None or operator_restored(skill, newest):
        return None
    result = newest.scan_result or {}
    if not result.get("held"):
        result = guard.scan(
            newest.body_markdown, extra=(newest.title, newest.description)
        ).as_json()
    return (newest, result) if result["held"] else None


def flagged_pinned_versions(skill: Skill) -> list[int]:
    """Older versions of a PUBLIC skill that an install is pinned to and today's scan flags
    (MIP-2654), for the operator's rescan to name. Reads only, holds nothing: the newest version
    is `hold_finding`'s, and a hold would stop that one too. Only versions a reader can still run
    (from `public_from_version_no` on). A version recorded as held and then restored by an operator
    is not named again. A retried answer's version with no install pinned to it is not looked at."""
    if skill.visibility != VISIBILITY_PUBLIC or skill.status != STATUS_ACTIVE:
        return []
    newest = skill.versions.order_by("-version_no").first()
    if newest is None:
        return []
    pinned = skill.versions.filter(
        version_no__in=SkillInstall.objects.filter(skill=skill).values("version_no"),
        version_no__gte=skill.public_from_version_no,
        version_no__lt=newest.version_no,
    ).order_by("version_no")
    flagged = []
    for version in pinned:
        held = (version.scan_result or {}).get("held")
        if held and operator_restored(skill, version):
            continue
        extra = (version.title, version.description)
        if held or guard.scan(version.body_markdown, extra=extra).held:
            flagged.append(version.version_no)
    return flagged


def hold_if_flagged(skill: Skill) -> bool:
    """A PUBLIC skill whose newest version the scan flags (`hold_finding`) goes `in_review`: nobody
    but the owner reads or runs it until an operator decides (`moderation.restore` lets it out). Team
    and private skills are only recorded: their readers are people the author works with, and the
    fence and the caller's own permissions still apply. True when the skill was held. Inside a
    transaction."""
    found = hold_finding(skill)
    if found is None:
        return False
    newest, result = found
    if result != newest.scan_result:
        # Keep what held it on the row, for `--show` (a queryset update: the instance is immutable).
        SkillVersion.objects.filter(pk=newest.pk).update(scan_result=result)
    codes = ", ".join(result.get("codes") or [])
    _hold(
        skill,
        f"The automatic check flagged version {newest.version_no} ({codes}). "
        "An operator will look at it before it is shared.",
    )
    logger.warning("skills: %s held for review (%s)", skill.pk, codes)
    return True


def _hold(skill: Skill, reason: str, *, why: str = "", audience: str = "") -> None:
    """Put the skill `in_review`, tell its author `reason` and alert the operator (`why` names a hold
    that is not the scan's; `audience` is `Skill.review_audience`). Inside a transaction."""
    skill.status = STATUS_IN_REVIEW
    skill.review_audience = audience
    skill.moderation_reason = reason[:500]
    skill.moderated_at = timezone.now()
    skill.moderated_by = None
    skill.save(
        update_fields=[
            "status",
            "moderation_reason",
            "moderated_at",
            "moderated_by",
            "review_audience",
        ]
    )
    from origin.services.skills import notices, operator_alerts  # noqa: PLC0415

    notices.notify_author(skill, notices.HELD)
    operator_alerts.tell(skill, operator_alerts.HELD, hold_reason=why)


def first_review_applies(skill: Skill) -> bool:
    """Whether a skill going public for the FIRST time waits for the operator even with a clean scan
    (MIP-2665, `settings.GENOS_SKILLS_PUBLIC_REVIEW`). The caller knows it is the first time."""
    rule = settings.GENOS_SKILLS_PUBLIC_REVIEW
    if skill.is_official or rule == REVIEW_OFF:
        return False
    if rule != REVIEW_AUTHOR_FIRST_SKILL:
        return True  # the default, and an unknown value: review rather than list
    # Let out before: another skill of the author that has been public and is not stopped.
    return not (
        Skill.objects.filter(
            owner_id=skill.owner_id,
            is_official=False,
            public_from_version_no__gt=0,
            status=STATUS_ACTIVE,
        )
        .exclude(pk=skill.pk)
        .exists()
    )


def hold_for_first_review(skill: Skill, *, shared_before: str = "") -> bool:
    """Hold a skill's first public version for the operator (MIP-2665). Called only on the way to
    public for the first time, after `hold_if_flagged`: a flagged text keeps the scan's reason.
    `operator_restored` is not asked: a restore before the first time public judged private or team
    sharing, not a Hub listing. A restored first-review version is never "first" again.
    `shared_before` is the visibility it had: a team's or chosen people's skill keeps working for
    them while it waits (`held_audience`, MIP-2676). True when the skill was held. Inside a
    transaction."""
    if skill.status != STATUS_ACTIVE or not first_review_applies(skill):
        return False
    audience = shared_before if shared_before in (VISIBILITY_TEAM, VISIBILITY_SPECIFIC) else ""
    _hold(skill, FIRST_REVIEW_REASON, why="first public version review", audience=audience)
    logger.warning("skills: %s held for its first public version review", skill.pk)
    return True


def is_first_review_hold(skill: Skill) -> bool:
    """Whether the skill waits only because it is new to the Hub: nothing was flagged."""
    return skill.status == STATUS_IN_REVIEW and skill.moderation_reason == FIRST_REVIEW_REASON


def public_problems(skill: Skill, blocks: list[dict]) -> list[str]:
    """What stops this skill from being PUBLIC, as sentences. The account gates (plan, verified
    email, account age), the secrets / injection scan and the license confirmation belong to the
    Hub and Safety tasks (MIP-2047, MIP-2044); this is the content part of the checklist."""
    problems: list[str] = []
    if not skill.title.strip():
        problems.append("Add a title.")
    if not skill.description.strip():
        problems.append("Add a description.")
    if not skill.tags:
        problems.append("Add at least one tag.")
    if not blocks:
        problems.append("The skill text is empty.")
    found: set[str] = set()

    def walk(nodes: Any) -> None:
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if not isinstance(node, dict):
                continue
            kind = node.get("type")
            if kind in _MEDIA_BLOCKS:
                found.add("images and attachments")
            if kind in _CHIP_NODES:
                found.add("@ and # chips")
            href = node.get("href")
            if isinstance(href, str) and href.lower().startswith(_INTERNAL_SCHEMES):
                found.add("links into your workspace")
            walk(node.get("content"))
            walk(node.get("children"))
            if isinstance(node.get("content"), dict):  # table content
                walk((node["content"] or {}).get("rows"))
            for row in node.get("rows") or []:
                walk((row or {}).get("cells"))

    walk(blocks)
    for what in sorted(found):
        problems.append(f"A public skill cannot contain {what}. Remove them.")
    return problems


# -- create, read, change, delete -----------------------------------------------------------------


@dataclass
class Fields:
    """What a create or update may carry. `None` = not given."""

    title: Any = None
    slug: Any = None
    description: Any = None
    tags: Any = None
    icon: Any = None
    argument_hint: Any = None
    tool_level: Any = None
    effort: Any = None
    language: Any = None
    body_markdown: Any = None
    visibility: Any = None
    # Making a skill public (MIP-2047): the author's confirmation of the content terms, and the
    # public handle and display name when they have none yet. Not stored on the skill.
    accept_terms: Any = None
    handle: Any = None
    display_name: Any = None
    # Who a `specific` skill is shared with (MIP-2212): the whole list, `[{kind, id}]`. `None` = leave
    # the grants as they are. Kept when the skill moves to another visibility (inert there).
    shares: Any = None


def _clean_choice(value: Any, allowed: tuple[str, ...], what: str) -> str:
    value = str(value or "").strip().lower()
    if value not in allowed:
        raise SkillError(f"{what} must be one of: {', '.join(a for a in allowed if a)}.")
    return value


def _clean_icon(value: Any) -> str:
    icon = str(value or "").strip()
    if len(icon) > 16:
        raise SkillError("The icon must be a single emoji.")
    return icon


def name_conflict(
    team_id: Any,
    owner_id: Any,
    slug: str,
    visibility: str = VISIBILITY_PRIVATE,
    *,
    exclude: Any = None,
) -> str | None:
    """The sentence saying why `slug` cannot be used, or `None` when it is free (MIP-2210).

    A name has to be unique in the place the skill is read from:

    * always, among the owner's own skills in the team (what `/name` resolves first);
    * a TEAM skill, also among the team's shared skills (whoever owns them);
    * a PUBLIC skill, also among all public skills.

    A private skill is never compared with anybody else's skills, so the answer cannot reveal that
    someone else's private skill exists. `exclude` is the skill being renamed or shared."""

    def taken(*conditions: Q, **where: Any) -> bool:
        qs = Skill.objects.filter(*conditions, slug=slug, **where)
        if exclude is not None:
            qs = qs.exclude(pk=exclude)
        return qs.exists()

    if taken(team_id=team_id, owner_id=owner_id):
        return f"You already have a skill named `{slug}`. Choose another name."
    # A team skill that waits for its Hub listing is still a team skill to its team (MIP-2676).
    if visibility == VISIBILITY_TEAM and (
        taken(team_id=team_id, visibility=VISIBILITY_TEAM)
        or taken(held_for_team_q(), team_id=team_id, review_audience=VISIBILITY_TEAM)
    ):
        return f"Your team already shares a skill named `{slug}`. Choose another name."
    if visibility == VISIBILITY_PUBLIC and taken(visibility=VISIBILITY_PUBLIC):
        return f"A public skill is already named `{slug}`. Choose another name to publish this one."
    return None


def require_name_free(
    team_id: Any,
    owner_id: Any,
    slug: str,
    visibility: str = VISIBILITY_PRIVATE,
    *,
    exclude: Any = None,
) -> None:
    problem = name_conflict(team_id, owner_id, slug, visibility, exclude=exclude)
    if problem:
        raise SkillNameTaken(problem)


def _taken_after_race(
    skill_slug: str, team_id: Any, owner_id: Any, visibility: str, exclude: Any
) -> SkillNameTaken:
    """The unique constraint refused a write that passed the check (two saves at once): say the
    same sentence the check would have."""
    problem = name_conflict(team_id, owner_id, skill_slug, visibility, exclude=exclude)
    return SkillNameTaken(
        problem or f"The name `{skill_slug}` was just taken. Choose another name."
    )


def check_name(
    user: CustomUser,
    team_id: Any,
    slug: Any,
    visibility: Any = None,
    skill_id: Any = None,
) -> dict[str, Any]:
    """The editor's live check: `{"available", "slug", "message"}` for a name typed in the field.
    `visibility` is where the skill is (or is going to be) shared; `skill_id` is the skill being
    edited, so its own name is not a clash. A badly formed name is "not available" with the rule
    as the message. Only the caller's own skills, the team's shared skills and the public names
    are consulted."""
    require_enabled()
    _require_member(user, team_id)
    try:
        clean = text.clean_slug(slug)
    except text.SkillTextError as exc:
        return {"available": False, "slug": str(slug or "").strip().lower(), "message": str(exc)}
    target = _clean_choice(visibility or VISIBILITY_PRIVATE, _VISIBILITIES, "The visibility")
    exclude = None
    if skill_id:
        # Only the caller's own skill in this team may be excluded.
        exclude = (
            Skill.objects.filter(pk=skill_id, owner_id=user.pk, team_id=team_id)
            .values_list("pk", flat=True)
            .first()
        )
    problem = name_conflict(team_id, user.pk, clean, target, exclude=exclude)
    return {"available": problem is None, "slug": clean, "message": problem or ""}


def _slug_free(
    team_id: Any,
    owner_id: Any,
    slug: str,
    *,
    exclude: Any = None,
    visibility: str = VISIBILITY_PRIVATE,
) -> bool:
    return name_conflict(team_id, owner_id, slug, visibility, exclude=exclude) is None


def _free_slug(
    team_id: Any,
    owner_id: Any,
    base: str,
    *,
    exclude: Any = None,
    visibility: str = VISIBILITY_PRIVATE,
) -> str:
    """`base`, or `base-2`, `base-3`... for a skill made without a name (an import, a copy)."""
    candidate = base
    n = 1
    while True:
        try:
            clean = text.clean_slug(candidate)
        except text.SkillTextError:
            clean = None
        if clean and _slug_free(team_id, owner_id, clean, exclude=exclude, visibility=visibility):
            return clean
        n += 1
        suffix = f"-{n}"
        candidate = f"{base[: text.SLUG_MAX - len(suffix)]}{suffix}"
        if n > 200:
            raise SkillError("Could not find a free name for this skill. Give it a name.")


def _wrap(call):
    try:
        return call()
    except text.SkillTextError as exc:
        raise SkillError(str(exc)) from exc


def _require_member(user: CustomUser, team_id: Any) -> None:
    if not is_live_team_member(team_id, user.pk):
        # The same sentence as a missing team: it must not confirm that a team exists.
        raise SkillNotFound("Team not found.")


def create(
    user: CustomUser,
    team_id: Any,
    fields: Fields,
    *,
    source: str = "user",
    forked_from: Skill | None = None,
    forked_from_version_no: int | None = None,
    tags_mode: str = "ensure",
) -> Skill:
    """A new skill, private unless `fields.visibility` says otherwise (and may be set).

    `tags_mode` (MIP-2211): `"strict"` (the editor's REST write) refuses a tag that is not in the
    owner's catalog; `"ensure"` adds a missing one with a neutral colour (a copy or a hand-over)."""
    require_enabled()
    _require_member(user, team_id)
    if source not in _SOURCES or source == "official":
        raise SkillError("Unknown source.")
    title = _wrap(lambda: text.clean_title(fields.title))
    visibility = _clean_choice(
        fields.visibility or VISIBILITY_PRIVATE, _VISIBILITIES, "The visibility"
    )
    slug = (
        _wrap(lambda: text.clean_slug(fields.slug))
        if fields.slug
        else _free_slug(team_id, user.pk, text.slugify(title), visibility=visibility)
    )
    description = _wrap(lambda: text.clean_description(fields.description))
    tags = _wrap(lambda: text.clean_tags(fields.tags))
    if tags_mode != "strict":
        # A copy (or an agent's write) of an official skill is the member's own, and no member's
        # skill is a template (MIP-2398). The editor's strict write is not stripped: it is refused
        # below as a name that is not in the member's tag list, which is the honest answer.
        tags = [t for t in tags if t != text.TEMPLATE_TAG]
    hint = _wrap(lambda: text.clean_argument_hint(fields.argument_hint))
    tool_level = _clean_choice(fields.tool_level or TOOL_LEVEL_READ, _TOOL_LEVELS, "The tool level")
    effort = _clean_choice(fields.effort, _EFFORTS, "The effort") if fields.effort else ""
    markdown = _wrap(lambda: text.check_body_markdown(str(fields.body_markdown or "")))
    blocks = markdown_to_blocks(markdown)

    with transaction.atomic():
        # Serialise one member's creates so two at once cannot both pass the plan count.
        CustomUser.objects.select_for_update().filter(pk=user.pk).first()
        _require_room(user.pk)
        require_name_free(team_id, user.pk, slug, visibility)
        _check_tags(
            tags_mode, team_id, user.pk, tags, colors_from=_source_catalog(forked_from, user.pk)
        )
        note = _create_note(user, team_id, title, blocks)
        try:
            with transaction.atomic():
                skill = Skill.objects.create(
                    team_id=team_id,
                    owner=user,
                    slug=slug,
                    title=title,
                    description=description,
                    tags=tags,
                    icon=_clean_icon(fields.icon),
                    note_id=note.note_id,
                    argument_hint=hint,
                    tool_level=tool_level,
                    effort=effort,
                    language=str(fields.language or "")[:16],
                    source=source,
                    forked_from=forked_from,
                    forked_from_version_no=forked_from_version_no,
                )
        except IntegrityError as exc:  # a racing create took the name
            raise _taken_after_race(slug, team_id, user.pk, VISIBILITY_PRIVATE, None) from exc
        if fields.shares is not None:
            set_grants(user, skill, fields.shares)
        if visibility != VISIBILITY_PRIVATE:
            _set_visibility(skill, user, visibility, fields)
    return skill


def _lock_owner_first(skill_id: Any) -> None:
    from origin.services.skills import tags as skill_tags  # noqa: PLC0415 - tags imports this module

    skill_tags.lock_owner_of_skill(skill_id)


def _lock_owner_first_of_user(user_id: Any) -> None:
    from origin.services.skills import tags as skill_tags  # noqa: PLC0415 - tags imports this module

    skill_tags.lock_owner(user_id)


def _source_catalog(source: Skill | None, copier_id: Any) -> tuple[Any, Any] | None:
    """Whose catalog a copy takes its chip colours from: the original's owner, in its team. Never
    a PUBLIC skill's, unless the copier is its owner or an editor: a stranger who copies from the
    Hub would otherwise read the author's palette out of their own catalog, which the grey chips
    of a public skill exist to prevent."""
    if source is None:
        return None
    if source.visibility == VISIBILITY_PUBLIC and not (
        is_owner(source, copier_id) or can_edit(source, copier_id)
    ):
        return None
    return (source.team_id, source.owner_id)


def _check_tags(
    mode: str,
    team_id: Any,
    owner_id: Any,
    names: list[str],
    *,
    colors_from: tuple[Any, Any] | None = None,
) -> None:
    """The owner's catalog against a skill's tag names, inside the write's transaction (the owner's
    row is already locked, or is locked here): strict refuses an unknown name, ensure adds it."""
    from origin.services.skills import tags as skill_tags  # noqa: PLC0415 - tags imports this module

    if not names:
        return
    if mode == "strict":
        skill_tags.require_known(team_id, owner_id, names)
    else:
        skill_tags.ensure(team_id, owner_id, names, colors_from=colors_from)


def _set_visibility(
    skill: Skill, user: CustomUser, visibility: str, fields: Fields | None = None
) -> None:
    """Move a skill between private / team / public. Team and public need a published version, so
    going there cuts one (a public skill must also pass the content checklist). Going back to
    private keeps the versions and stops everyone else's access at once. Inside a transaction."""
    if visibility == skill.visibility:
        return
    if visibility != VISIBILITY_PRIVATE:
        refuse_if_moderated(skill)
        if skill.forked_from_id and skill.forked_from.status in MODERATED_STATUSES:
            # A copy of a stopped skill is the same text: it does not get shared around the stop.
            raise SkillForbidden("The skill this one was copied from is waiting for an operator.")
    if visibility == VISIBILITY_PUBLIC:
        if not public_enabled():
            raise SkillForbidden("Public skills are not available yet.")
        # Nobody reads a hidden skill, and no hold applies to one: going public now would spend
        # its first public time without a review (MIP-2665).
        if skill.status == STATUS_HIDDEN_BY_TEAM:
            raise SkillForbidden(
                "The team owner hid this skill, so it cannot be made public until they show it."
            )
        problems = public_problems(skill, _live_blocks(skill))
        if problems:
            raise SkillError(
                "This skill cannot be public yet: " + " ".join(problems), problems=problems
            )
        # The Hub's gates (MIP-2047): plan, verified email, account age, a handle, no secrets or
        # personal data, the daily and per-account limits, the author's confirmation of the terms.
        from origin.services.skills import hub  # noqa: PLC0415 - hub imports this module

        hub.require_public_gate(
            user,
            skill,
            new_public=True,
            accept_terms=getattr(fields, "accept_terms", None),
            handle=getattr(fields, "handle", None),
            display_name=getattr(fields, "display_name", None),
        )
    if visibility == VISIBILITY_SPECIFIC and not has_live_grants(skill):
        raise SkillError(
            "Choose at least one person, mention group, group chat or project to share this "
            "skill with, or keep it private."
        )
    # The name has to be free where the skill is going (MIP-2210): the team's shared names for a
    # team skill, the public names for a public one.
    require_name_free(skill.team_id, skill.owner_id, skill.slug, visibility, exclude=skill.pk)
    previous = skill.visibility
    skill.visibility = visibility
    try:
        with transaction.atomic():
            skill.save(update_fields=["visibility", "updated_at"])
    except IntegrityError as exc:  # another skill took the name in the same moment
        skill.visibility = previous
        raise _taken_after_race(
            skill.slug, skill.team_id, skill.owner_id, visibility, skill.pk
        ) from exc
    if visibility == VISIBILITY_PRIVATE:
        # Nobody keeps it, so nobody is a teammate reader if it goes public later (MIP-2679).
        skill.installs.update(from_team=False)
        return
    cut_version(skill, user)  # None when the text is the newest version's already
    if visibility == VISIBILITY_PUBLIC:
        # Set on the way to public and never cleared: 0 means the skill has never been public.
        first_time_public = skill.public_from_version_no == 0
        # The version just checked is the first a stranger may open; the team-only history before
        # it never passed the public checklist.
        skill.public_from_version_no = skill.published_version_no
        skill.save(update_fields=["public_from_version_no"])
        if previous in (VISIBILITY_TEAM, VISIBILITY_SPECIFIC):
            mark_team_installs(skill, previous)
        if not hold_if_flagged(skill) and first_time_public:
            hold_for_first_review(skill, shared_before=previous)
        newest = skill.versions.filter(version_no=skill.published_version_no).first()
        if newest is not None:  # a version cut while team-only has no directory columns yet
            hub.refresh_listing(skill, newest)


def update(user: CustomUser, skill_id: Any, fields: Fields) -> Skill:
    """Change what is given; the owner only. This SAVES THE OWNER'S DRAFT and never cuts a version,
    whatever the visibility (MIP-2177): readers keep the published version until the owner calls
    `publish`. The one exception is an explicit change of visibility to team or public, which
    shares the skill and so publishes its current text (`_set_visibility`)."""
    require_enabled()
    with transaction.atomic():
        # The owner's row first, then the skill: the order Manage tags' rename takes, and the order
        # the public gate needs (it locks the owner) when this save also makes the skill public.
        _lock_owner_first(skill_id)
        skill = get_editable(user.pk, skill_id, lock=True)
        if not is_owner(skill, user.pk):
            # A co-editor writes the text and the details. The name teammates type and who the
            # skill is shared with stay the owner's.
            if fields.slug is not None and fields.slug != skill.slug:
                raise SkillForbidden("Only the owner can rename this skill.")
            if fields.visibility is not None and fields.visibility != skill.visibility:
                raise SkillForbidden("Only the owner can change who this skill is shared with.")
            if fields.shares is not None:
                raise SkillForbidden("Only the owner can change who this skill is shared with.")
            fields.visibility = None
            fields.slug = None
        if fields.title is not None:
            skill.title = _wrap(lambda: text.clean_title(fields.title))
        # The skill's own name is not checked again: a member who already has a skill named like an
        # official one (`triage`, made before the name was reserved) must still be able to save it.
        if fields.slug is not None and str(fields.slug).strip().lower() != skill.slug:
            slug = _wrap(lambda: text.clean_slug(fields.slug))
            if slug != skill.slug:
                # Checked where the skill is read from NOW (a public skill's new name must be free
                # among the public names); a change of visibility in the same call is checked
                # again for where it is going (`_set_visibility`).
                require_name_free(
                    skill.team_id, skill.owner_id, slug, skill.visibility, exclude=skill.pk
                )
                if held_audience(skill) == VISIBILITY_TEAM:  # the team still reads it by name
                    require_name_free(
                        skill.team_id, skill.owner_id, slug, VISIBILITY_TEAM, exclude=skill.pk
                    )
                skill.slug = slug
        if fields.description is not None:
            skill.description = _wrap(lambda: text.clean_description(fields.description))
        if fields.tags is not None:
            new_tags = _wrap(lambda: text.clean_tags(fields.tags))
            # The editor can only pick: a name must be in the OWNER's catalog (a co-editor's tags
            # come from the owner's list). Names the skill already carries are kept even if the
            # owner deleted them from the catalog since: a save of other fields must not fail.
            _check_tags(
                "strict",
                skill.team_id,
                skill.owner_id,
                [n for n in new_tags if n not in (skill.tags or [])],
            )
            skill.tags = new_tags
        if fields.argument_hint is not None:
            skill.argument_hint = _wrap(lambda: text.clean_argument_hint(fields.argument_hint))
        if fields.tool_level is not None:
            skill.tool_level = _clean_choice(fields.tool_level, _TOOL_LEVELS, "The tool level")
        if fields.effort is not None:
            skill.effort = (
                _clean_choice(fields.effort, _EFFORTS, "The effort") if fields.effort else ""
            )
        if fields.icon is not None:
            skill.icon = _clean_icon(fields.icon)
        if fields.language is not None:
            skill.language = str(fields.language or "")[:16]
        push: tuple[int, list[dict]] | None = None
        if fields.body_markdown is not None:
            markdown = _wrap(lambda: text.check_body_markdown(str(fields.body_markdown)))
            blocks = markdown_to_blocks(markdown)
            if skill.note_id is not None:
                _save_note(skill.note_id, title=skill.title, body=blocks)
                push = (skill.note_id, blocks)
        elif fields.title is not None and skill.note_id is not None:
            _save_note(skill.note_id, title=skill.title)
        try:
            with transaction.atomic():
                skill.save()
        except IntegrityError as exc:  # a racing write took the new name
            raise _taken_after_race(
                skill.slug, skill.team_id, skill.owner_id, skill.visibility, skill.pk
            ) from exc
        if fields.shares is not None and is_owner(skill, user.pk):
            set_grants(user, skill, fields.shares)
            target = _clean_choice(
                fields.visibility or skill.visibility, _VISIBILITIES, "The visibility"
            )
            if target == VISIBILITY_SPECIFIC and not has_live_grants(skill):
                raise SkillError(
                    "Choose at least one person, mention group, group chat or project to share "
                    "this skill with, or keep it private."
                )
        if fields.visibility is not None:
            _set_visibility(
                skill,
                user,
                _clean_choice(fields.visibility, _VISIBILITIES, "The visibility"),
                fields,
            )
        if push:
            transaction.on_commit(lambda: _push_to_editor(*push))
    skill.refresh_from_db()
    return skill


def publish(user: CustomUser, skill_id: Any, *, changelog: str = "") -> SkillVersion:
    """Cut a new version from the live text and make it the one readers get. The owner only; a
    private skill has no readers, so it refuses. A public skill passes the content checklist
    again: the text may have changed since it went public."""
    require_enabled()
    with transaction.atomic():
        _lock_owner_first(skill_id)  # before the skill: a tag rename holds the owner, then skills
        skill = get_editable(user.pk, skill_id, lock=True)
        if skill.visibility == VISIBILITY_PRIVATE:
            raise SkillError("A private skill has no readers: share it with your team first.")
        refuse_if_moderated(skill)
        if skill.visibility == VISIBILITY_PUBLIC:
            problems = public_problems(skill, _live_blocks(skill))
            if problems:
                raise SkillError(
                    "This skill cannot be published yet: " + " ".join(problems), problems=problems
                )
            from origin.services.skills import hub  # noqa: PLC0415 - hub imports this module

            # The same gates as going public (the account may have changed since), but not the
            # terms: they were confirmed when the skill first went public.
            hub.require_public_gate(user, skill, new_public=False)
        version = cut_version(skill, user, changelog=changelog)
        if version is None:
            raise SkillConflict("Nothing changed since the last version.")
        hold_if_flagged(skill)
    return version


def delete(user: CustomUser, skill_id: Any) -> None:
    """Delete a skill, its versions, installs and stars, and its body note. The owner only."""
    require_enabled()
    with transaction.atomic():
        skill = get_owned(user.pk, skill_id, lock=True, need_team=False)
        _delete_skill_and_note(skill)


def _delete_skill_and_note(skill: Skill) -> None:
    note_id, team_id = skill.note_id, skill.team_id
    skill.delete()
    if note_id is not None:
        try:
            delete_note(team_id=team_id, family="personal", note_id=note_id, skill_body=True)
        except DeleteRefused:  # a body that is already gone is not a failure
            logger.warning("skills: body note %s was already gone", note_id)


def erase_for_user(user: CustomUser) -> None:
    """Account erasure. The person's TEAM skills move to the team owner (design section 6: the
    team keeps what it shares); every other skill of theirs goes with them (private, and a team
    skill with no live team owner to take it), and so do their stars, installs and co-editor
    rows (counters are corrected)."""
    for team_id in set(
        Skill.objects.filter(owner=user, visibility=VISIBILITY_TEAM).values_list(
            "team_id", flat=True
        )
    ):
        hand_over_team_skills(team_id, user.pk)
    drop_editor_rows(user.pk)
    SkillGrant.objects.filter(user=user).delete()  # the account is soft-deleted: nothing cascades
    for skill in Skill.objects.filter(owner=user):
        _delete_skill_and_note(skill)
    for star in SkillStar.objects.filter(user=user).select_related("skill"):
        Skill.objects.filter(pk=star.skill_id, star_count__gt=0).update(
            star_count=F("star_count") - 1
        )
    SkillStar.objects.filter(user=user).delete()
    for install in SkillInstall.objects.filter(user=user, counted=True):
        Skill.objects.filter(pk=install.skill_id, install_count__gt=0).update(
            install_count=F("install_count") - 1
        )
    SkillInstall.objects.filter(user=user).delete()
    # The account row is soft-deleted, so the CASCADE alone would never remove these.
    SkillRunConfirmation.objects.filter(user=user).delete()


# -- sharing with chosen people (MIP-2212) ------------------------------------------------------------


def _grant_target(grant: SkillGrant) -> tuple[str, str]:
    """`(kind, id)` of a grant, as the wire names them."""
    if grant.user_id is not None:
        return GRANT_USER, str(grant.user_id)
    if grant.mention_group_id is not None:
        return GRANT_MENTION_GROUP, str(grant.mention_group_id)
    if grant.channel_id is not None:
        return GRANT_GROUP_CHAT, str(grant.channel_id)
    return GRANT_PROJECT, str(grant.project_id)


def _parse_shares(raw: Any) -> list[tuple[str, str]]:
    """The wire list `[{kind, id}]` as unique `(kind, id)` pairs, in order. A malformed entry is a
    refusal, never skipped: the owner must see that something they chose was not saved."""
    if not isinstance(raw, list):
        raise SkillError("`shares` must be a list of {kind, id}.")
    if len(raw) > MAX_GRANTS * 2:  # before any per-item work: a huge list is refused outright
        raise SkillError(f"A skill can be shared with up to {MAX_GRANTS} people and groups.")
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise SkillError("Each share needs a kind and an id.")
        kind = str(item.get("kind") or "")
        ident = str(item.get("id") if item.get("id") is not None else "").strip()
        if kind not in _GRANT_KINDS or not ident:
            raise SkillError(
                f"A share's kind must be one of: {', '.join(_GRANT_KINDS)}, and it needs an id."
            )
        # The id as the database spells it (lower-case UUID, no leading zeros), so a chip sent back
        # in another spelling is the grant that exists, not a new one.
        ident = (
            (_uuid_or_none(ident) if kind in (GRANT_USER, GRANT_GROUP_CHAT) else None)
            or (
                str(_int_or_none(ident))
                if kind in (GRANT_MENTION_GROUP, GRANT_PROJECT) and _int_or_none(ident) is not None
                else None
            )
            or ident
        )
        if (kind, ident) not in seen:
            seen.add((kind, ident))
            out.append((kind, ident))
    if len(out) > MAX_GRANTS:
        raise SkillError(f"A skill can be shared with up to {MAX_GRANTS} people and groups.")
    return out


def _uuid_or_none(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def _int_or_none(value: str) -> int | None:
    return int(value) if value.isascii() and value.isdigit() and len(value) < 18 else None


def _new_grant(owner: CustomUser, skill: Skill, kind: str, ident: str) -> SkillGrant:
    """A grant the owner is ADDING, checked: the target is in the skill's team, and the owner may
    see it themselves (a person on the team; a mention group of the team; a group chat or a project
    the owner is in), so a skill cannot be used to learn that a hidden chat or project exists or to
    pull its members in. The same refusal for a missing target and a forbidden one."""
    nope = SkillError("That person or group cannot be added. Pick one from the list.")
    row = SkillGrant(skill=skill, created_by=owner)
    if kind == GRANT_USER:
        uid = _uuid_or_none(ident)
        if uid is None or uid == str(owner.pk) or not is_team_member(skill.team_id, uid):
            raise nope
        if not CustomUser.objects.filter(pk=uid, is_deleted=False).exists():
            raise nope
        row.user_id = uid
    elif kind == GRANT_MENTION_GROUP:
        gid = _int_or_none(ident)
        if (
            gid is None
            or not MentionGroupMaster.objects.filter(
                group_id=gid, team_id=skill.team_id, is_deleted=False
            ).exists()
        ):
            raise nope
        row.mention_group_id = gid
    elif kind == GRANT_GROUP_CHAT:
        cid = _uuid_or_none(ident)
        if (
            cid is None
            or not Channel.objects.filter(
                pk=cid,
                team_id=skill.team_id,
                kind=ChannelKind.GM,
                is_deleted=False,
                is_external=False,
            ).exists()
            or not ChannelMember.objects.filter(
                channel_id=cid, user_id=owner.pk, is_deleted=False
            ).exists()
        ):
            raise nope
        row.channel_id = cid
    else:
        pid = _int_or_none(ident)
        if (
            pid is None
            or not ProjectMaster.objects.filter(
                project_id=pid, team_id=skill.team_id, is_deleted=False
            ).exists()
            or not is_project_member(pid, owner.pk, live_only=True)
        ):
            raise nope
        row.project_id = pid
    return row


def has_live_grants(skill: Skill) -> bool:
    """Does the skill name anybody who can still be named: a person, group, chat or project that
    has not been deleted? (A grant to a deleted group is a row that reaches nobody.)"""
    return skill.grants.filter(
        Q(user__isnull=False, user__is_deleted=False)
        | Q(mention_group__isnull=False, mention_group__is_deleted=False)
        | Q(channel__isnull=False, channel__is_deleted=False)
        | Q(project__isnull=False, project__is_deleted=False)
    ).exists()


def set_grants(owner: CustomUser, skill: Skill, shares: Any) -> list[SkillGrant]:
    """Replace the skill's grants with this list (the owner only; the caller has checked, inside a
    transaction with the skill locked). A pair that is already a grant stays as it is, whatever the
    owner can see TODAY (they may have left that chat since); only a pair that is new is checked."""
    wanted = _parse_shares(shares)
    current = {_grant_target(g): g for g in skill.grants.all()}
    new_rows = [
        _new_grant(owner, skill, kind, ident)
        for kind, ident in wanted
        if (kind, ident) not in current
    ]  # every refusal comes before anything is removed
    for key, grant in current.items():
        if key not in wanted:
            grant.delete()
    kept = [current[key] for key in wanted if key in current]
    for row in new_rows:
        try:
            with transaction.atomic():
                row.save()
        except IntegrityError:  # the same grant added in the same moment
            continue
        kept.append(row)
    return kept


def grants_view(skill: Skill, viewer_id: Any) -> list[dict[str, Any]]:
    """The grants as the editor shows them (the owner's page): kind, id, a name and, for a group, how
    many people are in it now. A chat or project the viewer can no longer see has no name (the
    editor says so): the skill must not keep telling an owner a hidden title they left. Constant
    queries however many grants."""
    grants = list(skill.grants.all())
    if not grants:
        return []
    user_ids = [g.user_id for g in grants if g.user_id]
    group_ids = [g.mention_group_id for g in grants if g.mention_group_id]
    chat_ids = [g.channel_id for g in grants if g.channel_id]
    project_ids = [g.project_id for g in grants if g.project_id]
    names: dict[tuple[str, str], str] = {}
    counts: dict[tuple[str, str], int] = {}
    for u in CustomUser.objects.filter(pk__in=user_ids):
        names[(GRANT_USER, str(u.pk))] = u.username or ""
    for g in MentionGroupMaster.objects.filter(group_id__in=group_ids, is_deleted=False):
        names[(GRANT_MENTION_GROUP, str(g.group_id))] = g.group_name
    for gid, n in (
        MentionGroupMembers.objects.filter(group_id__in=group_ids, group__is_deleted=False)
        .values_list("group_id")
        .annotate(n=Count("id"))
    ):
        counts[(GRANT_MENTION_GROUP, str(gid))] = n
    seen_chats = set(
        ChannelMember.objects.filter(
            channel_id__in=chat_ids, user_id=viewer_id, is_deleted=False
        ).values_list("channel_id", flat=True)
    )
    for ch in Channel.objects.filter(pk__in=seen_chats, kind=ChannelKind.GM, is_deleted=False):
        names[(GRANT_GROUP_CHAT, str(ch.pk))] = ch.title or ""
    for cid, n in (
        ChannelMember.objects.filter(
            channel_id__in=seen_chats, is_deleted=False, channel__kind=ChannelKind.GM
        )
        .values_list("channel_id")
        .annotate(n=Count("id"))
    ):
        counts[(GRANT_GROUP_CHAT, str(cid))] = n
    mine_projects = set(
        ProjectMembers.objects.filter(
            project_id__in=project_ids, attendee_id=viewer_id
        ).values_list("project_id", flat=True)
    )
    seen_projects: list[int] = []
    for pr in ProjectMaster.objects.filter(project_id__in=project_ids, is_deleted=False):
        if pr.project_id in mine_projects or str(pr.owner_id) == str(viewer_id):
            names[(GRANT_PROJECT, str(pr.project_id))] = pr.project_name
            seen_projects.append(pr.project_id)
    for pid, n in (
        ProjectMembers.objects.filter(project_id__in=seen_projects, project__is_deleted=False)
        .values_list("project_id")
        .annotate(n=Count("id"))
    ):
        counts[(GRANT_PROJECT, str(pid))] = n
    out = []
    for g in grants:
        key = _grant_target(g)
        out.append(
            {
                "kind": key[0],
                "id": key[1],
                "name": names.get(key, ""),
                # `None` = a person (no count).
                "memberCount": counts.get(key, 0) if key[0] != GRANT_USER else None,
                "available": key in names,
            }
        )
    order = {k: i for i, k in enumerate(_GRANT_KINDS)}
    out.sort(key=lambda r: (order[r["kind"]], r["name"].lower()))
    return out


# -- team sharing: co-editors, hide, hand-over ------------------------------------------------------


def editors_of(skill: Skill) -> list[CustomUser]:
    """The co-editors, by name: the Editor rows whose holders are still on the skill's team."""
    if skill.note_id is None:
        return []
    ids = list(_editor_rows(skill.note_id).values_list("user_id", flat=True))
    if not ids:
        return []
    # Who of them is on the team, in one query (the team owner counts as a member).
    on_team = {
        str(i)
        for i in TeamMembers.objects.filter(
            team_id=skill.team_id, attendee_id__in=ids, is_deleted=False
        ).values_list("attendee_id", flat=True)
    } | {
        str(i)
        for i in TeamMaster.objects.filter(team_id=skill.team_id, owner_id__in=ids).values_list(
            "owner_id", flat=True
        )
    }
    return [
        u
        for u in CustomUser.objects.filter(pk__in=ids).order_by("username")
        if str(u.pk) in on_team
    ]


def list_editors(user_id: Any, skill_id: Any) -> list[CustomUser]:
    """Who edits this skill with its owner. The owner and the co-editors may ask."""
    require_enabled()
    skill = get_readable(user_id, skill_id)
    if not (is_owner(skill, user_id) or is_editor(skill, user_id)):
        raise SkillForbidden("Only the owner and the editors can see who edits this skill.")
    return editors_of(skill)


def add_editor(user: CustomUser, skill_id: Any, target_id: Any) -> list[CustomUser]:
    """Invite a member of the skill's team to edit it. The owner only. The person must be on the
    team now (a guest is not), the owner cannot invite themself, and a skill an operator took down
    takes no new editors. Idempotent."""
    require_enabled()
    with transaction.atomic():
        skill = get_owned(user.pk, skill_id, lock=True)
        if skill.status == STATUS_TAKEN_DOWN:
            raise SkillForbidden("This skill was taken down.")
        if skill.note_id is None:
            raise SkillError("This skill has no text to edit.")
        target = CustomUser.objects.filter(pk=target_id, is_deleted=False).first()
        # Lock the person's membership row, so a removal that races this invitation either ran
        # first (and the check below refuses) or runs after (and `drop_editor_rows` ends the row).
        TeamMembers.objects.select_for_update().filter(
            team_id=skill.team_id, attendee_id=target_id
        ).first()
        # The same sentence for "no such person" and "not on this team": it must not tell which.
        if target is None or not is_team_member(skill.team_id, target.pk):
            raise SkillNotFound("That person is not on this team.")
        if is_owner(skill, target.pk):
            raise SkillError("The owner already edits this skill.")
        rows = _editor_rows(skill.note_id)
        if not rows.filter(user_id=target.pk).exists() and rows.count() >= MAX_EDITORS:
            raise SkillError(f"A skill may have up to {MAX_EDITORS} editors.")
        NotePermissionMaster.objects.update_or_create(
            user=target,
            note_type=NOTE_TYPE_PERSONAL,
            note_id=skill.note_id,
            defaults={"team_id": skill.team_id, "role_id": ROLE_EDITOR},
        )
    return editors_of(skill)


def remove_editor(user: CustomUser, skill_id: Any, target_id: Any) -> list[CustomUser]:
    """Take a co-editor's role away. The owner may remove anyone; a co-editor may remove only
    themself (leave the skill). The note's search chunks are purged: the index stamped the
    editor as a reader, and the reindex restores them with the narrower list."""
    require_enabled()
    with transaction.atomic():
        skill = get_readable(user.pk, skill_id)
        leaving = str(target_id) == str(user.pk)
        if not (is_owner(skill, user.pk) or (leaving and is_editor(skill, user.pk))):
            raise SkillForbidden("Only the owner can remove an editor.")
        skill = Skill.objects.select_for_update().get(pk=skill.pk)
        deleted, _ = _editor_rows(skill.note_id).filter(user_id=target_id).delete()
        if not deleted:
            raise SkillNotFound("That person is not an editor of this skill.")
    _search_narrowed([skill.note_id])
    return editors_of(skill)


def _search_narrowed(note_ids: list[int]) -> None:
    """Who may read these body notes got smaller: drop their chunks and touch the notes, so the
    incremental reindex restores them with the narrower ACL. Best effort; the sweep retries."""
    from origin.search_engine.purge import purge_note  # noqa: PLC0415 - search_engine is heavy

    for note_id in note_ids:
        purge_note("personal", note_id)
    PersonalNoteMaster.objects.filter(note_id__in=note_ids).update(ts_updated_at=timezone.now())


def drop_editor_rows(user_id: Any, team_id: Any = None) -> int:
    """The person left a team (or the account): end their co-editing there. `team_id=None` = every
    team. `revoke_team_note_roles` does not reach a skill's hidden folder, so this does."""
    skills = Skill.objects.filter(note_id__isnull=False)
    if team_id is not None:
        skills = skills.filter(team_id=team_id)
    rows = NotePermissionMaster.objects.filter(
        user_id=user_id,
        note_type=NOTE_TYPE_PERSONAL,
        role_id=ROLE_EDITOR,
        note_id__in=skills.values("note_id"),
    )
    note_ids = list(rows.values_list("note_id", flat=True))
    if not note_ids:
        return 0
    deleted, _ = rows.delete()
    _search_narrowed(note_ids)
    return deleted


def end_sharing_for_leaver(user_id: Any, team_id: Any) -> int:
    """The person left a team (MIP-2212). Their `specific` skills in it stop being shared (they move
    to private, the grants stay in case they come back: a team skill is handed to the team owner, but
    a skill shared with chosen people was theirs, not the team's), and the grants that named them as a
    person end. A group grant needs no change: the reader check asks the live membership and the team
    every time. Returns how many skills stopped being shared."""
    with transaction.atomic():
        stopped = Skill.objects.filter(
            owner_id=user_id, team_id=team_id, visibility=VISIBILITY_SPECIFIC
        ).update(visibility=VISIBILITY_PRIVATE, updated_at=timezone.now())
        # The same for one that waits for its Hub listing and still runs for them (MIP-2676).
        stopped += Skill.objects.filter(
            held_for_team_q(),
            owner_id=user_id,
            team_id=team_id,
            review_audience=VISIBILITY_SPECIFIC,
        ).update(review_audience="", updated_at=timezone.now())
        SkillGrant.objects.filter(user_id=user_id, skill__team_id=team_id).delete()
    return stopped


def set_hidden(user: CustomUser, skill_id: Any, hidden: bool) -> Skill:
    """The team owner hides a team skill from the team, or shows it again. The status is
    `hidden_by_team`; it never overwrites an operator's (`reported_hidden`, `taken_down`) and an
    owner's own change of visibility does not clear it. The skill's owner and co-editors keep
    editing it; everybody else gets the "not found"."""
    require_enabled()
    with transaction.atomic():
        skill = get_readable(user.pk, skill_id)
        if is_owner(skill, user.pk):
            raise SkillForbidden("This is your own skill: make it private instead of hiding it.")
        if not is_team_owner(skill, user.pk):
            raise SkillForbidden("Only the team owner can hide a team skill.")
        skill = Skill.objects.select_for_update().get(pk=skill.pk)
        if skill.visibility not in (VISIBILITY_TEAM, VISIBILITY_SPECIFIC):
            raise SkillError("Only a skill shared with the team can be hidden from the team.")
        if skill.status not in (STATUS_ACTIVE, STATUS_HIDDEN_BY_TEAM):
            raise SkillConflict("An operator is looking at this skill: it cannot be changed here.")
        wanted = STATUS_HIDDEN_BY_TEAM if hidden else STATUS_ACTIVE
        if skill.status != wanted:
            skill.status = wanted
            skill.save(update_fields=["status", "updated_at"])
            logger.info("skills: team owner %s set skill %s to %s", user.pk, skill.pk, skill.status)
    return skill


def hand_over_team_skills(team_id: Any, leaver_id: Any) -> int:
    """The leaver's TEAM skills in this team move to the team owner (design section 6). Each moves
    with its body note (owner, hidden folder), its versions, stars and copies; the co-editors stay;
    the name is made free for the new owner if they already use it. The new owner's plan count is
    not checked: this is a hand-over, not a new skill. With no other live team owner there is
    nobody to take them and nothing changes (the caller then deletes). Returns how many moved."""
    team = (
        TeamMaster.objects.filter(team_id=team_id, is_deleted=False).select_related("owner").first()
    )  # a team that is closing has nobody to hand over to: its skills go with it
    heir = team.owner if team else None
    if heir is None or str(heir.pk) == str(leaver_id) or heir.is_deleted:
        return 0
    moved = 0
    with transaction.atomic():
        # The heir's row first (the order every tag write takes): a rename in the heir's catalog
        # cannot then slip between this copy of the names and the move of the skills.
        _lock_owner_first_of_user(heir.pk)
        skills = list(
            Skill.objects.select_for_update().filter(
                team_id=team_id, owner_id=leaver_id, visibility=VISIBILITY_TEAM
            )
        )
        for skill in skills:
            if skill.note_id is not None:
                folder = _skill_folder(heir, team_id)
                NotePermissionMaster.objects.filter(
                    note_type=NOTE_TYPE_PERSONAL, note_id=skill.note_id, user_id=heir.pk
                ).delete()  # an Editor row of the heir: they own it now
                note = PersonalNoteMaster.objects.filter(note_id=skill.note_id).first()
                if note is not None:
                    note.owner = heir
                    note.folder_id = folder.folder_id
                    note.save(update_fields=["owner", "folder_id", "ts_updated_at"])
            if not _slug_free(team_id, heir.pk, skill.slug, exclude=skill.pk):
                skill.slug = _free_slug(
                    team_id, heir.pk, skill.slug, exclude=skill.pk, visibility=skill.visibility
                )
            # The heir's catalog gets the tags the skill carries, in the leaver's colours (MIP-2211).
            _check_tags(
                "ensure", team_id, heir.pk, skill.tags or [], colors_from=(team_id, leaver_id)
            )
            skill.owner = heir
            fields = ["owner", "slug", "updated_at"]
            if skill.status == STATUS_HIDDEN_BY_TEAM:
                # The team owner is the one who hid it and is now its owner, who cannot show their
                # own skill again (`set_hidden`): the hide ends with the hand-over.
                skill.status = STATUS_ACTIVE
                fields.append("status")
            skill.save(update_fields=fields)
            moved += 1
        note_ids = [s.note_id for s in skills if s.note_id is not None]
        if note_ids:
            # The index stamped the old owner as the note's reader.
            transaction.on_commit(lambda: _search_narrowed(note_ids))
    return moved


def attribution(skill: Skill, user_id: Any) -> dict[str, Any] | None:
    """Where a copy came from, for the page of the copy: `None` for a skill that is not a copy (or
    whose original is gone), the original's title, author and version when the viewer may still read
    it, else `{"available": False}`: a skill that went private must not keep telling people its
    title."""
    if skill.forked_from_id is None:
        return None
    origin = (
        Skill.objects.select_related("owner", "owner__skill_profile")
        .filter(pk=skill.forked_from_id)
        .first()
    )
    out: dict[str, Any] = {"versionNo": skill.forked_from_version_no}
    if origin is None or not can_read(origin, user_id):
        return {**out, "available": False}
    version = None if reads_draft(origin, user_id) else version_for(origin, user_id)
    out.update(
        available=True,
        id=str(origin.pk),
        title=(version.title if version else origin.title),
        ownerName=(
            origin.owner.username if origin.owner_id and shared_as(origin) != "public" else ""
        ),
    )
    if shared_as(origin) == VISIBILITY_PUBLIC:
        # A public skill is credited by its public handle (never the account name); a copy keeps
        # the credit even after the original's author changes the text.
        from origin.services.skills import hub  # noqa: PLC0415 - hub imports this module

        author = hub.author_of(origin)
        if author:
            out["author"] = author
    return out


# -- reading --------------------------------------------------------------------------------------


def version_for(skill: Skill, user_id: Any) -> SkillVersion | None:
    """The version a reader gets: the published one (None when the owner has cut none yet)."""
    if skill.published_version_no <= 0:
        return None
    return skill.versions.filter(version_no=skill.published_version_no).first()


def body_markdown_for(skill: Skill, user_id: Any) -> str:
    """The owner and the co-editors read the live note; everybody else the published version."""
    if reads_draft(skill, user_id):
        return live_markdown(skill)
    version = version_for(skill, user_id)
    return version.body_markdown if version else ""


def _readable_versions(skill: Skill, user_id: Any) -> QuerySet[SkillVersion]:
    """The versions this member may open. The owner and the co-editors: all. A reader: up to the
    published one, never a draft cut ahead of it; and for a PUBLIC skill only from the version that
    passed the public checklist (`public_from_version_no`), never the team-only history before it,
    except for a teammate who kept it from the team (`kept_from_team`, MIP-2679)."""
    qs = skill.versions.all()
    if reads_draft(skill, user_id):
        return qs
    qs = qs.filter(version_no__lte=skill.published_version_no)
    if shared_as(skill) == VISIBILITY_PUBLIC and not kept_from_team(skill, user_id):
        qs = qs.filter(version_no__gte=skill.public_from_version_no)
    return qs


def get_version(user_id: Any, skill_id: Any, version_no: int) -> tuple[Skill, SkillVersion]:
    skill = get_readable(user_id, skill_id)
    version = _readable_versions(skill, user_id).filter(version_no=version_no).first()
    if version is None:
        raise SkillNotFound("Version not found.")
    return skill, version


def versions_of(user_id: Any, skill_id: Any) -> tuple[Skill, list[SkillVersion]]:
    skill = get_readable(user_id, skill_id)
    return skill, list(_readable_versions(skill, user_id))


TABS = ("mine", "team", "installed", "starred")


def list_for(user: CustomUser, team_id: Any, tab: str) -> QuerySet[Skill]:
    """A tab of the skills page. `mine`: the member's own in this team. `team`: teammates'
    published team skills in this team. `installed`: the skills the member installed (public ones,
    and this team's, MIP-2589).
    `starred`: everything they starred that they can still read."""
    require_enabled()
    if tab not in TABS:
        raise SkillError(f"`tab` must be one of: {', '.join(TABS)}.")
    # Readers' tabs sort by when the PUBLISHED version was cut, never by `updated_at`: a draft save
    # moves that column, and a teammate must not see a skill jump to the top for an edit they
    # cannot read yet (MIP-2177). A skill with no published version (the owner's own) sorts last.
    published_at = Subquery(
        SkillVersion.objects.filter(
            skill_id=OuterRef("pk"), version_no=OuterRef("published_version_no")
        ).values("created_at")[:1]
    )
    base = Skill.objects.select_related("owner", "owner__skill_profile")
    if tab == "installed":
        installed = base.filter(visible_to(user.pk), installs__user=user)
        if team_id is not None:  # another team's skill does not run here
            public = Q(visibility=VISIBILITY_PUBLIC) & ~held_for_team_q()
            installed = installed.filter(public | Q(team_id=team_id))
        return (
            installed.exclude(owner=user)
            .annotate(shown_at=published_at)
            .order_by(F("shown_at").desc(nulls_last=True), "-updated_at")
        )
    if tab == "starred":
        return (
            base.filter(visible_to(user.pk), stars__user=user)
            .annotate(shown_at=published_at)
            .order_by(F("shown_at").desc(nulls_last=True), "-updated_at")
        )
    _require_member(user, team_id)
    if tab == "mine":
        return base.filter(owner=user, team_id=team_id).order_by("-updated_at")
    # What the team page shows: the published team skills of teammates, plus the skills the member
    # co-edits (a private one the owner invited them to included) and, for the team owner, the team
    # skills they hid. `visible_to` already holds exactly those rules; this narrows it to the team
    # and to somebody else's skills.
    return (
        base.filter(team_id=team_id)
        .filter(visible_to(user.pk))
        .exclude(Q(visibility=VISIBILITY_PUBLIC) & ~held_for_team_q())
        .exclude(owner=user)
        .annotate(shown_at=published_at)
        .order_by(F("shown_at").desc(nulls_last=True), "-updated_at")
    )


# -- copy, install, star --------------------------------------------------------------------------


def copy(user: CustomUser, skill_id: Any, team_id: Any) -> Skill:
    """A new PRIVATE skill owned by the copier, in `team_id`, from what they can read. It keeps
    `forked_from` and starts at no version; it does not follow the original afterwards. Anyone
    who can read a skill can copy it (the owner included: a fork of one's own)."""
    require_enabled()
    source = get_readable(user.pk, skill_id)
    if held_audience(source) and not is_owner(source, user.pk):
        # Reading and running go on during the review (MIP-2676); a copy would carry the text
        # around it.
        raise SkillForbidden("This skill is waiting for a review, so it cannot be copied yet.")
    refuse_if_moderated(
        source
    )  # the owner reads a stopped skill, but cannot copy it around the stop
    if not is_owner(source, user.pk):
        if source.visibility in (VISIBILITY_PRIVATE, VISIBILITY_SPECIFIC):
            # A co-editor was invited to work on it, and a person it was shared with to use it:
            # neither is invited to take it elsewhere, where the copy could be shared more widely
            # than its owner chose (design section 6, MIP-2212).
            raise SkillForbidden(
                "Only the owner can copy a skill that is not shared with the whole team."
            )
        if source.status != STATUS_ACTIVE:
            raise SkillForbidden("This skill is hidden from the team.")
        if source.visibility in (VISIBILITY_TEAM, VISIBILITY_SPECIFIC) and str(
            source.team_id
        ) != str(team_id):
            # A team's skill stays in its team: cross-team sharing is the Hub's job (public skills).
            raise SkillForbidden("A team skill can only be copied into its own team.")
    version = version_for(source, user.pk) if not is_owner(source, user.pk) else None
    if is_owner(source, user.pk):
        markdown = live_markdown(source)
        version_no = source.current_version_no or None
    elif version is not None:
        markdown = version.body_markdown
        version_no = version.version_no
    else:  # a reader of a skill with no version cannot exist (`can_read`), kept for safety
        raise SkillNotFound
    title = version.title if version else source.title
    copy_ = create(
        user,
        team_id,
        Fields(
            title=title,
            slug=None,
            description=version.description if version else source.description,
            tags=version.tags if version else source.tags,
            icon=source.icon,
            argument_hint=version.argument_hint if version else source.argument_hint,
            tool_level=version.tool_level if version else source.tool_level,
            effort=source.effort,
            language=source.language,
            body_markdown=markdown,
        ),
        forked_from=source,
        forked_from_version_no=version_no,
    )
    if not is_owner(source, user.pk):  # a fork of one's own skill is not a use by someone else
        Skill.objects.filter(pk=source.pk).update(copy_count=F("copy_count") + 1)
    marks: dict[str, Any] = {}
    if source.source_harmful_at is not None:
        # A copy of a copy of a skill taken down as harmful carries the same text (MIP-2192).
        marks["source_harmful_at"] = source.source_harmful_at
    if source.outside_source_at is not None or (
        source.visibility == VISIBILITY_PUBLIC
        and not source.is_official
        and not is_owner(source, user.pk)
        and not kept_from_team(source, user.pk, team_id)
    ):
        # A stranger's text stays a stranger's text in a copy, and in a copy of that (MIP-2646).
        marks["outside_source_at"] = source.outside_source_at or timezone.now()
    if marks:
        Skill.objects.filter(pk=copy_.pk).update(**marks)
        for name, value in marks.items():
            setattr(copy_, name, value)
    return copy_


def install(user: CustomUser, skill_id: Any) -> SkillInstall:
    """Pin the published version of a skill into the member's list: a public one (the Genos Hub) or
    one shared with them in a team (Team skills, MIP-2589). Only an installed skill, or their own,
    runs. A team install stays usable only while the person can still read the skill (`can_read`,
    asked at every run), so leaving the team ends it."""
    require_enabled()
    skill = get_readable(user.pk, skill_id)
    if is_owner(skill, user.pk):
        raise SkillError("This is your own skill.")
    if skill.visibility == VISIBILITY_PRIVATE:
        raise SkillError("A private skill is not shared, so it cannot be installed.")
    if not _published(skill):
        raise SkillError("This skill cannot be installed right now: it has no shared version.")
    if shared_as(skill) != VISIBILITY_PUBLIC and not is_team_member(skill.team_id, user.pk):
        raise SkillNotFound
    with transaction.atomic():
        row, created = SkillInstall.objects.get_or_create(
            user=user,
            skill=skill,
            # Installed while its listing waits: from the team (MIP-2679), whatever stops follow.
            defaults={
                "version_no": skill.published_version_no,
                "from_team": bool(held_audience(skill)),
            },
        )
        if created:
            Skill.objects.filter(pk=skill.pk).update(install_count=F("install_count") + 1)
    return row


def uninstall(user: CustomUser, skill_id: Any) -> None:
    require_enabled()
    with transaction.atomic():
        row = SkillInstall.objects.select_for_update().filter(user=user, skill_id=skill_id).first()
        if row is None:
            return
        row.delete()
        if row.counted:
            Skill.objects.filter(pk=skill_id, install_count__gt=0).update(
                install_count=F("install_count") - 1
            )


class SkillUpdateMoved(SkillConflict):
    code = "update_moved"


def accept_update(
    user: CustomUser, skill_id: Any, expected_version_no: int | None = None
) -> SkillInstall:
    """Move an install to the skill's newest published version (the member saw the diff).
    `expected_version_no` is the version the diff shown to the member ended at: when the author has
    published another one since, the move is refused (`update_moved`) so nobody accepts text they
    did not read. It never confirms the run card: an outside version asks once, on its first run."""
    require_enabled()
    skill = get_readable(user.pk, skill_id)
    with transaction.atomic():
        # Locked, so a publish that commits between the check and the save cannot move the install
        # to a version the member never saw.
        skill = Skill.objects.select_for_update().get(pk=skill.pk)
        row = SkillInstall.objects.filter(user=user, skill=skill).first()
        if row is None:
            raise SkillNotFound("You have not installed this skill.")
        if expected_version_no is not None and expected_version_no != skill.published_version_no:
            raise SkillUpdateMoved("The author published another version while you were reading.")
        row.version_no = skill.published_version_no
        row.save(update_fields=["version_no"])
    return row


# What an update diff may carry back: a skill is a short document, so these are generous; a body
# past either cap is not diffed at all (`difflib` is quadratic in the worst case) and the card says so.
DIFF_MAX_SOURCE_LINES = 4000
DIFF_MAX_LINES = 600
DIFF_MAX_CHARS = 60_000
# The fields whose change a reader should see next to the text, with the camelCase name the API uses.
_DIFF_FIELDS = (
    ("title", "title"),
    ("description", "description"),
    ("tags", "tags"),
    ("argument_hint", "argumentHint"),
    ("effort", "effort"),
    ("language", "language"),
    ("slug", "slug"),
    ("tool_level", "toolLevel"),
)


def _unified(old: str, new: str) -> tuple[str, bool]:
    """A unified diff of two texts, bounded; `(diff, truncated)`."""
    old_lines, new_lines = old.splitlines(), new.splitlines()
    if len(old_lines) > DIFF_MAX_SOURCE_LINES or len(new_lines) > DIFF_MAX_SOURCE_LINES:
        return "", True
    out: list[str] = []
    size = 0
    for line in difflib.unified_diff(old_lines, new_lines, "installed", "new", n=3, lineterm=""):
        size += len(line) + 1
        if len(out) >= DIFF_MAX_LINES or size > DIFF_MAX_CHARS:
            return "\n".join(out), True
        out.append(line)
    return "\n".join(out), False


def update_diff(user: CustomUser, skill_id: Any) -> dict[str, Any]:
    """What an installed skill's update changes (MIP-2192), for the card shown before a pinned
    install moves: the unified diff of the text, the changed details, and every changelog in
    between. A change of the tool level from `read` to `act` is flagged (`toolLevelRaised`): the
    text may now propose changes. Two versions are read, in one query. Not installed: the same 404."""
    require_enabled()
    skill = get_readable(user.pk, skill_id)
    row = SkillInstall.objects.filter(user=user, skill=skill).first()
    if row is None:
        raise SkillNotFound("You have not installed this skill.")
    pinned, newest = row.version_no, skill.published_version_no
    out: dict[str, Any] = {
        "fromVersionNo": pinned,
        "toVersionNo": newest,
        "upToDate": pinned >= newest,
        "changes": [],
        "toolLevelRaised": False,
        "changelogs": [],
        "diff": "",
        "truncated": False,
        "needsConfirmation": False,
    }
    if pinned >= newest:
        return out
    readable = _readable_versions(skill, user.pk)
    versions = {v.version_no: v for v in readable.filter(version_no__in=[pinned, newest])}
    old, new = versions.get(pinned), versions.get(newest)
    if new is None:
        raise SkillNotFound("Version not found.")
    if old is not None:
        out["diff"], out["truncated"] = _unified(old.body_markdown, new.body_markdown)
        out["changes"] = [
            {"field": camel, "from": getattr(old, name), "to": getattr(new, name)}
            for name, camel in _DIFF_FIELDS
            if getattr(old, name) != getattr(new, name)
        ]
        out["toolLevelRaised"] = (
            old.tool_level == TOOL_LEVEL_READ and new.tool_level == TOOL_LEVEL_ACT
        )
    else:  # the pinned version is no longer readable: nothing to compare, so show the new text whole
        out["diff"], out["truncated"] = _unified("", new.body_markdown)
    out["changelogs"] = [
        {"versionNo": v.version_no, "changelog": v.changelog}
        for v in readable.filter(version_no__gt=pinned, version_no__lte=newest)
        .exclude(changelog="")
        .order_by("version_no")
        .only("version_no", "changelog")
    ]
    outside = (
        shared_as(skill) == VISIBILITY_PUBLIC
        and not skill.is_official
        and not is_owner(skill, user.pk)
        and not kept_from_team(skill, user.pk)
    )
    needs_outside, _, needs_copied = needed_confirmations(
        user.pk, skill, outside=outside, version_no=newest
    )
    out["needsConfirmation"] = needs_outside or needs_copied
    return out


# -- confirmation before a run (MIP-2192) --------------------------------------------------------


def needed_confirmations(
    user_id: Any, skill: Skill, *, outside: bool, version_no: int
) -> tuple[bool, bool, bool]:
    """`(outside, harmful, copied)`: what the person still has to confirm before this skill runs.
    ONE query.

    OUTSIDE: an outside author's skill (`outside`: public, not official, not theirs) is confirmed
    once per version. HARMFUL: a copy whose source an operator took down as harmful
    (`source_harmful_at`) asks everybody who runs it, until they confirm after that moment.
    COPIED (MIP-2646): a copy of an outside author's skill (`outside_source_at`) asks everybody who
    runs it: its owner once, anybody else once per version. Not asked on top of OUTSIDE."""
    harmful_at = skill.source_harmful_at
    asks_outside = outside and version_no > 0
    asks_copied = skill.outside_source_at is not None and not asks_outside
    if not asks_outside and not asks_copied and harmful_at is None:
        return False, False, False
    keys = Q()
    if asks_outside:
        keys |= Q(kind=CONFIRM_OUTSIDE, version_no=version_no)
    if asks_copied:
        keys |= Q(kind=CONFIRM_COPIED, version_no=_copied_key(user_id, skill, version_no))
    if harmful_at is not None:
        keys |= Q(kind=CONFIRM_HARMFUL, version_no=0, confirmed_at__gte=harmful_at)
    kinds = set(
        SkillRunConfirmation.objects.filter(user_id=user_id, skill=skill)
        .filter(keys)
        .values_list("kind", flat=True)
    )
    return (
        asks_outside and CONFIRM_OUTSIDE not in kinds,
        harmful_at is not None and CONFIRM_HARMFUL not in kinds,
        asks_copied and CONFIRM_COPIED not in kinds,
    )


def _copied_key(user_id: Any, skill: Skill, version_no: int) -> int:
    return 0 if is_owner(skill, user_id) else version_no


def confirm(
    user_id: Any,
    skill: Skill,
    version_no: int,
    *,
    outside: bool,
    harmful: bool,
    copied: bool = False,
) -> None:
    """Record what `needed_confirmations` asked for. Idempotent."""
    if outside and version_no > 0:
        SkillRunConfirmation.objects.get_or_create(
            user_id=user_id, skill=skill, kind=CONFIRM_OUTSIDE, version_no=version_no
        )
    if copied:
        SkillRunConfirmation.objects.get_or_create(
            user_id=user_id,
            skill=skill,
            kind=CONFIRM_COPIED,
            version_no=_copied_key(user_id, skill, version_no),
        )
    if harmful:
        SkillRunConfirmation.objects.update_or_create(
            user_id=user_id,
            skill=skill,
            kind=CONFIRM_HARMFUL,
            version_no=0,
            defaults={"confirmed_at": timezone.now()},
        )


def installed_version(user_id: Any, skill: Skill) -> int | None:
    return (
        SkillInstall.objects.filter(user_id=user_id, skill=skill)
        .values_list("version_no", flat=True)
        .first()
    )


def star(user: CustomUser, skill_id: Any) -> bool:
    """Star a skill the member can read. One per account; idempotent; at most 100 a day. The star
    is always a bookmark, and it moves the PUBLIC total only when the account is at least 3 days old
    with a verified email and is not the author's (`hub.star_counts`, MIP-2047)."""
    require_enabled()
    from origin.services.skills import hub  # noqa: PLC0415 - hub imports this module

    skill = get_readable(user.pk, skill_id)
    with transaction.atomic():
        # The account row is the lock that makes the daily count one decision.
        CustomUser.objects.select_for_update().filter(pk=user.pk).first()
        if SkillStar.objects.filter(user=user, skill=skill).exists():
            return False
        hub.require_star_room(user)
        counted = hub.star_counts(user, skill)
        try:
            with transaction.atomic():
                SkillStar.objects.create(user=user, skill=skill, counted=counted)
        except IntegrityError:  # a racing click made it first
            return False
        if counted:
            Skill.objects.filter(pk=skill.pk).update(star_count=F("star_count") + 1)
    return True


def unstar(user: CustomUser, skill_id: Any) -> None:
    require_enabled()
    with transaction.atomic():
        row = SkillStar.objects.filter(user=user, skill_id=skill_id).first()
        if row is None:
            return
        row.delete()
        if row.counted:
            Skill.objects.filter(pk=skill_id, star_count__gt=0).update(
                star_count=F("star_count") - 1
            )


def is_starred(user_id: Any, skill: Skill) -> bool:
    return SkillStar.objects.filter(user_id=user_id, skill=skill).exists()


# -- SKILL.md in and out --------------------------------------------------------------------------


def export_file(user_id: Any, skill_id: Any) -> tuple[str, str]:
    """`(slug, SKILL.md text)`. The owner gets the live draft. Everybody else, a co-editor too,
    gets the PUBLISHED version, so a co-editor of a private skill cannot copy it out (MIP-2190)."""
    require_enabled()
    skill = get_readable(user_id, skill_id)
    owner = is_owner(skill, user_id)
    if not owner and skill.visibility == VISIBILITY_PRIVATE:
        raise SkillForbidden(
            "Only the owner can export a private skill. Ask the owner to share it with the team, "
            "then export the published version."
        )
    version = None if owner else version_for(skill, user_id)
    if not owner and version is None:
        raise SkillForbidden(
            "Nothing is published yet, so only the owner can export it. Ask the owner to publish "
            "it first."
        )
    markdown = live_markdown(skill) if owner else version.body_markdown
    description = version.description if version else skill.description
    slug = (version.slug if version else "") or skill.slug
    return slug, text.build_skill_file(slug=slug, description=description, body_markdown=markdown)


def import_file(user: CustomUser, team_id: Any, content: str, *, source: str = "user") -> Skill:
    """A new private skill from a SKILL.md file: `name` is the slug, `description` the
    description, the rest the text. The title is the first heading, else the name."""
    require_enabled()
    parsed = _wrap(lambda: text.parse_skill_file(content))
    body = parsed["body"]
    title = ""
    for line in body.split("\n"):
        stripped = line.strip()
        if stripped.startswith("#"):
            title = stripped.lstrip("#").strip()
            break
        if stripped:
            break
    name = parsed["name"] or ""
    title = title or name.replace("-", " ").strip().capitalize() or "Imported skill"
    slug = name.strip().lower() if name else ""
    if slug:
        try:
            slug = text.clean_slug(slug)
        except text.SkillTextError:
            slug = text.slugify(slug)
        slug = _free_slug(team_id, user.pk, slug)
    return create(
        user,
        team_id,
        Fields(
            title=title[: text.TITLE_MAX],
            slug=slug or None,
            description=parsed["description"][: text.DESCRIPTION_MAX],
            body_markdown=body,
        ),
        source=source,
    )
