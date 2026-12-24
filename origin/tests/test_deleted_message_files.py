"""The files of a deleted chat message are not served any more (MIP-3671).

They stay in storage, and one that something else still shows keeps working.
"""

import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from django.utils.encoding import filepath_to_uri

from origin.models.chat.draft_models import ChatDraft
from origin.models.chat.todo_models import ToDoGroup, ToDoItem
from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    MessageAttachment,
    MessageMovedAway,
)
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.note_template_models import NoteTemplate
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers, ProjectTaskTemplate
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services import message_tombstone, team_export
from origin.services.moved_messages import record_moved_away
from origin.tests.test_media_auth import _MEDIA_ROOT, MediaTestBase, _write
from origin.views.utils.note_role import NOTE_TYPE_PERSONAL, ROLE_OWNER


@override_settings(MEDIA_ROOT=_MEDIA_ROOT)
class DeletedMessageFilesTests(MediaTestBase):
    def setUp(self):
        super().setUp()
        self.chat = self._chat(self.user, self.user2)
        self.name = f"{uuid.uuid4().hex}.png"
        self.inline = f"chats/{self.chat.id}/inline/{self.name}"
        self.inline_url = _write(self.inline)
        self.message = self._message(self.chat, self._image(self.inline))
        self.file = f"chats/{self.chat.id}/messages/{self.message.id}/{uuid.uuid4().hex}.pdf"
        self.file_url = _write(self.file)
        self.attachment = MessageAttachment.objects.create(
            message=self.message, uploader=self.user, file=self.file, original_name="plan.pdf"
        )

    # ---- helpers ---------------------------------------------------------

    def _chat(self, *people):
        chat = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="Group")
        for person in people:
            ChannelMember.objects.create(channel=chat, user=person, role="member")
        return chat

    def _image(self, path):
        return [{"type": "image", "props": {"url": f"https://api.example.com/media/{path}"}}]

    def _message(self, chat, body, **fields):
        seq = Message.objects.filter(channel=chat).count() + 1
        return Message.objects.create(
            channel=chat, seq=seq, sender=self.user, body=body, body_text="", **fields
        )

    def _delete(self, message):
        with transaction.atomic():
            message_tombstone.tombstone_message(message)

    def _status(self, url, user=None):
        self.as_user(user)
        return self.client.get(url).status_code

    def _assert_served(self, url, *people):
        for person in people or (self.user, self.user2):
            self.assertEqual(self._status(url, person), 200)

    def _assert_gone(self, url, *people):
        for person in people or (self.user, self.user2):
            self.assertEqual(self._status(url, person), 404)

    # ---- the rule --------------------------------------------------------

    def test_the_files_of_a_message_that_exists_are_served(self):
        self._assert_served(self.file_url)
        self._assert_served(self.inline_url)

    def test_the_files_of_a_deleted_message_are_not_served(self):
        self._delete(self.message)

        self._assert_gone(self.file_url)
        self._assert_gone(self.inline_url)

    def test_the_apps_own_delete_does_it_too(self):
        self.client.force_authenticate(user=self.user)
        res = self.client.delete(f"/api/v3/messages/{self.message.id}/")
        self.assertEqual(res.status_code, 204)
        self.client.force_authenticate(user=None)

        self._assert_gone(self.file_url)
        self._assert_gone(self.inline_url)

    def test_nothing_is_removed_from_storage(self):
        self._delete(self.message)

        self.assertTrue((Path(_MEDIA_ROOT) / self.file).exists())
        self.assertTrue((Path(_MEDIA_ROOT) / self.inline).exists())
        self.attachment.refresh_from_db()
        self.assertEqual(self.attachment.file.name, self.file)

    def test_a_copy_the_browser_kept_is_not_confirmed(self):
        self.as_user()
        seen = self.client.get(self.inline_url)
        self._delete(self.message)

        again = self.client.get(
            self.inline_url, HTTP_IF_MODIFIED_SINCE=seen.headers["Last-Modified"]
        )

        self.assertEqual(again.status_code, 404)

    def test_a_message_removed_for_good_is_deleted_too(self):
        self.message.delete()

        self._assert_gone(self.file_url)

    def test_another_message_keeps_its_files(self):
        other = self._message(self.chat, [])
        file_url = _write(f"chats/{self.chat.id}/messages/{other.id}/{uuid.uuid4().hex}.pdf")
        inline_url = _write(f"chats/{self.chat.id}/inline/{uuid.uuid4().hex}.png")

        self._delete(self.message)

        self._assert_served(file_url)
        self._assert_served(inline_url)

    def test_other_spellings_of_the_address_are_remembered(self):
        for spelling in (
            self.inline.replace("/inline/", "%2Finline%2F"),
            self.inline.replace("/inline/", "/inline//"),
        ):
            with self.subTest(spelling=spelling):
                MessageMovedAway.objects.all().delete()
                message = self._message(self.chat, self._image(spelling))
                self._delete(self.message)
                self._delete(message)
                self._assert_gone(self.inline_url)

    def test_an_older_upload_that_kept_its_own_name(self):
        for name in ("写真_1.png", f"{uuid.uuid4()}-Screenshot 2026 (1) & more.png"):
            with self.subTest(name):
                path = f"chats/{self.chat.id}/inline/{name}"
                url = quote(_write(path))
                first = self._message(self.chat, self._image(filepath_to_uri(path)))
                second = self._message(self.chat, self._image(filepath_to_uri(path)))

                self._delete(first)
                self._assert_served(url)
                self._delete(second)
                self._assert_gone(url)

    def test_an_address_inside_a_longer_text(self):
        text = f"See ![one](https://api.example.com/media/{self.inline}) and more"
        Message.objects.filter(pk=self.message.pk).update(
            body=[{"type": "paragraph", "content": [{"type": "text", "text": text}]}]
        )

        self._delete(self.message)

        self._assert_gone(self.inline_url)

    def test_a_teams_export_leaves_them_out(self):
        kept = self._message(self.chat, [])
        name = f"chats/{self.chat.id}/messages/{kept.id}/{uuid.uuid4().hex}.pdf"
        _write(name)
        MessageAttachment.objects.create(message=kept, file=name, original_name="kept.pdf")
        self._delete(self.message)

        with tempfile.TemporaryDirectory() as folder:
            team_export.export_team(self.team.team_id, Path(folder))
            files = sorted(p.name for p in Path(folder, "files").rglob("*") if p.is_file())

        self.assertEqual(files, ["kept.pdf"])

    # ---- something that exists still shows it ----------------------------

    def test_another_message_that_shows_the_picture_keeps_it(self):
        copy = self._message(self.chat, self._image(self.inline))

        self._delete(self.message)
        self._assert_served(self.inline_url)
        self._delete(copy)
        self._assert_gone(self.inline_url)

    def test_a_copy_of_the_attachments_address_keeps_it(self):
        self._message(self.chat, self._image(self.file))

        self._delete(self.message)

        self._assert_served(self.file_url)

    def test_a_copy_in_another_chat_counts_for_the_people_of_that_chat(self):
        self._message(self._chat(self.user), self._image(self.inline))

        self._delete(self.message)

        self._assert_served(self.inline_url, self.user)
        self._assert_gone(self.inline_url, self.user2)

    def test_a_copy_opens_nothing_to_a_person_outside_the_chat(self):
        outsider = get_user_model().objects.create_user(
            username="outsider", email="outsider@example.com", password="x"
        )
        elsewhere = self._chat(outsider)
        self._message(elsewhere, self._image(self.inline))
        self._message(elsewhere, self._image(self.file))

        self._assert_gone(self.inline_url, outsider)
        self._delete(self.message)
        self._assert_gone(self.inline_url, outsider)
        self._assert_gone(self.file_url, outsider)

    def test_deleting_a_link_to_another_chats_picture_changes_nothing(self):
        link = self._message(self._chat(self.user), self._image(self.inline))

        self._delete(link)

        self._assert_served(self.inline_url)
        self.assertFalse(MessageMovedAway.objects.exists())

    def _project(self):
        project = ProjectMaster.objects.create(team=self.team, project_name="P", owner=self.user)
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        return project

    def _task(self, content=None):
        return TaskMaster.objects.create(
            team=self.team,
            project=self._project(),
            title="T",
            status="Open",
            reporter=self.user,
            content=content,
        )

    def test_a_task_keeps_it_for_the_people_who_can_open_the_task(self):
        task = self._task(self._image(self.inline))
        self._delete(self.message)

        self._assert_served(self.inline_url, self.user)
        self._assert_gone(self.inline_url, self.user2)

        TaskMaster.objects.filter(pk=task.pk).update(is_deleted=True)
        self._assert_gone(self.inline_url, self.user)

    def test_a_task_comment_keeps_it(self):
        comment = TaskComments.objects.create(
            task=self._task(), sender=self.user, comment_id=1, comment_body=self._image(self.inline)
        )
        self._delete(self.message)
        self._assert_served(self.inline_url, self.user)

        TaskComments.objects.filter(pk=comment.pk).update(is_deleted=True)
        self._assert_gone(self.inline_url, self.user)

    def test_a_note_keeps_it_for_the_people_who_can_read_the_note(self):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="N", body=self._image(self.inline)
        )
        NotePermissionMaster.objects.create(
            team=self.team,
            note_type=NOTE_TYPE_PERSONAL,
            note_id=note.note_id,
            user=self.user,
            role_id=ROLE_OWNER,
        )
        self._delete(self.message)

        self._assert_served(self.inline_url, self.user)
        self._assert_gone(self.inline_url, self.user2)

    def test_a_note_of_the_chat_keeps_it_for_the_chat(self):
        ChatNoteMaster.objects.create(
            team=self.team,
            owner=self.user,
            chat_type=ChannelKind.GM,
            channel=self.chat,
            is_thread=False,
            title="N",
            body=self._image(self.file),
        )
        self._delete(self.message)

        self._assert_served(self.file_url)
        self._assert_gone(self.inline_url)

    def test_a_draft_a_todo_and_a_template_keep_it(self):
        body = self._image(self.inline)
        group = ToDoGroup.objects.create(
            team=self.team, user=self.user, local_date=timezone.now().date()
        )
        holders = {
            "draft": lambda: ChatDraft.objects.create(
                user=self.user,
                channel=self.chat,
                body=body,
                expires_at=timezone.now() + timedelta(days=1),
            ),
            "to-do": lambda: ToDoItem.objects.create(group=group, title="T", notes=body),
            "note template": lambda: NoteTemplate.objects.create(
                team=self.team, name="N", body=body
            ),
            "task template": lambda: ProjectTaskTemplate.objects.create(
                team=self.team, project=self._project(), template_name="T", body=body
            ),
        }
        self._delete(self.message)
        for name, create in holders.items():
            with self.subTest(name):
                self._assert_gone(self.inline_url, self.user)
                row = create()
                self._assert_served(self.inline_url, self.user)
                row.delete()

    def test_a_draft_that_ended_does_not_keep_it(self):
        ChatDraft.objects.create(
            user=self.user,
            channel=self.chat,
            body=self._image(self.inline),
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        self._delete(self.message)

        self._assert_gone(self.inline_url, self.user)

    # ---- a message that moved --------------------------------------------

    def test_a_message_that_moved_and_was_then_deleted(self):
        new = self._chat(self.user2)
        MessageMovedAway.objects.create(
            channel=self.chat, message_id=self.message.pk, inline_files=[self.inline]
        )
        Message.objects.filter(pk=self.message.pk).update(channel=new)
        self.message.refresh_from_db()
        self._assert_served(self.inline_url, self.user2)
        self._assert_served(self.file_url, self.user2)

        self._delete(self.message)

        self._assert_gone(self.inline_url)
        self._assert_gone(self.file_url)

    def test_an_older_name_the_move_did_not_bring_along(self):
        path = f"chats/{self.chat.id}/inline/{uuid.uuid4()}-plan.png"
        url = _write(path)
        moved = self._message(self.chat, self._image(path))
        new = self._chat(self.user2)
        record_moved_away(self.chat.pk, [moved])
        Message.objects.filter(pk=moved.pk).update(channel=new)
        moved.refresh_from_db()
        self._assert_served(url)

        self._delete(moved)

        self._assert_gone(url)

    # ---- what it costs, and what it leaves alone -------------------------

    def test_a_file_of_a_message_that_exists_costs_what_it_did(self):
        self.as_user()
        for url in (self.file_url, self.inline_url):
            # The session's two, then the message (or the record of its picture) and the chat.
            with self.subTest(url), self.assertNumQueries(4):
                self.client.get(url)

    def test_a_file_of_a_deleted_message_costs_a_bounded_search(self):
        self._delete(self.message)
        self.as_user()
        for url, queries in ((self.file_url, 15), (self.inline_url, 17)):
            with self.subTest(url), self.assertNumQueries(queries):
                self.client.get(url)

    def test_a_file_that_is_not_there_is_not_searched_for(self):
        self.as_user()
        with self.assertNumQueries(4):
            res = self.client.get(f"/media/chats/{self.chat.id}/messages/{uuid.uuid4()}/x.png")
        self.assertEqual(res.status_code, 404)

    def test_a_delete_is_not_reported_as_a_move(self):
        since = (timezone.now() - timedelta(minutes=1)).isoformat()
        self._delete(self.message)

        self.client.force_authenticate(user=self.user2)
        res = self.client.get(f"/api/v3/channels/{self.chat.id}/messages/", {"since": since})

        self.assertEqual(res.data["data"]["deletes"], [])

    def test_a_message_without_a_picture_leaves_no_record(self):
        self._delete(self._message(self.chat, [{"type": "paragraph", "content": []}]))

        self.assertFalse(MessageMovedAway.objects.exists())
