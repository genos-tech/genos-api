"""How much a person may upload in all, by plan, and the net under the whole disk (MIP-4075)."""

import io
import tempfile
from collections import namedtuple
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import CommandError, call_command
from django.db import transaction
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    MessageAttachment,
)
from origin.models.common.ops_models import OpsAlert
from origin.models.common.stored_file_models import StoredFile
from origin.models.common.team_emoji_models import TeamEmojiMaster
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskAttachments, TaskMaster
from origin.search_engine import quota
from origin.services import media_disk, message_tombstone, stored_files, team_purge
from origin.services.account_deletion import delete_account
from origin.services.channel_delete import HARD, SOFT, delete_group_chat
from origin.views.utils.note_role import ROLE_OWNER

from .test_base import BaseAPITestCase
from .test_quota_monthly import TEST_QUOTAS, _search_engine_with_quotas
from .test_upload_validation import PNG_BYTES, _file

MIB = 1024 * 1024

# Free may keep 1 MB in all, Core 2 MB; enterprise has no number, which means no limit.
QUOTAS = {
    tier: {**cfg, "upload_total_mb": {"free": 1, "core": 2}.get(tier)}
    for tier, cfg in {**TEST_QUOTAS, "core": TEST_QUOTAS["pro"]}.items()
}
_Usage = namedtuple("_Usage", "total used free")


def _disk(total, free):
    return patch.object(
        media_disk.shutil, "disk_usage", return_value=_Usage(total, total - free, free)
    )


@override_settings(SEARCH_ENGINE=_search_engine_with_quotas(QUOTAS))
class StoredFilesBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        # Each test its own folder: the backfill reads all of it, and the workers of a parallel run
        # share a folder made at import.
        folder = tempfile.TemporaryDirectory(prefix="test-stored-files-")
        self.addCleanup(folder.cleanup)
        self.media_root = Path(folder.name)
        media = override_settings(MEDIA_ROOT=folder.name)
        media.enable()
        self.addCleanup(media.disable)
        self.authenticate()
        self._forget_plans()
        self.addCleanup(self._forget_plans)
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Files", owner=self.user, project_system_user=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, reporter=self.user, title="t", status="Open"
        )
        self.chat = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Files", owner=self.user
        )
        for person, role in ((self.user, "owner"), (self.user2, "member")):
            ChannelMember.objects.create(channel=self.chat, user=person, role=role)
        self.seq = 0

    def _forget_plans(self):
        quota.invalidate_effective_tier([self.user.id, self.user2.id])

    def _png(self):
        return _file("face.png", PNG_BYTES, "image/png")

    def _message(self, body=None, sender=None):
        self.seq += 1
        return Message.objects.create(
            channel=self.chat, sender=sender or self.user, seq=self.seq, body=body or []
        )

    def _paste(self, content=PNG_BYTES):
        """Upload a picture into the chat; its path in the storage."""
        res = self.client.post(
            reverse("v3_channel_inline_upload", args=[self.chat.id]),
            {"file": _file("shot.png", content, "image/png")},
            format="multipart",
        )
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["url"].split("/media/")[1]

    def _image(self, path):
        return [{"type": "image", "props": {"url": f"http://testserver/media/{path}"}}]

    def _hold(self, size, user=None, **fields):
        user = user or self.user
        return StoredFile.objects.create(
            path=f"held/{StoredFile.objects.count()}", owner=user, size_bytes=size, **fields
        )

    def _uploads(self):
        """Every way to upload a file that is kept: `(name, method, url, data)`."""
        personal = PersonalNoteMaster.objects.create(team=self.team, owner=self.user, title="n")
        NotePermissionMaster.objects.create(
            team=self.team,
            user=self.user,
            note_id=personal.note_id,
            note_type=1,
            role_id=ROLE_OWNER,
        )
        task_note = TaskNoteMaster.objects.create(
            team=self.team, project=self.project, task=self.task, title="N", owner=self.user
        )
        chat_note = ChatNoteMaster.objects.create(
            team=self.team,
            owner=self.user,
            title="N",
            body=[],
            chat_type=ChannelKind.GM,
            channel=self.chat,
            is_thread=False,
        )
        post, put, me = self.client.post, self.client.put, str(self.user.id)
        return [
            ("user avatar", put, "/api/v2/user/profile/image/", {"user_profile_image": 0}),
            (
                "team avatar",
                put,
                "/api/v2/team/profile/image/",
                {"team_id": str(self.team.team_id), "team_profile_image": 0},
            ),
            (
                "project avatar",
                put,
                "/api/v2/project/profile/image/",
                {"project_id": str(self.project.project_id), "profile_image": 0},
            ),
            (
                "chat avatar",
                put,
                reverse("v3_channel_profile_image", args=[self.chat.id]),
                {"profile_image": 0},
            ),
            (
                "emoji",
                post,
                "/api/v2/team-emoji/",
                {"team_id": str(self.team.team_id), "name": "party", "file": 0},
            ),
            (
                "task file",
                post,
                "/api/v2/task/attachment/",
                {
                    "task": self.task.task_id,
                    "attachment_id": -1,
                    "attached_type": "image/png",
                    "attached_file": 0,
                },
            ),
            (
                "task text",
                post,
                "/api/v2/task/body/attachment/",
                {"task_id": self.task.task_id, "uploader": me, "body_attachment_file": 0},
            ),
            (
                "my note",
                post,
                "/api/v2/note/personal/attachment/",
                {"note_id": personal.note_id, "uploader": me, "note_attachment_file": 0},
            ),
            (
                "task note",
                post,
                "/api/v2/note/task/attachment/",
                {"note_id": task_note.note_id, "uploader": me, "note_attachment_file": 0},
            ),
            (
                "chat note",
                post,
                "/api/v2/note/chat/attachment/",
                {
                    "note_id": chat_note.note_id,
                    "uploader": me,
                    "note_attachment_file": 0,
                    "chat_type": ChannelKind.GM,
                    "chat_id": str(self.chat.id),
                    "is_thread": "false",
                },
            ),
            (
                "message file",
                post,
                reverse("v3_message_attachments", args=[self._message().id]),
                {"file": 0},
            ),
            (
                "pasted into a chat",
                post,
                reverse("v3_channel_inline_upload", args=[self.chat.id]),
                {"file": 0},
            ),
        ]

    def _send(self, method, url, data):
        # The 0 is where the file goes; ids are never 0.
        sent = {k: self._png() if v == 0 else v for k, v in data.items()}
        return method(url, sent, format="multipart")


class EveryUploadCountsTests(StoredFilesBase):
    def test_each_kind_is_recorded_for_the_uploader(self):
        for name, method, url, data in self._uploads():
            with self.subTest(name):
                StoredFile.objects.all().delete()
                res = self._send(method, url, data)
                self.assertIn(res.status_code, (200, 201), res.data)
                row = StoredFile.objects.get()
                self.assertEqual(row.owner_id, self.user.id)
                self.assertEqual(row.size_bytes, default_storage.size(row.path))
                self.assertEqual(stored_files.used_bytes(self.user.id), row.size_bytes)

    def test_each_kind_is_refused_over_the_total_and_nothing_is_stored(self):
        self._hold(MIB)
        for name, method, url, data in self._uploads():
            with self.subTest(name):
                res = self._send(method, url, data)
                self.assertEqual(res.status_code, 413, res.data)
                self.assertTrue(res.data["limit_reached"])
                self.assertEqual(res.data["category"], "upload_storage")
                self.assertEqual(res.data["used_bytes"], MIB)
                self.assertEqual(res.data["limit_bytes"], MIB)
                self.assertIn("1 MB of the 1 MB", res.data["error"])
                self.assertEqual(StoredFile.objects.count(), 1)

    def test_each_kind_is_refused_when_the_disk_has_no_room(self):
        for name, method, url, data in self._uploads():
            with self.subTest(name), _disk(total=5000 * MIB, free=100 * MIB):
                res = self._send(method, url, data)
                self.assertEqual(res.status_code, 507, res.data)
                self.assertEqual(res.data["code"], "storage_full")
                self.assertNotIn("limit_reached", res.data)
                self.assertFalse(StoredFile.objects.exists())

    def test_a_file_that_nobody_uploaded_counts_for_nobody(self):
        name = default_storage.save("demo/a.txt", ContentFile(b"abc"))
        row = StoredFile.objects.get(path=name)
        self.assertIsNone(row.owner_id)
        self.assertEqual(row.size_bytes, 3)

    def test_an_import_is_read_and_not_kept_so_it_is_not_held_to_the_total(self):
        self._hold(MIB)
        res = self.client.post(
            "/api/v2/task/import/preview/",
            {
                "project_id": self.project.project_id,
                "file": _file("t.csv", b"title\nOne\n", "text/csv"),
            },
            format="multipart",
        )
        self.assertNotIn(res.status_code, (413, 507))


class TheTotalTests(StoredFilesBase):
    def test_up_to_the_limit_is_taken_and_one_byte_more_is_not(self):
        text = b"stored as it is"  # a picture is cleaned first, which changes its size
        room = len(text)
        held = self._hold(MIB - room)
        self._paste(text)
        self.assertEqual(stored_files.used_bytes(self.user.id), MIB)
        StoredFile.objects.exclude(pk=held.pk).delete()
        StoredFile.objects.filter(pk=held.pk).update(size_bytes=MIB - room + 1)
        res = self.client.post(
            reverse("v3_channel_inline_upload", args=[self.chat.id]),
            {"file": _file("a.txt", text)},
            format="multipart",
        )
        self.assertEqual(res.status_code, 413)

    def test_only_the_person_themselves_is_held_to_it(self):
        self._hold(MIB, user=self.user2)
        self._paste()

    def test_a_better_plan_has_room_again(self):
        self._hold(MIB)
        self.user.tier = "core"
        self.user.save(update_fields=["tier"])
        self._forget_plans()
        self._paste()

    def test_a_plan_without_a_number_is_not_limited(self):
        self._hold(500 * MIB)
        self.user.tier = "enterprise"
        self.user.save(update_fields=["tier"])
        self._forget_plans()
        self._paste()

    def test_one_query_finds_both_totals(self):
        self._hold(5)
        self._hold(7, released_at=timezone.now())
        self._hold(11, released_at=timezone.now() - timedelta(days=31))
        with self.assertNumQueries(1):
            self.assertEqual(stored_files.used_and_lately_deleted(self.user.id), (5, 7))

    def test_uploading_and_deleting_in_a_loop_stops_at_twice_the_limit(self):
        loop = self._hold(2 * MIB, released_at=timezone.now())
        res = self.client.put(
            "/api/v2/user/profile/image/", {"user_profile_image": self._png()}, format="multipart"
        )
        self.assertEqual(res.status_code, 413)
        self.assertEqual(res.data["category"], "upload_storage_deleted")
        self.assertIn("30 days", res.data["error"])
        # What was uploaded long ago is not a loop: a person who moved to a smaller plan makes room.
        loop.created_at = timezone.now() - timedelta(days=31)
        loop.save()
        self._paste()
        loop.created_at = timezone.now()
        # Later it is not held against them, though the files are still there.
        loop.released_at = timezone.now() - timedelta(days=31)
        loop.save()
        self._paste()


class ItGoesDownTests(StoredFilesBase):
    def _used(self, user=None):
        return stored_files.used_bytes((user or self.user).id)

    def test_deleting_a_task_file(self):
        res = self.client.post(
            "/api/v2/task/attachment/",
            {
                "task": self.task.task_id,
                "attachment_id": -1,
                "attached_type": "image/png",
                "attached_file": self._png(),
            },
            format="multipart",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertGreater(self._used(), 0)
        from origin.services.task_attachment_manage import delete_attachment

        with self.captureOnCommitCallbacks(execute=True):
            delete_attachment(TaskAttachments.objects.get(task=self.task))
        self.assertFalse(StoredFile.objects.exists())

    def test_deleting_a_message_with_a_file_and_a_picture(self):
        path = self._paste()
        message = self._message(self._image(path))
        res = self.client.post(
            reverse("v3_message_attachments", args=[message.id]),
            {"file": self._png()},
            format="multipart",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertGreater(self._used(), 0)
        message_tombstone.tombstone_message(message)
        self.assertEqual(self._used(), 0)
        # They stay on the disk, and are remembered as such.
        self.assertTrue(default_storage.exists(path))
        self.assertEqual(StoredFile.objects.filter(released_at__isnull=False).count(), 2)

    def test_a_picture_another_message_of_theirs_still_shows_counts(self):
        path = self._paste()
        first, second = (self._message(self._image(path)) for _ in range(2))
        message_tombstone.tombstone_message(first)
        self.assertGreater(self._used(), 0)
        message_tombstone.tombstone_message(second)
        self.assertEqual(self._used(), 0)

    def test_a_picture_their_note_still_shows_counts(self):
        path = self._paste()
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="Kept", body=self._image(path)
        )
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user, note_id=note.note_id, note_type=1, role_id=ROLE_OWNER
        )
        message_tombstone.tombstone_message(self._message(self._image(path)))
        self.assertGreater(self._used(), 0)

    def test_deleting_a_chat_frees_what_everybody_sent_to_it(self):
        for mode in (SOFT, HARD):
            with self.subTest(mode=mode):
                chat = Channel.objects.create(
                    team=self.team, kind=ChannelKind.GM, title="Gone", owner=self.user
                )
                for person in (self.user, self.user2):
                    StoredFile.objects.create(
                        path=f"chats/{chat.id}/inline/{person.id}.png", owner=person, size_bytes=5
                    )
                stays = self._paste()
                before = self._used()
                delete_group_chat(chat, mode=mode)
                self.assertEqual(self._used(), before - 5)
                self.assertEqual(self._used(self.user2), 0)
                self.assertEqual(stored_files.held_by(self.user.id, [stays]), [stays])

    def test_purging_a_team_frees_what_was_pasted_there(self):
        path = f"chats/{self.chat.id}/inline/a.png"
        StoredFile.objects.create(path=path, owner=self.user, size_bytes=5)
        TeamMembers.objects.filter(team=self.team).update(is_deleted=True)
        TeamMaster.objects.filter(pk=self.team.pk).update(
            is_deleted=True, ts_updated_at=timezone.now() - timedelta(days=400)
        )
        self.assertTrue(team_purge.purge_team(self.team.team_id).purged)
        self.assertEqual(self._used(), 0)

    def test_somebody_else_deleting_a_message_that_shows_it_changes_nothing(self):
        path = self._paste()
        message_tombstone.tombstone_message(self._message(self._image(path), sender=self.user2))
        self.assertGreater(self._used(), 0)

    def test_deleting_an_emoji(self):
        res = self.client.post(
            "/api/v2/team-emoji/",
            {"team_id": str(self.team.team_id), "name": "party", "file": self._png()},
            format="multipart",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertGreater(self._used(), 0)
        emoji = TeamEmojiMaster.objects.get(name="party")
        res = self.client.delete(f"/api/v2/team-emoji/?emoji_id={emoji.emoji_id}")
        self.assertEqual(res.status_code, 204)
        self.assertEqual(self._used(), 0)
        self.assertTrue(default_storage.exists(emoji.image.name))

    def test_a_new_avatar_takes_the_place_of_the_old_one(self):
        for name, method, url, data in self._uploads()[:4]:
            with self.subTest(name):
                StoredFile.objects.all().delete()
                self._send(method, url, data)
                first = StoredFile.objects.get()
                self._send(method, url, data)
                second = StoredFile.objects.get()
                self.assertNotEqual(first.path, second.path)
                self.assertFalse(default_storage.exists(first.path))
                self.assertTrue(default_storage.exists(second.path))

    def test_a_deleted_account_leaves_no_name_on_its_files(self):
        self._hold(5, user=self.user2)
        with self.captureOnCommitCallbacks(execute=True):
            delete_account(self.user2)
        self.assertIsNone(StoredFile.objects.get(path__startswith="held/").owner_id)


class NeverInTheWayTests(StoredFilesBase):
    def test_a_file_that_cannot_be_recorded_is_stored_all_the_same(self):
        broken = patch.object(stored_files, "_rows", side_effect=RuntimeError("no table"))
        with broken, self.assertLogs("origin.services.stored_files", "WARNING"):
            name = default_storage.save("demo/b.txt", ContentFile(b"abc"))
        self.assertTrue(default_storage.exists(name))

    def test_a_failed_record_does_not_break_the_transaction_around_it(self):
        content = ContentFile(b"abc")
        content.size = -1  # refused by the database
        with self.assertLogs("origin.services.stored_files", "WARNING"), transaction.atomic():
            stored_files.record("demo/c.txt", content)
            self.assertTrue(Channel.objects.exists())


class DiskTests(SimpleTestCase):
    def test_what_is_kept_free(self):
        small = media_disk.Disk(total=5000 * MIB, free=300 * MIB)
        self.assertEqual(small.reserve_bytes, 250 * MIB)
        self.assertTrue(small.has_room_for(50 * MIB))
        self.assertFalse(small.has_room_for(51 * MIB))
        self.assertEqual(small.used_percent, 94)
        self.assertEqual(media_disk.Disk(10**13, 0).reserve_bytes, 1024**3)

    def test_a_disk_that_cannot_be_read_refuses_nothing(self):
        with patch.object(media_disk.shutil, "disk_usage", side_effect=FileNotFoundError):
            self.assertIsNone(media_disk.measure())
            self.assertFalse(media_disk.refuses(10**15))


@override_settings(OPS_HEALTH_TOKEN="t0ken")
class DiskAlertTests(StoredFilesBase):
    def _probe(self, total, free):
        with _disk(total * MIB, free * MIB):
            res = APIClient().get("/api/v2/health/alerting/", HTTP_AUTHORIZATION="Bearer t0ken")
        self.assertIn("tick_age_seconds", res.data)
        return set(
            OpsAlert.objects.filter(kind="media_disk", resolved_at__isnull=True).values_list(
                "key", flat=True
            )
        )

    def test_the_probe_opens_and_closes_the_alerts(self):
        self.assertEqual(self._probe(5000, 4400), set())
        self.assertEqual(self._probe(5000, 1550), set())  # 69%
        self.assertEqual(self._probe(5000, 1500), {"media_disk:filling"})
        self.assertEqual(self._probe(5000, 200), {"media_disk:filling", "media_disk:full"})
        # Room for a small file only: a large one is still refused, so it stays open.
        self.assertEqual(self._probe(5000, 260), {"media_disk:filling", "media_disk:full"})
        # A larger disk.
        self.assertEqual(self._probe(20000, 15000), set())
        alert = OpsAlert.objects.get(key="media_disk:filling")
        self.assertEqual(alert.detail["total_mb"], 5000)

    def test_a_refused_upload_tells_the_operator_at_once(self):
        with _disk(5000 * MIB, 100 * MIB):
            self.assertTrue(media_disk.refuses(1))
        self.assertTrue(OpsAlert.objects.filter(key="media_disk:full").exists())


class WhatThePersonSeesTests(StoredFilesBase):
    def test_the_settings_page_gets_used_and_limit(self):
        self._hold(300)
        self._hold(700, released_at=timezone.now())
        res = self.client.get("/api/v2/agent/features/")
        self.assertEqual(res.data["upload_storage"], {"used_bytes": 300, "limit_bytes": MIB})

    def test_the_plans_page_gets_the_number_of_each_plan(self):
        res = self.client.get("/api/v2/billing/plans/")
        shown = {t["tier"]: t["limits"]["upload_total_mb"] for t in res.data["tiers"]}
        self.assertEqual(shown["free"], 1)
        self.assertEqual(shown["core"], 2)


class ShippedNumbersTests(SimpleTestCase):
    def test_what_ken_chose(self):
        quotas = settings.SEARCH_ENGINE["TIER_QUOTAS"]
        self.assertEqual(
            {tier: cfg["upload_total_mb"] for tier, cfg in quotas.items()},
            {
                "free": 500,
                "core": 5 * 1024,
                "pro": 10 * 1024,
                "max": 20 * 1024,
                "enterprise": 20 * 1024,
            },
        )


class BackfillTests(StoredFilesBase):
    def _run(self, *args):
        out = io.StringIO()
        call_command("backfill_stored_files", *args, stdout=out)
        return out.getvalue()

    def _older(self):
        """Files as they were stored before the table existed; `{path: (owner, released)}`."""
        self._send(*self._uploads()[0][1:])  # the avatar
        avatar = StoredFile.objects.get().path
        shown, gone, lost = self._paste(), self._paste(), self._paste()
        self._message(self._image(shown), sender=self.user2)
        deleted = self._message(self._image(gone))
        self.client.post(
            reverse("v3_message_attachments", args=[deleted.id]),
            {"file": self._png()},
            format="multipart",
        )
        attached = MessageAttachment.objects.get().file.name
        message_tombstone.tombstone_message(deleted)
        self._send(*self._uploads()[5][1:])
        task_file = TaskAttachments.objects.get(task=self.task).attached_file.name
        StoredFile.objects.all().delete()
        return {
            avatar: (self.user.id, False),
            shown: (self.user2.id, False),
            gone: (self.user.id, True),
            lost: (None, False),
            attached: (self.user.id, True),
            task_file: (self.user.id, False),
        }

    def test_the_dry_run_writes_nothing_and_names_nothing(self):
        files = self._older()
        out = self._run()
        self.assertFalse(StoredFile.objects.exists())
        self.assertIn("DRY RUN", out)
        self.assertIn("TOTAL: 6 would be recorded", out)
        for path in files:
            self.assertNotIn(path, out)

    def test_it_records_each_file_once_with_its_uploader(self):
        files = self._older()
        self._run("--apply", "--yes")
        rows = {r.path: (r.owner_id, r.released_at is not None) for r in StoredFile.objects.all()}
        self.assertEqual(rows, files)
        for row in StoredFile.objects.all():
            self.assertEqual(row.size_bytes, default_storage.size(row.path))
        self.assertIn("TOTAL: 0 recorded", self._run("--apply", "--yes"))

    def test_a_file_of_a_deleted_chat_counts_for_nobody(self):
        files = self._older()
        Channel.objects.filter(pk=self.chat.pk).update(is_deleted=True)
        self._run("--apply", "--yes")
        released = StoredFile.objects.filter(released_at__isnull=False)
        self.assertEqual(
            set(released.values_list("path", flat=True)),
            {path for path in files if path.startswith("chats/")},
        )

    def test_a_file_that_is_gone_is_counted_as_missing(self):
        self._older()
        self.user.refresh_from_db()
        (self.media_root / self.user.profile_image_url.name).unlink()
        self.assertIn("1 missing", self._run())

    def test_apply_needs_yes(self):
        with self.assertRaises(CommandError):
            self._run("--apply")
