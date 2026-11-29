"""MIP-2685: `removed_user_ids` of `POST /api/v3/activities/surface/` is scoped.

The row id is a uuid5 of (surface, entity_key, recipient) and entity keys are guessable
(`task:<n>`), so the delete used to remove another member's, and another team's, mention
row. It now removes a row only when it belongs to the team the caller names and the caller can
open the task / note the STORED row is about (the caller's own `meta` proves nothing).
"""

from __future__ import annotations

from django.contrib.auth import get_user_model

from origin.models.chat.unified_models import Activity
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.note_role import ROLE_OWNER

User = get_user_model()
URL = "/api/v3/activities/surface/"


class SurfaceMentionRemovalScopeTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Closed",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(project=self.project, attendee=self.user)
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="Secret", reporter=self.user
        )

    def post(self, user, *, team=None, surface=5, key=None, meta=None, newly=(), removed=()):
        self.authenticate(user)
        res = self.client.post(
            URL,
            {
                "surface_type": surface,
                "team_id": str((team or self.team).team_id),
                "entity_key": key or f"task:{self.task.task_id}",
                "newly_mentioned_user_ids": [str(u.id) for u in newly],
                "removed_user_ids": [str(u.id) for u in removed],
                "meta": meta or {},
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        return res

    def file_task_mention(self, key=None):
        self.post(self.user, key=key, newly=[self.user], meta={"taskId": self.task.task_id})
        self.assertTrue(self.has_row())

    def has_row(self):
        return Activity.objects.filter(recipient=self.user).exists()

    def test_another_teams_user_cannot_delete_the_row(self):
        self.file_task_mention()
        attacker = User.objects.create_user(username="b", email="b@example.com", password="x")
        other = TeamMaster.objects.create(team_name="B", team_email="b@x.com", owner=attacker)
        TeamMembers.objects.create(team=other, attendee=attacker)
        self.post(attacker, team=other, removed=[self.user])
        self.assertTrue(self.has_row())

    def test_a_reader_cannot_delete_it_through_another_team(self):
        """Reading the task is not enough when the named team is not the row's."""
        self.file_task_mention()
        other = TeamMaster.objects.create(team_name="B", team_email="b@x.com", owner=self.user)
        self.post(self.user, team=other, removed=[self.user])
        self.assertTrue(self.has_row())

    def test_a_teammate_without_the_task_cannot_delete_the_row(self):
        self.file_task_mention()
        self.post(self.user2, removed=[self.user], meta={"taskId": self.task.task_id})
        self.assertTrue(self.has_row())

    def test_a_teammate_without_the_task_cannot_delete_a_comment_mention(self):
        self.file_task_mention(key="comment:abc")
        self.post(self.user2, key="comment:abc", removed=[self.user])
        self.assertTrue(self.has_row())

    def test_a_second_editor_who_can_open_the_task_clears_it(self):
        self.file_task_mention()
        ProjectMembers.objects.create(project=self.project, attendee=self.user2)
        # The removal needs no `meta` of its own: the stored row says which task it is.
        self.post(self.user2, removed=[self.user])
        self.assertFalse(self.has_row())

    def test_the_mentioner_removing_the_mention_clears_it(self):
        self.file_task_mention()
        self.post(self.user, removed=[self.user])
        self.assertFalse(self.has_row())

    def test_a_callers_meta_does_not_open_someone_elses_note(self):
        def note(owner):
            made = PersonalNoteMaster.objects.create(team=self.team, owner=owner, title="Diary")
            NotePermissionMaster.objects.create(
                team=self.team, user=owner, note_type=1, note_id=made.note_id, role_id=ROLE_OWNER
            )
            return made

        victims, own = note(self.user), note(self.user2)
        key = f"note:1:{victims.note_id}"
        self.post(
            self.user, surface=6, key=key, meta={"noteId": victims.note_id}, newly=[self.user]
        )
        self.assertTrue(self.has_row())
        # The view's note gate passes on the attacker's own note id; the stored row decides.
        self.post(self.user2, surface=6, key=key, meta={"noteId": own.note_id}, removed=[self.user])
        self.assertTrue(self.has_row())
        self.post(
            self.user, surface=6, key=key, meta={"noteId": victims.note_id}, removed=[self.user]
        )
        self.assertFalse(self.has_row())
