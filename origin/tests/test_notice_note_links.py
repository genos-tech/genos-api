"""MIP-4310: a notification of a mention in a chat's note, or in a project note that belongs to
no task, opens that note."""

from django.test import SimpleTestCase

from origin.models.chat.unified_models import Activity, Channel, ChannelKind, ChannelMember
from origin.models.common.team_models import TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.search_engine.agent.tools.body_mentions import notify_note_mentions
from origin.services.notice import _note_url
from origin.services.v3_activity import SURFACE_CHAT_NOTE, SURFACE_TASK_NOTE
from origin.views.utils.note_role import NOTE_TYPE_CHAT

from .test_base import BaseAPITestCase

CHAT = "00000000-0000-4000-8000-000000000022"
ROOT = "00000000-0000-4000-8000-000000000033"
NOTES = "/workspace/notes"


class NoteLinkTests(SimpleTestCase):
    def test_a_project_note_with_no_task(self):
        meta = {"noteId": 7, "projectId": 3}
        self.assertEqual(
            _note_url(meta, SURFACE_TASK_NOTE), f"{NOTES}/task/project/3/note/7"
        )
        self.assertEqual(
            _note_url({**meta, "taskId": 5}, SURFACE_TASK_NOTE),
            f"{NOTES}/task/project/3/task/5/note/7",
        )

    def test_a_note_of_a_chat_and_of_a_thread(self):
        meta = {"noteId": 7, "chatType": 2, "chatId": CHAT, "threadId": 0}
        self.assertEqual(
            _note_url(meta, SURFACE_CHAT_NOTE), f"{NOTES}/chat/gm/{CHAT}/thread/0/note/7"
        )
        self.assertEqual(
            _note_url({**meta, "chatType": 1, "threadId": ROOT}, SURFACE_CHAT_NOTE),
            f"{NOTES}/chat/dm/{CHAT}/thread/{ROOT}/note/7",
        )

    def test_what_names_no_chat_opens_the_start_page(self):
        good = {"noteId": 7, "chatType": 2, "chatId": CHAT}
        for bad in (
            {"chatType": None},
            {"chatType": 9},
            {"chatType": "gm"},
            {"chatId": None},
            {"chatId": "../../settings"},
            {"chatId": f"{CHAT}?x=1"},
            {"threadId": "../x"},
            {"noteId": None},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(_note_url({**good, **bad}, SURFACE_CHAT_NOTE), NOTES)


class AiAppChatNoteMentionTests(BaseAPITestCase):
    """The row an AI app's mention in a chat's note leaves carries the chat, so its link opens
    the note as the app's own rows do."""

    def test_the_row_names_the_chat(self):
        channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Ops", owner=self.user, is_private=True
        )
        other = CustomUser.objects.create_user(
            email="mika@example.com", username="mika", password="pw-123456-x"
        )
        TeamMembers.objects.create(team=self.team, attendee=other)
        for person in (self.user, other):
            ChannelMember.objects.create(channel=channel, user=person)
        note = ChatNoteMaster.objects.create(
            team=self.team,
            owner=self.user,
            chat_type=int(ChannelKind.GM),
            channel=channel,
            title="Colours",
            is_thread=False,
            body=[
                {
                    "type": "paragraph",
                    "content": [
                        {"type": "mention", "props": {"userId": str(other.id), "userName": "x"}}
                    ],
                }
            ],
        )

        notify_note_mentions(note, note_type=NOTE_TYPE_CHAT, actor_id=str(self.user.id))

        row = Activity.objects.get(recipient=other)
        self.assertEqual(
            _note_url(row.meta, row.surface_type),
            f"{NOTES}/chat/gm/{channel.id}/thread/0/note/{note.note_id}",
        )
