"""`POST /api/v2/task/attachment/`: adding a file stamps the task and tells the change feed (MIP-1595).

The delete has done this since MIP-1582 (`task_attachment_manage.delete_attachment`). Adding a file
did not: the task's `ts_updated_at` stayed where it was and the change feed heard nothing, so a
teammate's browser that syncs "tasks changed since my checkpoint" kept the old file list until
something else touched the task.

(The change feed itself was already told: the `attachment_added` history row queues a bump through
`task_progress.offer`. What was missing is the stamp, which is what a client syncing "tasks changed
since my checkpoint" compares; the feed test below pins that the feed stays told.)

Now the add shares the delete's stamp, in the same transaction as the row. The ORDER is the mirror
of the delete's, and chosen for the same reason (fail safe): the file is written to storage first (the
FileField does it as the row is saved), then the row, then the stamp, all in one transaction. A
failure at any step leaves at worst an ORPHAN FILE nobody can reach (removed on a best-effort basis),
never a listed row whose file is missing.

There is no agent or MCP tool that adds a file to a task (the agent can list and delete them only), so
the page's route is the only writer.
"""

import os
import uuid
from unittest import mock
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models.fields.files import FieldFile

from origin.models.common.create_correlation_models import CreateCorrelation
from origin.models.project.prj_models import ProjectMembers
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskAttachments, TaskMaster
from origin.serializers.task.task_serializers import TaskAttachmentsSerializer
from origin.services import change_feed, create_correlation, task_attachment_manage
from origin.tests.test_agent_parity_attachments import URL, AttachmentsBase

User = get_user_model()


class Boom(Exception):
    pass


def _upload(name="a.txt", content=b"hello"):
    return SimpleUploadedFile(name, content, content_type="text/plain")


class AddStampTests(AttachmentsBase):
    def rest_add(self, task=None, user=None, name="a.txt"):
        self.sign_in(user or self.user)
        with self.captureOnCommitCallbacks(execute=self.commit_hooks):
            return self.client.post(
                URL,
                {
                    "task": (task or self.task).task_id,
                    "attachment_id": -1,
                    "attached_type": "text/plain",
                    "attached_file": _upload(name),
                },
                format="multipart",
            )

    def old_stamp(self, task):
        TaskMaster.objects.filter(pk=task.pk).update(
            ts_updated_at=task.ts_updated_at.replace(year=2020)
        )
        return TaskMaster.objects.get(pk=task.pk).ts_updated_at

    def test_the_task_is_stamped_so_a_browser_syncing_since_its_checkpoint_hears_of_it(self):
        before = self.old_stamp(self.task)
        self.assertEqual(self.rest_add().status_code, 201)
        self.assertGreater(TaskMaster.objects.get(pk=self.task.pk).ts_updated_at, before)

    def test_the_change_feed_is_told_the_projects_tasks_changed(self):
        self.sign_in(self.user)
        change_feed.reset_pending()
        self.commit_hooks = False  # the feed's keys are flushed by the commit hooks
        with self.captureOnCommitCallbacks(execute=False):
            res = self.client.post(
                URL,
                {
                    "task": self.task.task_id,
                    "attachment_id": -1,
                    "attached_type": "text/plain",
                    "attached_file": _upload(),
                },
                format="multipart",
            )
            self.assertEqual(res.status_code, 201)
            keys = change_feed.pending_keys()
        self.assertIn(change_feed.tasks_project_key(self.project.project_id), keys)
        self.assertIn(change_feed.tasks_team_key(self.team.team_id), keys)

    def test_the_other_tasks_are_left_alone(self):
        other = self.make_task("Other")
        before = TaskMaster.objects.get(pk=other.pk).ts_updated_at
        self.assertEqual(self.rest_add().status_code, 201)
        self.assertEqual(TaskMaster.objects.get(pk=other.pk).ts_updated_at, before)

    def test_the_history_row_is_written_once_and_the_answer_names_these_keys(self):
        res = self.rest_add()
        self.assertEqual(res.status_code, 201)
        self.assertEqual(
            set(res.data),
            {
                "id",
                "task",
                "attachment_id",
                "attached_file",
                "attached_type",
                "original_filename",
                "ts_created_at",
                "ts_updated_at",
                "size_bytes",
                "name",
                "type",
                "file",
                "file_url",
            },
        )
        rows = TaskActivity.objects.filter(
            task=self.task, action_type=TaskActivityActionType.ATTACHMENT_ADDED
        )
        self.assertEqual(rows.count(), 1)

    def test_a_refused_upload_stamps_and_tells_nobody(self):
        before = self.old_stamp(self.task)
        self.sign_in(self.user)
        change_feed.reset_pending()
        # no file at all: the serializer refuses it
        res = self.client.post(
            URL,
            {"task": self.task.task_id, "attachment_id": -1, "attached_type": "text/plain"},
            format="multipart",
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(TaskMaster.objects.get(pk=self.task.pk).ts_updated_at, before)
        self.assertEqual(change_feed.pending_keys(), set())

    def test_a_stranger_stamps_nothing_and_sees_a_missing_task(self):
        stranger = User.objects.create_user(username="s", email="s@example.com", password="x")
        before = self.old_stamp(self.task)
        self.assertEqual(self.rest_add(user=stranger).status_code, 404)
        self.assertEqual(TaskMaster.objects.get(pk=self.task.pk).ts_updated_at, before)


class AddOrderTests(AttachmentsBase):
    def serializer(self, number=1):
        return TaskAttachmentsSerializer(
            data={
                "task": self.task.task_id,
                "attachment_id": number,
                "attached_file": _upload("n.txt"),
                "attached_type": "text/plain",
                "original_filename": "n.txt",
            }
        )

    def test_a_rollback_keeps_no_row_and_stamps_and_tells_nobody(self):
        before = TaskMaster.objects.get(pk=self.task.pk).ts_updated_at
        change_feed.reset_pending()
        serializer = self.serializer()
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with self.captureOnCommitCallbacks(execute=False):
            with self.assertRaises(Boom), transaction.atomic():
                task_attachment_manage.add_attachment(serializer)
                raise Boom
        self.assertFalse(TaskAttachments.objects.filter(task=self.task).exists())
        self.assertEqual(TaskMaster.objects.get(pk=self.task.pk).ts_updated_at, before)

    def test_a_stamp_that_fails_leaves_no_row_and_no_file(self):
        serializer = self.serializer()
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with (
            mock.patch.object(task_attachment_manage, "_stamp_task", side_effect=Boom),
            self.assertRaises(Boom),
        ):
            task_attachment_manage.add_attachment(serializer)
        self.assertFalse(TaskAttachments.objects.filter(task=self.task).exists())
        self.assertEqual(self.files_on_disk(), set())

    def test_a_row_that_will_not_save_leaves_no_file(self):
        serializer = self.serializer()
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with (
            mock.patch.object(TaskAttachments, "save", side_effect=Boom),
            self.assertRaises(Boom),
        ):
            task_attachment_manage.add_attachment(serializer)
        self.assertFalse(TaskAttachments.objects.filter(task=self.task).exists())

    def test_a_file_that_will_not_be_cleaned_up_is_logged_and_the_error_still_raised(self):
        serializer = self.serializer()
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with (
            mock.patch.object(task_attachment_manage, "_stamp_task", side_effect=Boom),
            mock.patch(
                "django.db.models.fields.files.FieldFile.delete", side_effect=OSError("disk")
            ),
            self.assertLogs("origin.services.task_attachment_manage", level="WARNING"),
            self.assertRaises(Boom),
        ):
            task_attachment_manage.add_attachment(serializer)

    def test_a_good_add_keeps_the_file_the_row_points_at(self):
        serializer = self.serializer()
        self.assertTrue(serializer.is_valid(), serializer.errors)
        row = task_attachment_manage.add_attachment(serializer)
        self.assertTrue(default_storage.exists(row.attached_file.name))
        self.assertEqual(TaskAttachments.objects.filter(task=self.task).count(), 1)


class AddAnswerTests(AttachmentsBase):
    """The answer of the add: the file's address, never its bytes."""

    SIZE = 3 * 1024 * 1024

    def add(self, name, content, content_type, **extra):
        self.sign_in(self.user)
        return self.client.post(
            URL,
            {
                "task": self.task.task_id,
                "attachment_id": -1,
                "attached_type": content_type,
                "attached_file": SimpleUploadedFile(name, content, content_type=content_type),
            },
            format="multipart",
            **extra,
        )

    def test_a_large_file_is_answered_small_and_not_read_back(self):
        content = os.urandom(self.SIZE)
        with mock.patch.object(FieldFile, "open", side_effect=AssertionError("read back")):
            res = self.add("big.bin", content, "application/octet-stream")
        self.assertEqual(res.status_code, 201)
        self.assertLess(len(res.content), 2000)
        self.assertNotIn("file_base64", res.data)
        self.assertEqual(res.data["size_bytes"], self.SIZE)

    def test_the_address_has_the_shape_of_the_meta_read(self):
        res = self.add("IMG_1.dng", b"II*\x00" + os.urandom(64), "image/x-adobe-dng")
        self.assertEqual(res.status_code, 201)
        row = TaskAttachments.objects.get(task=self.task, attachment_id=res.data["attachment_id"])
        path = row.attached_file.name
        self.assertEqual(res.data["file"], path)
        self.assertEqual(res.data["file_url"], settings.MEDIA_URL + path)
        self.assertEqual(res.data["name"], "IMG_1.dng")
        self.assertEqual(res.data["type"], "image/x-adobe-dng")

    def test_attached_file_is_an_address_a_page_can_load_as_it_is(self):
        # A page reads `attached_file` as the file's `src` when no bytes come with it, and the
        # page is on another origin than the API.
        res = self.add("a.txt", b"hello", "text/plain", HTTP_X_FORWARDED_PROTO="https")
        row = TaskAttachments.objects.get(task=self.task, attachment_id=res.data["attachment_id"])
        address = urlsplit(res.data["attached_file"])
        self.assertEqual((address.scheme, address.hostname), ("https", "testserver"))
        self.assertEqual(address.path, settings.MEDIA_URL + row.attached_file.name)


class ClientIdTests(AttachmentsBase):
    """The same upload sent again after a lost answer (MIP-4051): `correlation_id`."""

    def send(self, correlation_id, task=None, user=None, name="a.txt"):
        self.sign_in(user or self.user)
        body = {
            "task": (task or self.task).task_id,
            "attachment_id": -1,
            "attached_type": "text/plain",
            "attached_file": _upload(name),
        }
        if correlation_id is not None:
            body["correlation_id"] = correlation_id
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(URL, body, format="multipart")

    def rows(self):
        return TaskAttachments.objects.filter(task=self.task)

    def test_sent_again_it_answers_with_the_first_file_and_stores_nothing(self):
        cid = str(uuid.uuid4())
        first = self.send(cid)
        files = self.files_on_disk()
        again = self.send(cid)

        self.assertEqual((first.status_code, again.status_code), (201, 201), again.data)
        self.assertEqual(again.data, first.data)
        self.assertEqual(self.rows().count(), 1)
        self.assertEqual(self.files_on_disk(), files)
        added = TaskActivity.objects.filter(
            task=self.task, action_type=TaskActivityActionType.ATTACHMENT_ADDED
        )
        self.assertEqual(added.count(), 1)

    def test_without_an_id_two_sends_make_two(self):
        self.assertEqual(self.send(None).status_code, 201)
        self.assertEqual(self.send("").status_code, 201)
        self.assertEqual(self.rows().count(), 2)
        self.assertFalse(CreateCorrelation.objects.exists())

    def test_an_id_that_is_no_uuid_is_refused(self):
        self.assertEqual(self.send("1").status_code, 400)
        self.assertFalse(self.rows().exists())

    def test_another_persons_id_is_their_own(self):
        cid = str(uuid.uuid4())
        self.assertEqual(self.send(cid).status_code, 201)
        self.assertEqual(self.send(cid, user=self.user2).status_code, 201)
        self.assertEqual(self.rows().count(), 2)

    def test_an_id_used_on_another_task_is_refused(self):
        cid = str(uuid.uuid4())
        self.assertEqual(self.send(cid).status_code, 201)
        other = self.make_task("Other")
        res = self.send(cid, task=other)
        self.assertEqual((res.status_code, res.data["code"]), (409, "correlation_id_reused"))
        self.assertFalse(TaskAttachments.objects.filter(task=other).exists())

    def test_a_file_that_is_gone_is_said_to_be_and_is_not_added_again(self):
        cid = str(uuid.uuid4())
        self.assertEqual(self.send(cid).status_code, 201)
        task_attachment_manage.delete_attachment(self.rows().get())
        res = self.send(cid)
        self.assertEqual((res.status_code, res.data["code"]), (410, "correlation_item_unavailable"))
        self.assertFalse(self.rows().exists())

    def test_one_who_lost_the_task_is_not_told_of_the_file(self):
        cid = str(uuid.uuid4())
        self.assertEqual(self.send(cid, user=self.user2).status_code, 201)
        ProjectMembers.objects.filter(project=self.project, attendee=self.user2).delete()
        TaskMaster.objects.filter(pk=self.task.pk).update(assignee=self.user)
        res = self.send(cid, user=self.user2)
        self.assertEqual(res.status_code, 410)
        self.assertNotIn("file_url", res.data)

    def test_two_at_once_keep_one_file(self):
        cid = str(uuid.uuid4())
        first = self.send(cid)
        files = self.files_on_disk()
        # The second looked before the first had committed, so it goes on to create.
        real, looked = create_correlation._find, []

        def late(*args):
            looked.append(args)
            return None if len(looked) == 1 else real(*args)

        with mock.patch.object(create_correlation, "_find", late):
            again = self.send(cid)

        self.assertEqual(again.status_code, 201, again.data)
        self.assertEqual(again.data["id"], first.data["id"])
        self.assertEqual(self.rows().count(), 1)
        self.assertEqual(self.files_on_disk(), files)
