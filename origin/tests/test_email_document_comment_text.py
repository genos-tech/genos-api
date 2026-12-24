"""The notification email of a comment on a note or a task body names who commented and where,
never what the comment says (MIP-3593).

Such a comment lives in the editor's document, not in a table of this service, so the send check
(`services/email_send_access`) cannot read what has become of it by the time the tick runs. The
activity row keeps the comment's first line for the app's feed (`meta.firstLineContent`); the
email is built without it. A test here failing means the email has started to quote the comment:
the send check then has to ask the document about it first.

The fixtures are `test_email_send_read_rule`'s: `self.user` writes, `self.assignee` holds
`self.held`, `self.colleague` is on the project.
"""

from __future__ import annotations

from unittest import mock

from django.core import mail

from origin.models.chat.unified_models import Activity, ChannelKind
from origin.models.common.notification_models import EmailNotificationEvent
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.services.note_comment_notify import notify_note_comment
from origin.tests.test_email_send_read_rule import SENT, SURFACE, SURFACE_COMMENT, SendBase
from origin.views.utils.note_role import NOTE_TYPE_PERSONAL, ROLE_OWNER

WORDS = "quartz zebra figures"


class DocumentCommentEmailTextTests(SendBase):
    def note(self, *readers):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="Plan", body=[]
        )
        for person in (self.user, *readers):
            NotePermissionMaster.objects.create(
                team=self.team,
                user=person,
                note_id=note.note_id,
                note_type=NOTE_TYPE_PERSONAL,
                role_id=ROLE_OWNER,
            )
        return note

    def note_meta(self, note):
        """What genos-sockets files for a comment on a personal note."""
        return {
            "firstLineContent": WORDS,
            "noteId": note.note_id,
            "noteType": NOTE_TYPE_PERSONAL,
            "noteTitle": note.title,
            "isComment": True,
        }

    def body_meta(self, task):
        """The same for a comment on a task's body."""
        return {**self.meta(task), "firstLineContent": WORDS, "isComment": True}

    def file(self, url, surface_type, meta, **data):
        self.authenticate(self.user)
        res, _, _ = self.fan_out(
            lambda: self.client.post(
                url,
                {"surface_type": surface_type, "team_id": self.team_id, "meta": meta, **data},
                format="json",
            )
        )
        self.assertEqual(res.status_code, 201, res.content)

    def assert_sent_without_the_words(self, person, title, rows=1):
        # The words are on the activity rows, so the emails had them to take.
        stored = Activity.objects.filter(recipient=person)
        self.assertEqual([a.meta["firstLineContent"] for a in stored], [WORDS] * rows)

        queued = EmailNotificationEvent.objects.filter(user=person)
        self.assertEqual([(r.status, r.title) for r in queued], [(SENT, title)] * rows)
        for row in queued:
            self.assertNotIn(WORDS, f"{row.title}\n{row.body}\n{row.url}")

        (sent,) = [m for m in mail.outbox if m.to == [person.email]]
        parts = [sent.subject, sent.body, *(content for content, _ in sent.alternatives)]
        self.assertGreater(len(parts), 2)  # the HTML part is there to be checked
        for part in parts:
            self.assertNotIn(WORDS, part)

    def test_a_comment_on_a_note(self):
        note = self.note(self.colleague)
        self.wants(self.colleague, "comments")

        self.file(SURFACE_COMMENT, 6, self.note_meta(note), entity_key="comment-participant:note-1")
        self.tick()

        self.assert_sent_without_the_words(self.colleague, f"{self.user.username} commented")

    def test_a_mention_in_a_comment_on_a_note(self):
        note = self.note(self.colleague)

        self.file(
            SURFACE,
            6,
            self.note_meta(note),
            entity_key="comment:note-2",
            newly_mentioned_user_ids=[str(self.colleague.id)],
        )
        self.tick()

        self.assert_sent_without_the_words(
            self.colleague, f"{self.user.username} mentioned you in a comment"
        )

    def test_a_comment_an_ai_app_writes_on_a_note(self):
        note = self.note(self.colleague)
        self.wants(self.colleague, "comments")

        with mock.patch("origin.services.realtime_push.push_activities"):
            _, _, emails = self.fan_out(
                lambda: notify_note_comment(
                    note,
                    note_type=NOTE_TYPE_PERSONAL,
                    actor_id=str(self.user.id),
                    comment_id="note-3",
                    text=WORDS,
                )
            )
        self.assertEqual(len(emails[str(self.colleague.id)]), 1)
        self.tick()

        self.assert_sent_without_the_words(self.colleague, f"{self.user.username} commented")

    def file_both(self, surface_type, meta, key):
        """A comment that reaches `self.colleague` and one that mentions them."""
        self.file(SURFACE_COMMENT, surface_type, meta, entity_key=f"comment-participant:{key}")
        self.file(
            SURFACE,
            surface_type,
            meta,
            entity_key=f"comment:{key}-mention",
            newly_mentioned_user_ids=[str(self.colleague.id)],
        )

    def assert_both_sent_without_the_words(self):
        who = self.user.username
        rows = EmailNotificationEvent.objects.filter(user=self.colleague).order_by("ts_created_at")
        self.assertEqual(
            [(r.status, r.title) for r in rows],
            [(SENT, f"{who} commented"), (SENT, f"{who} mentioned you in a comment")],
        )
        (sent,) = [m for m in mail.outbox if m.to == [self.colleague.email]]
        for part in (sent.subject, sent.body, *(content for content, _ in sent.alternatives)):
            self.assertNotIn(WORDS, part)

    def test_comments_on_a_task_note(self):
        note = TaskNoteMaster.objects.create(
            team=self.team, project=self.project, task=self.task, owner=self.user, title="Spec"
        )
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user, note_type=2, note_id=note.note_id, role_id=ROLE_OWNER
        )
        self.wants(self.colleague, "comments")

        self.file_both(
            7,
            {
                **self.note_meta(note),
                "noteType": 2,
                "taskId": self.task.task_id,
                "projectId": self.project.project_id,
            },
            "task-note",
        )
        self.tick()

        self.assert_both_sent_without_the_words()

    def test_comments_on_a_chat_note(self):
        channel = self.chat(self.colleague)
        note = ChatNoteMaster.objects.create(
            team=self.team,
            owner=self.user,
            chat_type=ChannelKind.GM,
            channel=channel,
            is_thread=False,
            title="Minutes",
            body=[],
        )
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user, note_type=3, note_id=note.note_id, role_id=ROLE_OWNER
        )
        self.wants(self.colleague, "comments")

        self.file_both(8, {**self.note_meta(note), "noteType": 3}, "chat-note")
        self.tick()

        self.assert_both_sent_without_the_words()

    def test_a_comment_on_a_task_body(self):
        self.wants(self.assignee, "comments")

        self.file(
            SURFACE_COMMENT, 5, self.body_meta(self.held), entity_key="comment-participant:body-1"
        )
        self.tick()

        self.assert_sent_without_the_words(self.assignee, f"{self.user.username} commented")

    def test_a_mention_in_a_comment_on_a_task_body(self):
        self.file(
            SURFACE,
            5,
            self.body_meta(self.task),
            entity_key="comment:body-2",
            newly_mentioned_user_ids=[str(self.colleague.id), str(self.member.id)],
        )
        self.tick()

        # A member of the project, and a teammate who cannot open the task (the minimal card).
        who = self.user.username
        self.assert_sent_without_the_words(self.colleague, f"{who} mentioned you in a comment")
        self.assert_sent_without_the_words(
            self.member, f"{who} mentioned you in a task you can't open"
        )
