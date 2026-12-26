"""Team writes need a live team (MIP-3692).

Every route here is run twice: in a live team (`LiveTeamWriteTests`, where it works and changes
something) and in the same team soft-deleted (`DeletedTeamWriteTests`, where it is refused and
changes nothing). Both runs share one body, so a fixture that stops working fails the live run.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import override_settings

from origin.models.chat.unified_models import Activity
from origin.models.common.inbox_models import InboxItems
from origin.models.common.mention_group_models import (
    MentionGroupMaster,
    MentionGroupMembers,
)
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.common_note_models import (
    NoteFolderPermission,
    NoteFolderTag,
    NoteFolderTagLink,
    NotePermissionMaster,
    NoteTag,
    NoteTagLink,
)
from origin.models.note.note_template_models import NoteTemplate
from origin.models.note.personal_note_models import (
    PersonalNoteFolder,
    PersonalNoteMaster,
)
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.skills.skill_models import Skill, SkillTag
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.models.task.task_question_models import TaskQuestion
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.note_role import ROLE_EDITOR, ROLE_OWNER

User = get_user_model()

MENTION = "/api/v3/activities/surface/"
COMMENT = "/api/v3/activities/surface-comment/"


class _Scenarios:
    """`self.user2` is a plain member of `self.team`, which `self.user` owns."""

    deleted: bool

    def setUp(self):
        super().setUp()
        self.newcomer = User.objects.create_user(
            username="newcomer", email="newcomer@example.com", password="pw-123456"
        )

    # ── helpers ────────────────────────────────────────────────────────

    def check(self, method, url, data=None, *, user=None, ok, refused, state):
        """Run one request; in a deleted team it answers `refused` and `state()` is unchanged."""
        self.authenticate(user or self.user2)
        if self.deleted:
            TeamMaster.objects.filter(pk=self.team.pk).update(is_deleted=True)
        before = state()
        kwargs = {} if method == "get" else {"format": "json"}
        res = getattr(self.client, method)(url, data, **kwargs)
        if self.deleted:
            self.assertEqual(res.status_code, refused, res.content)
            self.assertEqual(state(), before)
        else:
            self.assertEqual(res.status_code, ok, res.content)
            if method != "get":
                self.assertNotEqual(state(), before)

    @property
    def team_id(self):
        return str(self.team.team_id)

    def _project(self, **over):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="P",
            code="PRJ",
            owner=self.user,
            project_system_user=self.user,
            **over,
        )
        for person in (self.user, self.user2):
            ProjectMembers.objects.create(team=self.team, project=project, attendee=person)
        return project

    def _task(self):
        return TaskMaster.objects.create(
            team=self.team,
            project=self._project(),
            reporter=self.user,
            assignee=self.user2,
            title="Decide",
            status="WIP",
        )

    def _question(self):
        task = self._task()
        TaskComments.objects.create(task=task, sender=self.user, comment_id=1, comment_body=[])
        TaskQuestion.objects.create(
            team=self.team,
            task=task,
            comment_id=1,
            asked_by=self.user,
            decider=self.user2,
            question="Ship?",
            options=["Yes", "No"],
        )
        return task

    def _note(self):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user2, title="Plan", body=[]
        )
        for person, role in ((self.user2, ROLE_OWNER), (self.user, ROLE_EDITOR)):
            NotePermissionMaster.objects.create(
                team=self.team, user=person, note_type=1, note_id=note.note_id, role_id=role
            )
        return note

    def _folder(self, name="Docs", parent=None):
        folder = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.user2,
            name=name,
            scope=PersonalNoteFolder.SCOPE_TEAM,
            visibility=None if parent else "private",
            parent_folder_id=parent.folder_id if parent else None,
        )
        NoteFolderPermission.objects.create(
            team=self.team, folder=folder, user=self.user2, role_id=ROLE_OWNER
        )
        return folder

    def _note_body(self, note, key, **extra):
        return {
            "surface_type": 6,
            "team_id": self.team_id,
            "entity_key": key,
            "meta": {"noteId": note.note_id, "noteType": 1, "firstLineContent": "words"},
            **extra,
        }

    # ── task questions ─────────────────────────────────────────────────

    @override_settings(AGENT_QUESTIONS=True)
    def test_answer_a_question(self):
        task = self._question()
        self.check(
            "post",
            "/api/v2/task/questions/answer/",
            {"team_id": self.team_id, "task_id": task.task_id, "comment_id": 1, "choice": "Yes"},
            ok=200,
            refused=404,
            state=lambda: TaskComments.objects.filter(task=task).count(),
        )

    @override_settings(AGENT_QUESTIONS=True)
    def test_read_the_questions_of_a_task(self):
        task = self._question()
        self.check(
            "get",
            f"/api/v2/task/questions/by-task/?team_id={self.team_id}&task_id={task.task_id}",
            ok=200,
            refused=404,
            state=lambda: None,
        )

    # ── activity surfaces ──────────────────────────────────────────────

    def test_file_a_mention(self):
        note = self._note()
        self.check(
            "post",
            MENTION,
            self._note_body(
                note, f"note:1:{note.note_id}", newly_mentioned_user_ids=[str(self.user.id)]
            ),
            ok=201,
            refused=403,
            state=lambda: Activity.objects.count(),
        )

    def test_file_a_comment(self):
        note = self._note()
        self.check(
            "post",
            COMMENT,
            self._note_body(note, "comment-participant:c1"),
            ok=201,
            refused=403,
            state=lambda: Activity.objects.count(),
        )

    def test_clear_a_deleted_comment(self):
        note = self._note()
        self.authenticate(self.user2)
        res = self.client.post(
            COMMENT, self._note_body(note, "comment-participant:c1"), format="json"
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.check(
            "delete",
            COMMENT,
            {
                "surface_type": 6,
                "team_id": self.team_id,
                "meta": {"noteId": note.note_id, "noteType": 1},
                "comment_ids": ["c1"],
            },
            ok=204,
            refused=403,
            state=lambda: Activity.objects.count(),
        )

    # ── note tags ──────────────────────────────────────────────────────

    def _note_tag(self):
        return NoteTag.objects.create(team=self.team, name="Mine", created_by=self.user2)

    def _tag_names(self):
        return sorted(NoteTag.objects.values_list("name", flat=True))

    def test_create_a_note_tag(self):
        self.check(
            "post",
            "/api/v2/note/tag/",
            {"team_id": self.team_id, "name": "New"},
            ok=201,
            refused=403,
            state=self._tag_names,
        )

    def test_rename_a_note_tag(self):
        tag = self._note_tag()
        self.check(
            "put",
            "/api/v2/note/tag/",
            {"team_id": self.team_id, "tag_id": tag.tag_id, "name": "Renamed"},
            ok=200,
            refused=404,
            state=self._tag_names,
        )

    def test_delete_a_note_tag(self):
        tag = self._note_tag()
        self.check(
            "delete",
            f"/api/v2/note/tag/?team_id={self.team_id}&tag_id={tag.tag_id}",
            ok=200,
            refused=404,
            state=self._tag_names,
        )

    def test_tag_a_note(self):
        note, tag = self._note(), self._note_tag()
        self.check(
            "put",
            "/api/v2/note/tag/link/",
            {"note_type": 1, "note_id": note.note_id, "tag_ids": [tag.tag_id]},
            ok=200,
            refused=403,
            state=lambda: NoteTagLink.objects.count(),
        )

    # ── folder tags ────────────────────────────────────────────────────

    def _folder_tag(self):
        return NoteFolderTag.objects.create(team=self.team, name="Mine", created_by=self.user2)

    def _folder_tag_names(self):
        return sorted(NoteFolderTag.objects.values_list("name", flat=True))

    def test_create_a_folder_tag(self):
        self.check(
            "post",
            "/api/v2/note/team/tag/",
            {"team_id": self.team_id, "name": "New"},
            ok=201,
            refused=403,
            state=self._folder_tag_names,
        )

    def test_rename_a_folder_tag(self):
        tag = self._folder_tag()
        self.check(
            "put",
            "/api/v2/note/team/tag/",
            {"team_id": self.team_id, "tag_id": tag.tag_id, "name": "Renamed"},
            ok=200,
            refused=404,
            state=self._folder_tag_names,
        )

    def test_delete_a_folder_tag(self):
        tag = self._folder_tag()
        self.check(
            "delete",
            f"/api/v2/note/team/tag/?team_id={self.team_id}&tag_id={tag.tag_id}",
            ok=200,
            refused=404,
            state=self._folder_tag_names,
        )

    def test_tag_a_folder(self):
        folder, tag = self._folder(), self._folder_tag()
        self.check(
            "put",
            "/api/v2/note/team/folder/tag/",
            {"team_id": self.team_id, "folder_id": folder.folder_id, "tag_ids": [tag.tag_id]},
            ok=200,
            refused=403,
            state=lambda: NoteFolderTagLink.objects.count(),
        )

    # ── note templates ─────────────────────────────────────────────────

    def _template(self):
        return NoteTemplate.objects.create(
            team=self.team, created_by=self.user2, name="Mine", body=[]
        )

    def _template_names(self):
        return sorted(NoteTemplate.objects.values_list("name", flat=True))

    def test_create_a_template(self):
        self.check(
            "post",
            "/api/v2/note/template/",
            {"team_id": self.team_id, "name": "New", "body": []},
            ok=201,
            refused=404,
            state=self._template_names,
        )

    def test_change_a_template(self):
        t = self._template()
        self.check(
            "put",
            "/api/v2/note/template/",
            {"team_id": self.team_id, "template_id": t.template_id, "name": "Renamed"},
            ok=200,
            refused=404,
            state=self._template_names,
        )

    def test_delete_a_template(self):
        t = self._template()
        self.check(
            "delete",
            f"/api/v2/note/template/?team_id={self.team_id}&template_id={t.template_id}",
            ok=204,
            refused=404,
            state=self._template_names,
        )

    # ── mention groups ─────────────────────────────────────────────────

    def _group(self):
        group = MentionGroupMaster.objects.create(
            team=self.team, group_name="mine", created_by=self.user2
        )
        MentionGroupMembers.objects.create(group=group, user=self.user2)
        return group

    def _groups(self):
        return (
            list(MentionGroupMaster.objects.values_list("group_name", "is_deleted")),
            MentionGroupMembers.objects.count(),
        )

    def test_create_a_mention_group(self):
        self.check(
            "post",
            "/api/v2/mention-group/",
            {"team_id": self.team_id, "group_name": "new-group"},
            ok=201,
            refused=404,
            state=self._groups,
        )

    def test_rename_a_mention_group(self):
        group = self._group()
        self.check(
            "put",
            "/api/v2/mention-group/",
            {"group_id": group.group_id, "group_name": "renamed"},
            ok=200,
            refused=404,
            state=self._groups,
        )

    def test_delete_a_mention_group(self):
        group = self._group()
        self.check(
            "delete",
            f"/api/v2/mention-group/?group_id={group.group_id}",
            ok=200,
            refused=404,
            state=self._groups,
        )

    def test_add_to_a_mention_group(self):
        group = self._group()
        self.check(
            "post",
            "/api/v2/mention-group/members/",
            {"group_id": group.group_id, "user_ids": [str(self.user.id)]},
            ok=201,
            refused=404,
            state=self._groups,
        )

    # ── inbox ──────────────────────────────────────────────────────────

    def _items(self):
        return InboxItems.objects.count()

    def test_send_a_notice(self):
        self.check(
            "post",
            "/api/v2/inbox/",
            {
                "team_id": self.team_id,
                "item_type": 0,
                "receiver_id": str(self.user.id),
                "item_body": "hello",
            },
            ok=201,
            refused=404,
            state=self._items,
        )

    def test_ask_to_join_a_project(self):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Open",
            code="OPN",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        self.check(
            "post",
            "/api/v2/inbox/joinProjectRequest/",
            {
                "team_id": self.team_id,
                "item_body": "may I?",
                "item_optionals": {"project_id": project.project_id},
            },
            ok=201,
            refused=404,
            state=self._items,
        )

    def test_ask_for_a_note(self):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="Closed door", body=[]
        )
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user, note_type=1, note_id=note.note_id, role_id=ROLE_OWNER
        )
        self.check(
            "post",
            "/api/v2/inbox/noteAccessRequest/",
            {"team_id": self.team_id, "note_type": 1, "note_id": note.note_id},
            ok=201,
            refused=404,
            state=self._items,
        )

    # ── people ─────────────────────────────────────────────────────────

    def test_add_a_person_to_the_team(self):
        self.check(
            "post",
            "/api/v2/team/join/",
            {"team_id": self.team_id, "attendee_id": str(self.newcomer.id)},
            user=self.user,
            ok=201,
            refused=404,
            state=lambda: TeamMembers.objects.filter(attendee=self.newcomer).count(),
        )

    def test_the_owner_adds_nobody_to_a_project_of_the_team(self):
        project = self._project()
        TeamMembers.objects.create(team=self.team, attendee=self.newcomer)
        self.check(
            "post",
            "/api/v2/project/join/",
            {
                "team_id": self.team_id,
                "project_id": project.project_id,
                "attendee_id": str(self.newcomer.id),
            },
            user=self.user,
            ok=201,
            refused=404,
            state=lambda: ProjectMembers.objects.filter(project=project).count(),
        )

    def test_join_a_public_project(self):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Open",
            code="OPN",
            owner=self.user,
            project_system_user=self.user,
        )
        self.check(
            "post",
            "/api/v2/project/join/",
            {
                "team_id": self.team_id,
                "project_id": project.project_id,
                "attendee_id": str(self.user2.id),
            },
            ok=201,
            refused=404,
            state=lambda: ProjectMembers.objects.filter(project=project).count(),
        )

    # ── team folders ───────────────────────────────────────────────────

    def _folders(self):
        return (
            sorted(PersonalNoteFolder.objects.values_list("name", flat=True)),
            NoteFolderPermission.objects.count(),
        )

    def _folder_body(self, **extra):
        return {"team_id": self.team_id, "user_id": str(self.user2.id), **extra}

    def test_create_a_folder(self):
        self.check(
            "post",
            "/api/v2/note/team/folder/",
            self._folder_body(name="New", visibility="private"),
            ok=201,
            refused=403,
            state=self._folders,
        )

    def test_create_a_subfolder(self):
        parent = self._folder()
        self.check(
            "post",
            "/api/v2/note/team/folder/",
            self._folder_body(name="Inner", parent_folder_id=parent.folder_id),
            ok=201,
            refused=403,
            state=self._folders,
        )

    def test_rename_a_folder(self):
        folder = self._folder()
        self.check(
            "put",
            "/api/v2/note/team/folder/",
            self._folder_body(folder_id=folder.folder_id, name="Renamed"),
            ok=200,
            refused=404,
            state=self._folders,
        )

    def test_delete_a_folder(self):
        folder = self._folder()
        self.check(
            "delete",
            f"/api/v2/note/team/folder/?team_id={self.team_id}&user_id={self.user2.id}"
            f"&folder_id={folder.folder_id}",
            ok=200,
            refused=404,
            state=self._folders,
        )

    def test_add_a_folder_member(self):
        folder = self._folder()
        self.check(
            "post",
            "/api/v2/note/team/folder/member/",
            {
                "team_id": self.team_id,
                "folder_id": folder.folder_id,
                "user_ids": [str(self.user.id)],
            },
            ok=200,
            refused=404,
            state=self._folders,
        )

    def test_remove_a_folder_member(self):
        folder = self._folder()
        NoteFolderPermission.objects.create(
            team=self.team, folder=folder, user=self.user, role_id=ROLE_EDITOR
        )
        self.check(
            "delete",
            f"/api/v2/note/team/folder/member/?team_id={self.team_id}"
            f"&folder_id={folder.folder_id}&target_user_id={self.user.id}",
            ok=200,
            refused=404,
            state=self._folders,
        )


class _SkillScenarios:
    def _skill_data(self, **over):
        return {
            "team_id": self.team_id,
            "title": "Weekly update",
            "slug": "weekly-update",
            "description": "Write the weekly update.",
            "tags": [],
            "bodyMarkdown": "# Steps\n1. Read the tasks.",
            **over,
        }

    def _make_skill(self):
        self.authenticate(self.user2)
        res = self.client.post("/api/v2/skills/", self._skill_data(), format="json")
        self.assertEqual(res.status_code, 201, res.content)
        return res.data["skill"]["id"]

    def test_create_a_skill(self):
        self.check(
            "post",
            "/api/v2/skills/",
            self._skill_data(),
            ok=201,
            refused=404,
            state=lambda: Skill.objects.count(),
        )

    def test_change_a_skill(self):
        skill_id = self._make_skill()
        self.check(
            "patch",
            f"/api/v2/skills/{skill_id}/",
            {"title": "Renamed"},
            ok=200,
            refused=403,
            state=lambda: list(Skill.objects.values_list("title", flat=True)),
        )

    def test_rename_a_skill_tag(self):
        tag = SkillTag.objects.create(team=self.team, owner=self.user2, name="mine")
        self.check(
            "patch",
            f"/api/v2/skills/tags/{tag.tag_id}/",
            {"name": "renamed"},
            ok=200,
            refused=404,
            state=lambda: list(SkillTag.objects.values_list("name", flat=True)),
        )


@override_settings(GENOS_SKILLS=True)
class LiveTeamWriteTests(_Scenarios, _SkillScenarios, BaseAPITestCase):
    deleted = False


@override_settings(GENOS_SKILLS=True)
class DeletedTeamWriteTests(_Scenarios, _SkillScenarios, BaseAPITestCase):
    deleted = True
