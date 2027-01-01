"""Pictures typed into a new milestone's description move to the milestone (MIP-4161)."""

import io
import tempfile

from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image

from origin.models import ProjectMaster, ProjectMembers
from origin.models.common.stored_file_models import StoredFile
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import MilestoneMaster, TaskBodyAttachmentFact
from origin.tests.media_support import remove_media_root
from origin.tests.test_base import BaseAPITestCase

MEDIA_ROOT = tempfile.mkdtemp()


def tearDownModule():
    remove_media_root(MEDIA_ROOT)


def png():
    out = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(out, "PNG")
    return out.getvalue()


@override_settings(MEDIA_ROOT=MEDIA_ROOT)
class DraftPictureTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        # The form opened in one project, and the milestone is made in another.
        self.first, self.second = (
            ProjectMaster.objects.create(
                team=self.team, project_name=name, owner=self.user, project_system_user=self.user
            )
            for name in ("First", "Second")
        )
        for project in (self.first, self.second):
            ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        self.authenticate()

    def draft(self):
        res = self.client.post(
            "/api/v2/task/",
            {
                "team": str(self.team.team_id),
                "project": self.first.project_id,
                "assignee": self.user.id,
                "reporter": self.user.id,
                "title": "Draft",
                "priority": "Normal",
                "effort_level": "Moderate",
                "status": "Open",
                "content": None,
                "due_date": "2026-12-31",
                "links": [],
                "tags": [],
                "is_init_task": True,
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["task"]["task_id"]

    def picture(self, task_id, name="a b.png"):
        res = self.client.post(
            "/api/v2/task/body/attachment/",
            {
                "task_id": task_id,
                "uploader": str(self.user.id),
                "body_attachment_file": SimpleUploadedFile(name, png(), "image/png"),
            },
            format="multipart",
        )
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["taskBodyAttachmentUrl"]

    def create(self, url, draft):
        blocks = [{"type": "image", "props": {"url": f"https://api.example{url}"}, "children": []}]
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                "/api/v2/milestone/",
                {
                    "project_id": self.second.project_id,
                    "title": "With a picture",
                    "description": blocks,
                    "draft_task_id": draft,
                },
                format="json",
            )
        self.assertEqual(res.status_code, 201, res.data)
        return MilestoneMaster.objects.get(milestone_id=res.data["milestone"]["milestoneId"])

    def test_the_picture_is_the_milestones(self):
        draft = self.draft()
        url = self.picture(draft)
        old = TaskBodyAttachmentFact.objects.get(task_id=draft).body_attachment_url.name
        milestone = self.create(url, draft)

        # Still counted as theirs, and no edit of the description is listed.
        moved = TaskBodyAttachmentFact.objects.get(task_id=milestone.task_id)
        stored = StoredFile.objects.get(path=moved.body_attachment_url.name)
        self.assertEqual(stored.owner_id, self.user.id)
        self.assertFalse(
            TaskActivity.objects.filter(
                task_id=milestone.task_id, action_type=TaskActivityActionType.DESCRIPTION
            ).exists()
        )

        fact = TaskBodyAttachmentFact.objects.get(task_id=milestone.task_id)
        new = fact.body_attachment_url.name
        self.assertTrue(new.startswith(f"tasks/{milestone.task_id}/"), new)
        self.assertTrue(default_storage.exists(new))
        self.assertFalse(default_storage.exists(old))
        shown = milestone.description[0]["props"]["url"]
        self.assertEqual(shown, f"https://api.example{default_storage.url(new)}")
        self.assertEqual(milestone.task.content, milestone.description)
        self.assertFalse(TaskBodyAttachmentFact.objects.filter(task_id=draft).exists())

    def test_someone_on_the_milestones_project_only_can_read_it(self):
        ProjectMembers.objects.create(team=self.team, project=self.second, attendee=self.user2)
        draft = self.draft()
        url = self.picture(draft)
        milestone = self.create(url, draft)
        shown = milestone.description[0]["props"]["url"].removeprefix("https://api.example")

        self.authenticate(self.user2)
        self.assertEqual(self.client.get(shown).status_code, 200)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_a_picture_the_text_does_not_name_stays(self):
        draft = self.draft()
        url = self.picture(draft)
        unnamed = self.picture(draft, "taken out.png")
        self.create(url, draft)
        left = TaskBodyAttachmentFact.objects.get(task_id=draft)
        self.assertEqual(default_storage.url(left.body_attachment_url.name), unnamed)

    def test_someone_elses_draft_is_not_touched(self):
        ProjectMembers.objects.create(team=self.team, project=self.second, attendee=self.user2)
        draft = self.draft()
        url = self.picture(draft)
        self.authenticate(self.user2)
        self.create(url, draft)
        self.assertTrue(TaskBodyAttachmentFact.objects.filter(task_id=draft).exists())
