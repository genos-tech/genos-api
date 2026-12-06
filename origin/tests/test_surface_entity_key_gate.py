"""Hardening: a surface mention is filed only under a key that names the task or note in
`meta`, and only by someone who can open it."""

from __future__ import annotations

from django.contrib.auth import get_user_model

from origin.models.chat.unified_models import Activity
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.task_models import TaskMaster
from origin.services import v3_activity
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()
MENTION_URL = "/api/v3/activities/surface/"
COMMENT_URL = "/api/v3/activities/surface-comment/"


class SurfaceEntityKeyGate(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.outsider = User.objects.create_user(
            username="outsider", email="outsider@example.com", password="x"
        )
        TeamMembers.objects.create(team=self.team, attendee=self.outsider)
        self.recipient = self.user2
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Private",
            owner=self.user,
            project_system_user=self.user,
        )
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="Secret", status="Open"
        )
        self.other_task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="Other", status="Open"
        )

    def mention(self, caller, key, meta, surface=5):
        self.authenticate(caller)
        return self.client.post(
            MENTION_URL,
            {
                "surface_type": surface,
                "team_id": str(self.team.team_id),
                "entity_key": key,
                "newly_mentioned_user_ids": [str(self.recipient.id)],
                "meta": meta,
            },
            format="json",
        )

    def rows(self):
        return Activity.objects.filter(surface_type=5, recipient=self.recipient).count()

    def test_a_caller_who_cannot_open_the_task_is_refused(self):
        res = self.mention(
            self.outsider, f"task:{self.task.task_id}", {"taskId": self.task.task_id}
        )
        self.assertEqual(res.status_code, 404)
        self.assertEqual(self.rows(), 0)

    def test_a_mention_made_after_a_refused_filing_is_created(self):
        self.mention(self.outsider, f"task:{self.task.task_id}", {"taskId": self.task.task_id})
        created = v3_activity.create_surface_mention_activities(
            team_id=self.team.team_id,
            actor=self.user,
            surface_type=5,
            entity_key=f"task:{self.task.task_id}",
            newly_mentioned_user_ids=[str(self.recipient.id)],
            removed_user_ids=[],
            meta={"taskId": self.task.task_id},
        )
        self.assertEqual(len(created), 1)

    def test_a_key_that_names_another_task_than_meta_is_refused(self):
        res = self.mention(
            self.user, f"task:{self.other_task.task_id}", {"taskId": self.task.task_id}
        )
        self.assertEqual(res.status_code, 404)
        self.assertEqual(self.rows(), 0)

    def test_a_task_of_another_team_is_refused(self):
        from origin.models.common.team_models import TeamMaster

        foreign_team = TeamMaster.objects.create(
            team_name="Foreign", team_email="f@example.com", owner=self.user2
        )
        foreign = TaskMaster.objects.create(team=foreign_team, title="Foreign", status="Open")
        res = self.mention(self.user, f"task:{foreign.task_id}", {"taskId": foreign.task_id})
        self.assertEqual(res.status_code, 404)

    def test_a_member_of_the_task_can_file_and_a_repeat_is_idempotent(self):
        key, meta = f"task:{self.task.task_id}", {"taskId": self.task.task_id}
        self.assertEqual(self.mention(self.user, key, meta).status_code, 201)
        self.mention(self.user, key, meta)
        self.assertEqual(self.rows(), 1)

    def test_a_comment_key_on_a_task_body_needs_the_task_in_meta(self):
        res = self.mention(self.outsider, "comment:77", {"taskId": self.task.task_id})
        self.assertEqual(res.status_code, 404)
        res = self.mention(self.user, "comment:77", {})
        self.assertEqual(res.status_code, 404)
        res = self.mention(self.user, "comment:77", {"taskId": self.task.task_id})
        self.assertEqual(res.status_code, 201)

    def test_a_key_of_the_wrong_kind_for_the_surface_is_refused(self):
        res = self.mention(self.user, "note:2:5", {"taskId": self.task.task_id}, surface=5)
        self.assertEqual(res.status_code, 400)
        res = self.mention(self.user, "garbage", {"taskId": self.task.task_id})
        self.assertEqual(res.status_code, 400)

    def test_the_comment_route_applies_the_same_task_gate(self):
        self.authenticate(self.outsider)
        res = self.client.post(
            COMMENT_URL,
            {
                "surface_type": 5,
                "team_id": str(self.team.team_id),
                "entity_key": "comment-participant:9",
                "meta": {"taskId": self.task.task_id},
                "mentioned_user_ids": [],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 404)
