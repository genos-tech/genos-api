"""The files of a message that stays with its sender (MIP-3628), once a message can be deleted and
its files are not served any more (MIP-3671). The two rules meet in the media route, in the
records of pictures pasted into a text, and in what a sync is told.

B's files must never open for A, and B must not be able to tell that anything is different."""

import tempfile
import uuid
from datetime import timedelta
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone

from origin.models.chat.todo_models import ToDoGroup, ToDoItem
from origin.models.chat.unified_models import Message, MessageAttachment, MessageMovedAway
from origin.services import team_export, undelivered
from origin.services.moved_messages import record_moved_away
from origin.tests.media_support import remove_media_root
from origin.tests.test_block_direct_messages import DirectMessageCase
from origin.views.common.media_views import _may_read_media

_MEDIA_ROOT = tempfile.mkdtemp(prefix="test-withheld-files-")


@override_settings(MEDIA_ROOT=_MEDIA_ROOT)
class WithheldFilesCase(DirectMessageCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        remove_media_root(_MEDIA_ROOT)

    def picture(self, chat=None):
        path = f"chats/{(chat or self.dm).id}/inline/{uuid.uuid4().hex}.png"
        target = Path(_MEDIA_ROOT) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"picture")
        return path

    def showing(self, *paths):
        return [
            {"type": "image", "props": {"url": f"https://api.example.com/media/{path}"}}
            for path in paths
        ]

    def post(self, *paths, client=None, chat=None):
        response = (client or self.as_bob).post(
            f"/api/v3/channels/{(chat or self.dm).id}/messages/",
            {"body": self.showing(*paths), "body_text": ""},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        return response.json()["id"]

    def change(self, message_id, *paths):
        response = self.as_bob.patch(
            f"/api/v3/messages/{message_id}/",
            {"body": self.showing(*paths), "body_text": ""},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

    def attach(self, message_id):
        response = self.as_bob.post(
            f"/api/v3/messages/{message_id}/attachments/",
            {"file": SimpleUploadedFile("plan.txt", b"text")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.content[:200])
        return MessageAttachment.all_rows.get(pk=response.json()["id"]).file.name

    def delete(self, message_id, client=None):
        response = (client or self.as_bob).delete(f"/api/v3/messages/{message_id}/")
        self.assertEqual(response.status_code, 204)

    def assert_opens(self, path, *, bob, anna):
        self.assertEqual(_may_read_media(path, self.bob.id), bob, "bob")
        self.assertEqual(_may_read_media(path, self.anna.id), anna, "anna")


class AttachmentTests(WithheldFilesCase):
    def test_of_a_deleted_message_they_open_for_nobody(self):
        early = self.post()
        shared = self.attach(early)
        self.block()
        late = self.post()
        lost, added = self.attach(late), self.attach(early)
        self.assert_opens(shared, bob=True, anna=True)
        self.assert_opens(lost, bob=True, anna=False)
        self.assert_opens(added, bob=True, anna=False)

        self.delete(late)
        self.delete(early)

        for path in (shared, lost, added):
            self.assert_opens(path, bob=False, anna=False)

    def test_an_address_never_opens_them_for_the_other_person(self):
        early = self.post()
        self.block()
        late = self.post()
        lost, added = self.attach(late), self.attach(early)
        self.unblock()
        self.post(lost, added)
        self.post(lost, added, client=self.as_anna)
        for path in (lost, added):
            self.assert_opens(path, bob=True, anna=False)

        self.delete(late)
        self.delete(early)

        # As for any deleted message: its sender can open what still shows the file.
        for path in (lost, added):
            self.assert_opens(path, bob=True, anna=False)

    def test_a_withheld_copy_counts_for_its_sender_only(self):
        early = self.post()
        shared = self.attach(early)
        self.block()
        copy = self.post(shared)
        self.assert_opens(shared, bob=True, anna=True)

        self.delete(early)
        self.assert_opens(shared, bob=True, anna=False)

        self.delete(copy)
        self.assert_opens(shared, bob=False, anna=False)


class PictureTests(WithheldFilesCase):
    def test_in_a_withheld_message(self):
        picture = self.picture()
        self.block()
        message = self.post(picture)
        self.assert_opens(picture, bob=True, anna=False)
        self.unblock()
        self.assert_opens(picture, bob=True, anna=False)

        self.delete(message)

        self.assert_opens(picture, bob=False, anna=False)

    def test_a_shared_place_or_her_own_words_do_not_open_it(self):
        picture = self.picture()
        self.block()
        message = self.post(picture)
        self.post(picture, chat=self.group())
        day = ToDoGroup.objects.create(
            team=self.team, user=self.anna, local_date=timezone.now().date()
        )
        ToDoItem.objects.create(group=day, title="T", notes=self.showing(picture))
        self.assert_opens(picture, bob=True, anna=False)

        self.delete(message)

        self.assert_opens(picture, bob=True, anna=False)

    def test_an_edit_of_a_withheld_message(self):
        first, second = self.picture(), self.picture()
        self.block()
        message = self.post(first)
        self.change(message, second)
        self.unblock()
        self.change(message)

        for path in (first, second):
            self.assert_opens(path, bob=True, anna=False)

    def test_the_senders_own_version_of_a_delivered_message(self):
        old, new = self.picture(), self.picture()
        message = self.post(old)
        self.block()
        self.change(message, new)
        self.assert_opens(old, bob=True, anna=True)
        self.assert_opens(new, bob=True, anna=False)

        self.delete(message)

        for path in (old, new):
            self.assert_opens(path, bob=False, anna=False)

    def test_an_edit_that_arrives_brings_its_picture(self):
        picture = self.picture()
        message = self.post()
        self.block()
        self.change(message, picture)
        self.unblock()
        self.change(message, picture)
        self.assert_opens(picture, bob=True, anna=True)

        self.delete(message)
        self.assert_opens(picture, bob=False, anna=False)

    def test_a_picture_both_have_stays_while_a_delivered_message_shows_it(self):
        picture = self.picture()
        early = self.post(picture)
        self.block()
        late = self.post(picture)
        self.assert_opens(picture, bob=True, anna=True)
        self.delete(late)
        self.assert_opens(picture, bob=True, anna=True)

        self.delete(early)
        self.assert_opens(picture, bob=False, anna=False)

    def test_a_withheld_copy_counts_for_its_sender_only(self):
        picture = self.picture()
        early = self.post(picture)
        self.block()
        late = self.post(picture)

        self.delete(early)
        self.assert_opens(picture, bob=True, anna=False)

        self.delete(late)
        self.assert_opens(picture, bob=False, anna=False)

    def test_each_person_counts_the_version_they_read(self):
        picture = self.picture()
        first, second = self.post(picture), self.post(picture)
        self.block()
        self.change(second)

        self.delete(first)

        # Anna still reads the second message with the picture. Bob took it out.
        self.assert_opens(picture, bob=False, anna=True)

    def test_a_picture_of_another_chat_stays_that_chats(self):
        group = self.group()
        picture = self.picture(group)
        self.post(picture, chat=group)
        self.block()
        self.delete(self.post(picture))

        self.assert_opens(picture, bob=True, anna=True)
        self.assertFalse(MessageMovedAway.objects.exists())

    def test_an_account_that_is_deleted(self):
        withheld, version = self.picture(), self.picture()
        early = self.post()
        self.block()
        self.post(withheld)
        self.change(early, version)

        undelivered.erase_for_account(self.bob.id)

        self.assertFalse(Message.all_rows.filter(withheld=True).exists())
        for path in (withheld, version):
            self.assertFalse(_may_read_media(path, self.anna.id))

    def test_an_ordinary_picture_leaves_no_record(self):
        self.block(blocker=self.bob, blocked=self.cleo)
        message = self.post(self.picture())
        self.change(message, self.picture())
        self.assertFalse(MessageMovedAway.objects.exists())


class SyncTests(WithheldFilesCase):
    def synced(self, client):
        since = {"since": (timezone.now() - timedelta(minutes=1)).isoformat()}
        chat = f"/api/v3/channels/{self.dm.id}"
        return [
            client.get(f"{chat}/{what}/", since).json()["data"] for what in ("messages", "threads")
        ]

    def changed(self, client, since):
        response = client.get("/api/v3/channels/changed/", {"since": since.isoformat()}).json()
        return str(self.dm.id) in response["channel_ids"]

    def test_the_other_person_is_told_nothing(self):
        self.block()
        since = timezone.now()
        message = self.post(self.picture())
        reply = self.as_bob.post(
            self.url,
            {"body": self.showing(self.picture()), "body_text": "", "parent_id": message},
            format="json",
        ).json()["id"]
        self.assertFalse(self.changed(self.as_anna, since))
        self.assertTrue(self.changed(self.as_bob, since))

        self.delete(message)
        self.delete(reply)

        self.assertFalse(self.changed(self.as_anna, since))
        for client in (self.as_anna, self.as_bob):
            for data in self.synced(client):
                self.assertEqual(data["deletes"], [])
        answers = str(self.synced(self.as_anna))
        self.assertNotIn(message, answers)
        self.assertNotIn(reply, answers)

        undelivered.erase_for_account(self.bob.id)

        self.assertFalse(self.changed(self.as_anna, since))
        for data in self.synced(self.as_anna):
            self.assertEqual(data["deletes"], [])

    def test_a_message_that_moved_is_still_named(self):
        group, other = self.group(), self.group()
        since = timezone.now()
        message = Message.objects.get(pk=self.post(self.picture(group), chat=group))
        record_moved_away(group.pk, [message])
        Message.objects.filter(pk=message.pk).update(channel=other)
        response = self.as_anna.get(
            f"/api/v3/channels/{group.id}/messages/", {"since": since.isoformat()}
        ).json()
        self.assertEqual(response["data"]["deletes"], [str(message.pk)])


class ExportTests(WithheldFilesCase):
    def test_a_teams_export_has_delivered_files_of_messages_that_exist(self):
        kept, gone = self.post(), self.post()
        shared = self.attach(kept)
        self.attach(gone)
        self.block()
        self.attach(self.post())
        self.attach(kept)
        self.delete(gone)

        with tempfile.TemporaryDirectory() as folder:
            team_export.export_team(self.team.team_id, Path(folder))
            files = [p for p in Path(folder, "files").rglob("*") if p.is_file()]
            messages = {p.parent.name for p in files}

        self.assertEqual(len(files), 1)
        self.assertEqual(messages, {kept})
        self.assert_opens(shared, bob=True, anna=True)


class CostTests(WithheldFilesCase):
    def test_an_ordinary_picture_costs_what_it_did(self):
        picture = self.picture()
        self.post(picture)
        with self.assertNumQueries(2):
            self.assertTrue(_may_read_media(picture, self.anna.id))
