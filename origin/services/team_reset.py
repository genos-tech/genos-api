"""Empty a TEST team, keeping the team and its people (MIP-2699).

For the operator command `reset_test_team`: a scripted test run needs the same team to start
empty again. Only a team whose every person is marked internal (`CustomUser.is_internal`,
MIP-2653) may be reset.

What goes, each through the service the product deletes it with: skills, projects (with their
tasks, milestones, sprints and task notes), chat, personal and team notes, note folders, to-dos
and their categories, group chats other than the default ones, the members' own messages in the
chats that stay (left as tombstones, as the product's own delete leaves them), schedules other
than the ones a new member is offered, AI conversations, mention groups and project labels.

What stays: the team, its members and accounts, plan and billing rows, the default chats, the
audit trail, the spend ledgers, and everything that belongs to an account rather than the team
(remembered activity, API keys, connected apps).
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Q

from origin.models.chat.auto_join_models import ChannelAutoJoin
from origin.models.chat.todo_models import ToDoCategory, ToDoGroup, ToDoItem
from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.models.common.mention_group_models import MentionGroupMaster
from origin.models.common.sample_data_models import SampleDataMarker
from origin.models.common.schedule_models import MemberSchedule
from origin.models.common.team_models import ExternalGrant, TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.project.prj_models import ProjectLabel, ProjectMaster, ProjectMembers
from origin.models.skills.skill_models import (
    VISIBILITY_PUBLIC,
    Skill,
    SkillInstall,
    SkillStar,
)

logger = logging.getLogger(__name__)


class ResetRefused(Exception):
    pass


def refusal(team_id) -> str | None:
    """Why this team may not be reset, or None. Ids and counts only."""
    team = TeamMaster.objects.filter(team_id=team_id).first()
    if team is None:
        return "no such team"
    if team.is_deleted:
        return "the team is closed"
    if team.is_demo:
        return "a demo team has its own teardown"
    # The official catalog's team has a system owner and no people: never a test team.
    if team.owner is not None and team.owner.is_system_user:
        return "the team belongs to the system"
    people = _people(team)
    outside = CustomUser.objects.filter(id__in=people, is_system_user=False).filter(
        Q(is_internal=False) | Q(is_demo=True)
    )
    if outside.exists():
        return f"{outside.count()} person(s) tied to the team are not internal test accounts"
    if (
        ExternalGrant.objects.filter(Q(owner_team=team) | Q(guest_team=team)).exists()
        or Channel.objects.filter(team=team, is_external=True).exists()
    ):
        return "the team shares with, or is shared to by, another team"
    if _skills_reach_outside(team, people):
        return "a skill of the team is official, public or used outside it"
    return None


def _people(team) -> set:
    """Everyone with any tie to the team, ended ties included: their content is in it."""
    people = {team.owner_id}
    for rows, field in (
        (TeamMembers.objects.filter(team=team), "attendee_id"),
        (ProjectMembers.objects.filter(Q(team=team) | Q(project__team=team)), "attendee_id"),
        (ProjectMaster.objects.filter(team=team), "owner_id"),
        (ChannelMember.objects.filter(channel__team=team), "user_id"),
        (Message._base_manager.filter(channel__team=team), "sender_id"),
        (PersonalNoteMaster.objects.filter(team=team), "owner_id"),
        (ChatNoteMaster.objects.filter(team=team), "owner_id"),
        (PersonalNoteFolder.objects.filter(team=team), "owner_id"),
        (ToDoGroup.objects.filter(team=team), "user_id"),
        (Skill.objects.filter(team=team), "owner_id"),
    ):
        people |= set(rows.values_list(field, flat=True).distinct())
    people.discard(None)
    return people


def _skills_reach_outside(team, people) -> bool:
    """Deleting a skill takes other people's installs and stars with it."""
    skills = Skill.objects.filter(team=team)
    if skills.filter(Q(is_official=True) | Q(visibility=VISIBILITY_PUBLIC)).exists():
        return True
    if Skill.objects.filter(forked_from__team=team).exclude(team=team).exists():
        return True
    return any(
        model.objects.filter(skill__team=team).exclude(user_id__in=people).exists()
        for model in (SkillInstall, SkillStar)
    )


def _projects(team):
    return ProjectMaster.objects.filter(team=team)


def _group_chats(team):
    default = ChannelAutoJoin.objects.filter(team=team).values("channel_id")
    return Channel.objects.filter(team=team, kind=ChannelKind.GM, is_deleted=False).exclude(
        id__in=default
    )


def _schedules(team):
    from origin.services.schedule_defaults import SUGGESTED, _same

    return [
        s
        for s in MemberSchedule.objects.filter(team=team)
        if not any(_same(suggestion, s) for suggestion in SUGGESTED)
    ]


def survey(team_id) -> dict[str, int]:
    """What a reset would remove, as counts."""
    from origin.search_engine.models import AgentRun

    team = TeamMaster.objects.get(team_id=team_id)
    return {
        "skills": Skill.objects.filter(team=team).count(),
        "projects": _projects(team).count(),
        "chat notes": ChatNoteMaster.objects.filter(team=team).count(),
        "personal and team notes": PersonalNoteMaster.objects.filter(team=team).count(),
        "note folders": PersonalNoteFolder.objects.filter(team=team)
        .exclude(scope=PersonalNoteFolder.SCOPE_SKILL)
        .count(),
        "to-dos": ToDoItem.objects.filter(group__team=team).count(),
        "to-do categories": ToDoCategory.objects.filter(team=team).count(),
        "group chats": _group_chats(team).count(),
        "schedules": len(_schedules(team)),
        "AI runs": AgentRun.objects.filter(team_id=str(team.team_id)).count(),
        "mention groups": MentionGroupMaster.objects.filter(team=team, is_deleted=False).count(),
        "project labels": ProjectLabel.objects.filter(team=team).count(),
    }


def _steps(team):
    """(kind, delete-one callables) in an order where nothing blocks a later delete."""
    from origin.search_engine.agent_views import _delete_agent_conversations
    from origin.services.channel_delete import HARD, delete_group_chat
    from origin.services.force_delete import force_delete_my_messages
    from origin.services.note_delete import (
        delete_note,
        delete_personal_folder,
        delete_team_folder,
    )
    from origin.services.project_delete import delete_project
    from origin.services.skills.service import _delete_skill_and_note
    from origin.services.todo_items import delete_item

    tid = team.team_id
    # A skill's body note refuses a plain note delete, so skills go first.
    for skill in Skill.objects.filter(team=team):
        yield "skills", lambda s=skill: _delete_skill_and_note(s)
    for project in _projects(team):
        yield "projects", lambda p=project: delete_project(p)
    # Chat notes before their chats: a hard chat delete only detaches them.
    for family, model, kind in (
        ("chat", ChatNoteMaster, "chat notes"),
        ("personal", PersonalNoteMaster, "personal and team notes"),
    ):
        for note_id in model.objects.filter(team=team).values_list("note_id", flat=True):
            # Every note goes, so a parent may fall before its sub-notes.
            yield (
                kind,
                lambda f=family, n=note_id: delete_note(
                    team_id=tid, family=f, note_id=n, move_sub_notes_up=True
                ),
            )
    # Team folders deepest first (a child's id is not always larger, so walk the tree), then the
    # top My Notes folders, which take their own subtrees.
    team_folders = {
        f.folder_id: f
        for f in PersonalNoteFolder.objects.filter(team=team, scope=PersonalNoteFolder.SCOPE_TEAM)
    }

    def depth(folder) -> int:
        seen = set()
        while folder.parent_folder_id in team_folders and folder.folder_id not in seen:
            seen.add(folder.folder_id)
            folder = team_folders[folder.parent_folder_id]
        return len(seen)

    for folder in sorted(team_folders.values(), key=depth, reverse=True):
        yield (
            "note folders",
            lambda f=folder: delete_team_folder(team_id=tid, user_id=f.owner_id, folder=f),
        )
    for folder in PersonalNoteFolder.objects.filter(
        team=team, scope=PersonalNoteFolder.SCOPE_PERSONAL, parent_folder_id__isnull=True
    ):
        yield (
            "note folders",
            lambda f=folder: delete_personal_folder(
                team_id=tid, owner_id=f.owner_id, folder_id=f.folder_id
            ),
        )
    for item in ToDoItem.objects.select_related("group").filter(
        group__team=team, parent_item__isnull=True
    ):
        yield "to-dos", lambda i=item: delete_item(i)
    yield "to-do categories", lambda: ToDoCategory.objects.filter(team=team).delete()
    for channel in _group_chats(team):
        yield "group chats", lambda c=channel: delete_group_chat(c, mode=HARD)

    def blank(channel, user):
        left = None
        while True:
            now = force_delete_my_messages(channel, actor=user).remaining
            if not now:
                return
            if left is not None and now >= left:
                raise RuntimeError("messages stay")
            left = now

    # What stays (the default chats and direct messages): each person blanks their own messages.
    for channel in Channel.objects.filter(
        team=team, is_deleted=False, project__isnull=True
    ).exclude(id__in=_group_chats(team).values("id")):
        senders = channel.messages.values_list("sender_id", flat=True).distinct()
        for user in CustomUser.objects.filter(id__in=senders, is_system_user=False):
            yield "messages", lambda c=channel, u=user: blank(c, u)
    for schedule in _schedules(team):
        yield "schedules", lambda s=schedule: s.delete()
    member_ids = set(TeamMembers.objects.filter(team=team).values_list("attendee_id", flat=True))
    for user_id in member_ids | {team.owner_id}:
        # Refuses while a run is in flight: reported as a failure, run the command again.
        yield (
            "AI conversations",
            lambda u=user_id: _delete_agent_conversations(user_id=str(u), team_id=str(tid)),
        )
    for group in MentionGroupMaster.objects.filter(team=team, is_deleted=False):

        def soft_delete(g=group):
            g.is_deleted = True
            g.save(update_fields=["is_deleted", "ts_updated_at"])

        yield "mention groups", soft_delete
    yield "project labels", lambda: ProjectLabel.objects.filter(team=team).delete()
    # The sample-data markers name rows that are gone now.
    yield "sample data markers", lambda: SampleDataMarker.objects.filter(team_id=tid).delete()


def seed_problem(name, tags) -> str | None:
    """Why `seed_project` could not take these, or None. Asked before the reset deletes."""
    from origin.services.project_catalog import TAG_NAME_MAX
    from origin.services.project_manage import NAME_MAX

    if name is None:
        return "--tag needs --project" if tags else None
    if not 0 < len(name.strip()) <= NAME_MAX:
        return f"--project must be 1 to {NAME_MAX} characters"
    if any(not 0 < len(tag) <= TAG_NAME_MAX for tag in tags):
        return f"--tag must be 1 to {TAG_NAME_MAX} characters"
    if len({tag.lower() for tag in tags}) != len(tags):
        return "--tag was given twice"
    return None


def seed_project(team_id, name: str, tags):
    """The one empty project a test run starts from, owned by the team's owner."""
    from origin.services.project_catalog import add_project_tag
    from origin.services.project_manage import create_project

    team = TeamMaster.objects.get(team_id=team_id)
    with transaction.atomic():
        project = create_project(team=team, owner=team.owner, name=name)
        for tag in tags:
            add_project_tag(project, tag)
    return project


def reset(team_id) -> dict[str, int]:
    """Empty the team. Returns how many deletes of each kind failed (empty when all went).

    Refuses again here, so no caller can skip the check. One object's failure never stops the
    rest, and running it again is safe.
    """
    from origin.services.note_delete import DeleteRefused

    reason = refusal(team_id)
    if reason:
        raise ResetRefused(reason)
    team = TeamMaster.objects.get(team_id=team_id)
    failed: dict[str, int] = {}
    for kind, delete_one in _steps(team):
        try:
            with transaction.atomic():
                delete_one()
        except DeleteRefused as refused:
            if refused.status != 404:  # already gone is what we wanted
                failed[kind] = failed.get(kind, 0) + 1
        except Exception as exc:  # noqa: BLE001
            # The type only: a database message can quote what somebody wrote.
            logger.warning("test team reset: a %s delete failed (%s)", kind, type(exc).__name__)
            failed[kind] = failed.get(kind, 0) + 1
    return failed
