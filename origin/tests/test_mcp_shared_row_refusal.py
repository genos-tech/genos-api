"""Writes that name a milestone, sprint, project or note of another team's shared project say why
they are refused (MIP-4317), and the archive answer is given only to who can read the work
(MIP-4316).

Team A shares a project with team B; `b_viewer` is admitted and `b_editor` is not.
"""

from datetime import date
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneFolder, MilestoneMaster
from origin.models.task.sprint_models import Sprint
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.agent.tools.delete_project import DELETE_PROJECT
from origin.services import html_note_limits
from origin.services.archive import ARCHIVED_MESSAGE
from origin.views.utils.note_role import NOTE_TYPE_TASK, ROLE_VIEWER

from .test_mcp_shared_write_refusal import READ_ONLY, _settings, _Writes

OPEN_IN_APP = "open it in the Genos app"
NOBODY = 987654321


@_settings()
@override_settings(HTML_NOTES=True)
class _Rows(_Writes):
    def setUp(self):
        super().setUp()
        # HTML notes are a paid feature, and a free member is told so before anything is looked up.
        paid = mock.patch.object(html_note_limits, "tier_of", return_value="core")
        paid.start()
        self.addCleanup(paid.stop)
        self.folder = MilestoneFolder.objects.create(
            team=self.team_a, project=self.project, name="Phase one"
        )
        self.milestone = MilestoneMaster.objects.create(
            team=self.team_a, project=self.project, title="Pilot", reporter=self.a_owner
        )
        self.sprint = Sprint.objects.create(
            team=self.team_a,
            project=self.project,
            name="Week 1",
            start_date=date(2027, 1, 4),
            end_date=date(2027, 1, 10),
            sequence_number=1,
        )

    def member_writes(self):
        """Writes the app leaves to anyone on the project."""
        pid = self.project.project_id
        mid = self.milestone.milestone_id
        note = self.loose.note_id
        return (
            ("manage_milestone", {"action": "create", "project_id": pid, "title": "New"}),
            ("manage_milestone", {"action": "update", "milestone_id": mid, "title": "Renamed"}),
            (
                "manage_milestone",
                {"action": "create_folder", "project_id": pid, "folder_name": "Two"},
            ),
            (
                "manage_milestone",
                {
                    "action": "rename_folder",
                    "milestone_folder_id": self.folder.folder_id,
                    "folder_name": "Two",
                },
            ),
            ("delete_milestone", {"milestone_id": mid}),
            (
                "manage_sprint",
                {"action": "update", "sprint_id": self.sprint.sprint_id, "name": "Week 2"},
            ),
            ("delete_sprint", {"sprint_id": self.sprint.sprint_id}),
            ("add_project_tag", {"project_id": pid, "tag_name": "pumps"}),
            ("create_note", {"note_type": "task", "project_id": pid, "title": "New"}),
            (
                "save_html_note",
                {
                    "note_type": "task",
                    "project_id": pid,
                    "html": "<!doctype html><title>Page</title><p>Hi</p>",
                },
            ),
            ("update_note", {"note_type": "task", "note_id": note, "title": "Renamed"}),
            ("delete_note", {"note_type": "task", "note_id": note}),
            (
                "comment_on_note",
                {"note_type": "task", "note_id": note, "anchor_text": "a", "text": "Hello"},
            ),
        )

    def assert_rows_untouched(self):
        for row, field, was in (
            (self.milestone, "title", "Pilot"),
            (self.sprint, "name", "Week 1"),
            (self.folder, "name", "Phase one"),
            (self.loose, "title", "Project plan"),
        ):
            row.refresh_from_db()
            self.assertEqual(getattr(row, field), was)
        self.assertFalse(self.milestone.is_deleted)
        self.assertFalse(self.sprint.is_deleted)
        self.assertEqual(MilestoneMaster.objects.filter(project=self.project).count(), 1)
        self.assertEqual(TaskNoteMaster.objects.filter(project=self.project).count(), 4)


@_settings()
class ReadableSharedRowTests(_Rows):
    def test_a_write_the_app_allows_says_to_open_it_there(self):
        for name, arguments in self.member_writes():
            with self.subTest(tool=name, arguments=arguments):
                words = self.said(name, arguments)
                self.assertIn(READ_ONLY, words)
                self.assertIn(OPEN_IN_APP, words)
        self.assert_rows_untouched()

    def test_what_the_app_keeps_for_the_owner_or_an_editor_is_not_sent_there(self):
        pid = self.project.project_id
        other = str(self.a_owner.id)
        for name, arguments in (
            ("manage_project", {"action": "update", "project_id": pid, "name": "X"}),
            ("manage_project_labels", {"action": "assign", "project_id": pid, "label_ids": [1]}),
            (
                "manage_project_members",
                {"action": "set_role", "project_id": pid, "user_id": other, "role": "viewer"},
            ),
            ("manage_project_members", {"action": "remove", "project_id": pid, "user_id": other}),
        ):
            with self.subTest(tool=name, arguments=arguments):
                words = self.said(name, arguments)
                self.assertIn(READ_ONLY, words)
                self.assertIn("owner or an editor", words)
                self.assertNotIn(OPEN_IN_APP, words)

    def test_an_editor_of_the_shared_project_is_sent_to_the_app(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.b_viewer).update(
            member_role="editor"
        )
        words = self.said(
            "manage_project",
            {"action": "update", "project_id": self.project.project_id, "name": "X"},
        )
        self.assertIn(OPEN_IN_APP, words)

    def test_adding_people_says_who_can(self):
        words = self.said(
            "manage_project_members",
            {
                "action": "add",
                "project_id": self.project.project_id,
                "user_id": str(self.b_editor.id),
            },
        )
        self.assertIn("team that owns the project", words)
        self.assertNotIn(OPEN_IN_APP, words)

    def test_starring_is_offered_in_the_app(self):
        words = self.said("favorite_note", {"note_type": "task", "note_id": self.loose.note_id})
        self.assertIn("You can star it in the Genos app", words)
        self.assertNotIn("edit it either", words)

    def test_sharing_a_note_is_the_owners(self):
        words = self.said(
            "manage_note_sharing",
            {
                "action": "share",
                "note_type": "task",
                "note_id": self.loose.note_id,
                "user_id": str(self.b_editor.id),
                "role": "viewer",
            },
        )
        self.assertIn("only the note's owner can change who it is shared with", words)
        self.assertNotIn(OPEN_IN_APP, words)

    def test_who_only_views_a_note_may_still_comment_in_the_app(self):
        NotePermissionMaster.objects.create(
            team=self.team_a,
            user=self.b_viewer,
            note_id=self.loose.note_id,
            note_type=NOTE_TYPE_TASK,
            role_id=ROLE_VIEWER,
        )
        words = self.said(
            "comment_on_note",
            {"note_type": "task", "note_id": self.loose.note_id, "anchor_text": "a", "text": "Hi"},
        )
        self.assertIn(OPEN_IN_APP, words)
        words = self.said(
            "update_note", {"note_type": "task", "note_id": self.loose.note_id, "title": "X"}
        )
        self.assertIn("does not let you edit it either", words)

    def test_leaving_is_not_kept_for_an_editor(self):
        words = self.said(
            "manage_project_members",
            {
                "action": "remove",
                "project_id": self.project.project_id,
                "user_id": str(self.b_viewer.id),
            },
        )
        self.assertIn(OPEN_IN_APP, words)

    def test_an_archive_is_not_the_reason_members_cannot_be_changed_here(self):
        ProjectMaster.objects.filter(project_id=self.project.project_id).update(
            archived_at=timezone.now()
        )
        words = self.said(
            "manage_project_members",
            {
                "action": "set_role",
                "project_id": self.project.project_id,
                "user_id": str(self.a_owner.id),
                "role": "viewer",
            },
        )
        self.assertIn("belongs to another team", words)
        self.assertNotIn("archived", words)

    def test_a_task_note_on_a_task_the_caller_cannot_read_says_nothing_about_it(self):
        own = ProjectMaster.objects.create(
            team=self.team_b, project_name="Own work", owner=self.b_viewer
        )
        ProjectMembers.objects.create(team=self.team_b, project=own, attendee=self.b_viewer)
        hidden = ProjectMaster.objects.create(
            team=self.team_a, project_name="Elsewhere", owner=self.a_owner, is_private=True
        )
        task = TaskMaster.objects.create(
            team=self.team_a, project=hidden, title="Quiet", reporter=self.a_owner
        )

        def attached(task_id):
            return self.said(
                "create_note",
                {
                    "note_type": "task",
                    "project_id": own.project_id,
                    "task_id": task_id,
                    "title": "N",
                },
            )

        self.assertEqual(
            attached(task.task_id).replace(str(task.task_id), "#"),
            attached(NOBODY).replace(str(NOBODY), "#"),
        )
        self.assertFalse(TaskNoteMaster.objects.filter(project=own).exists())

    def test_deleting_the_project_says_who_can(self):
        """`delete_project` is the in-app assistant's only."""
        ctx = ToolContext(team_id=str(self.team_b.team_id), user_id=str(self.b_viewer.id))
        with self.assertRaises(ToolError) as caught:
            DELETE_PROJECT.run({"project_id": self.project.project_id, "project_name": "X"}, ctx)
        self.assertIn("project's owner can do this", str(caught.exception))


@_settings()
class ViewOnlySharedRowTests(_Rows):
    ceiling = "viewer"

    def test_the_answer_does_not_send_them_to_the_app(self):
        for name, arguments in self.member_writes():
            with self.subTest(tool=name, arguments=arguments):
                words = self.said(name, arguments)
                self.assertIn("View only", words)
                self.assertNotIn(OPEN_IN_APP, words)
        self.assert_rows_untouched()


@_settings()
class UnreadableSharedRowTests(_Rows):
    """`b_editor` is not admitted: every answer is the one an id nobody has gets."""

    def assert_says_nothing(self):
        ids = (
            self.project.project_id,
            self.milestone.milestone_id,
            self.sprint.sprint_id,
            self.folder.folder_id,
            self.loose.note_id,
        )
        keys = ("project_id", "milestone_id", "sprint_id", "milestone_folder_id", "note_id")
        for name, arguments in self.member_writes():
            named = next(key for key in keys if key in arguments)
            with self.subTest(tool=name, arguments=arguments):
                real = self.said(name, arguments, self.b_editor)
                absent = self.said(name, {**arguments, named: NOBODY}, self.b_editor)
                self.assertIn(arguments[named], ids)
                self.assertNotIn(READ_ONLY, real)
                self.assertNotIn(ARCHIVED_MESSAGE, real)
                self.assertEqual(real.replace(str(arguments[named]), str(NOBODY)), absent)

    def test_a_person_who_was_not_admitted(self):
        self.assert_says_nothing()

    def test_the_same_when_the_project_is_archived(self):
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())
        self.assert_says_nothing()


@_settings()
class ArchiveAnswerTests(_Rows):
    """MIP-4316: "archived" is said only to who can read the work."""

    def setUp(self):
        super().setUp()
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())

    def named(self, task=NOBODY, project=NOBODY, milestone=NOBODY, sprint=NOBODY):
        return (
            ("update_task", {"task_id": task, "title": "x"}),
            ("create_task", {"title": "New", "project_id": project}),
            ("manage_milestone", {"action": "update", "milestone_id": milestone, "title": "x"}),
            ("manage_sprint", {"action": "update", "sprint_id": sprint, "name": "x"}),
        )

    def real(self):
        return self.named(
            self.task.task_id,
            self.project.project_id,
            self.milestone.milestone_id,
            self.sprint.sprint_id,
        )

    def test_not_admitted_hears_what_a_missing_id_gets(self):
        ids = (
            self.task.task_id,
            self.project.project_id,
            self.milestone.milestone_id,
            self.sprint.sprint_id,
        )
        for (name, arguments), (_, missing), real_id in zip(
            self.real(), self.named(), ids, strict=True
        ):
            with self.subTest(tool=name):
                words = self.said(name, arguments, self.b_editor)
                self.assertNotIn("archived", words)
                self.assertEqual(
                    words.replace(str(real_id), str(NOBODY)),
                    self.said(name, missing, self.b_editor),
                )

    def test_whoever_can_read_it_hears_that_it_is_archived(self):
        for name, arguments in self.real():
            with self.subTest(tool=name):
                self.assertEqual(self.said(name, arguments), ARCHIVED_MESSAGE)
