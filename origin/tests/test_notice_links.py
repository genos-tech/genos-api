"""Where a notification opens: a task comment opens the task at the comment, a reply its thread,
the same in the push and in the email (MIP-4127).

The message inside Genos already did that; the push and the email opened the project chat for
everyone who is in it. What a person may not open stays unlinked: those cases are pinned by
`test_nonmember_mention_card`, `test_mention_leftovers`, `test_task_row_rule` and
`test_reaction_row_of_a_holder`.

From `Cards`: `self.colleague` is on the project; `self.assignee` is not, and is the assignee of
`self.held`. `self.user` writes.
"""

from __future__ import annotations

from unittest import mock


from origin.models.chat.unified_models import Activity, ActivityType, Message
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services import webpush_dispatch
from origin.services.activity_minimal_card import NoticeLink, notice_links, task_links
from origin.services.webpush_dispatch import chat_id_of_url
from origin.tests.test_task_row_rule import Base


class NoticeLinks(Base):
    def setUp(self):
        super().setUp()
        self.cid = str(self.colleague.id)

    def comment_row(self, recipient, task=None, number=7, activity_type=ActivityType.THREAD_REPLY):
        """A stored row of comment `number` on `task`, with the comment's mirror under its card."""
        task = task or self.held
        return self.raw_row(
            self.channel,
            recipient,
            activity_type=activity_type,
            task_id=task.task_id,
            metadata={"taskCommentId": number},
            thread_root=self.card(task),
            is_thread_reply=True,
        )

    def other_project(self, **fields):
        return ProjectMaster.objects.create(
            team=self.team,
            project_name="Other",
            code="OTH",
            owner=self.user,
            project_system_user=self.user,
            **fields,
        )

    # -- a task comment ----------------------------------------------------------------------

    def test_every_kind_of_comment_row_opens_the_task_at_the_comment(self):
        for kind in (ActivityType.MENTION, ActivityType.THREAD_REPLY, ActivityType.REACTION):
            for who, chat_open in ((self.colleague, True), (self.assignee, False)):
                with self.subTest(kind=kind, who=who.username):
                    Message.objects.filter(channel=self.channel).delete()
                    row = self.comment_row(who, activity_type=kind)
                    self.assertEqual(
                        notice_links([row]),
                        {row.id: NoticeLink(f"{self.url}/comment/7", chat_open)},
                    )

    def test_the_feed_keeps_its_rule(self):
        """`meta.taskUrl` stays for the reader who has no chat to open, and names no comment."""
        member = self.comment_row(self.colleague)
        holder = self.raw_row(
            self.channel,
            self.assignee,
            task_id=self.held.task_id,
            metadata={"taskCommentId": 8},
            thread_root=member.message.thread_root,
            is_thread_reply=True,
        )

        self.assertEqual(task_links([member, holder]), {holder.id: self.url})

    def test_a_member_who_cannot_open_the_task_is_given_no_link_to_it(self):
        """The task moved to a project they are not on; its comments stayed in the old chat."""
        row = self.comment_row(self.colleague)
        TaskMaster.objects.filter(pk=self.held.pk).update(project=self.other_project())

        self.assertEqual(notice_links([row]), {})

    def test_a_member_of_both_projects_is_linked_to_where_the_task_is(self):
        row = self.comment_row(self.colleague)
        other = self.other_project()
        ProjectMembers.objects.create(team=self.team, project=other, attendee=self.colleague)
        TaskMaster.objects.filter(pk=self.held.pk).update(project=other)

        url = f"/workspace/tasks/project/{other.project_id}/task/{self.held.task_id}/comment/7"
        self.assertEqual(notice_links([row]), {row.id: NoticeLink(url, True)})

    def test_a_deleted_task_or_project_gives_no_link(self):
        row = self.comment_row(self.colleague)
        TaskMaster.objects.filter(pk=self.held.pk).update(is_deleted=True)
        self.assertEqual(notice_links([row]), {})

        TaskMaster.objects.filter(pk=self.held.pk).update(is_deleted=False)
        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)
        self.assertEqual(notice_links([row]), {})

    def test_the_cost_does_not_grow_with_the_rows(self):
        row = self.comment_row(self.colleague)
        copies = [
            Activity(
                team=self.team,
                recipient=self.colleague,
                activity_type=ActivityType.THREAD_REPLY,
                channel=self.channel,
                message=row.message,
            )
            for _ in range(5)
        ]
        for rows in ([row], copies):
            with self.assertNumQueries(2):
                self.assertEqual(len(notice_links(rows)), len(rows))

    def test_a_failed_check_keeps_the_notification(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(assignee=self.colleague)
        broken = "origin.services.activity_minimal_card._links_of"
        with mock.patch(broken, side_effect=RuntimeError("db down")):
            _, _, pushes, emails = self.comment_mention(self.task, [self.colleague])

        self.assertIn("/workspace/chat/pm/", pushes[self.cid]["url"])
        self.assertEqual(emails[self.cid][0].url, pushes[self.cid]["url"])

    def test_the_email_of_a_comment_is_still_sent_to_a_member(self):
        self.comment_mention(self.task, [self.colleague])

        self.tick()

        self.assert_sent(self.colleague)

    def test_a_member_can_still_answer_and_reads_where_it_happened(self):
        """Only who cannot open the chat is told nothing of it."""
        _, _, pushes, _ = self.comment_mention(self.held, [self.colleague, self.assignee])

        self.assertIsNotNone(pushes[self.cid]["message"])
        self.assertEqual(pushes[self.cid]["place"], self.channel.title or "")
        self.assertIsNone(pushes[self.aid]["message"])
        self.assertEqual(pushes[self.aid]["place"], "")

    # -- a reply in a thread -----------------------------------------------------------------

    def test_a_reply_in_a_thread_opens_the_thread(self):
        room = self.chat(self.colleague)
        root = Message.objects.create(
            channel=room, sender=self.colleague, seq=900, body=[], body_text="root"
        )
        thread = f"/workspace/chat/gm/{room.id}/thread/{root.id}"
        for mentions in ((), (self.colleague,)):
            with self.subTest(mentioned=bool(mentions)):
                _, pushes, emails = self.send(room, *mentions, parent=root)
                self.assertEqual(pushes[self.cid]["url"], thread)
                self.assertEqual({mail.url for mail in emails[self.cid]}, {thread})

        self.tick()

        self.assert_sent(self.colleague, rows=2)

    def test_a_reaction_to_a_reply_opens_the_thread_and_one_to_a_message_the_chat(self):
        room = self.chat(self.colleague)
        chat = f"/workspace/chat/gm/{room.id}"
        root = self.raw_row(room, self.colleague, activity_type=ActivityType.REACTION)
        reply = self.raw_row(
            room,
            self.colleague,
            activity_type=ActivityType.REACTION,
            thread_root=root.message,
            is_thread_reply=True,
        )

        self.assertEqual(webpush_dispatch._push_spec(root)["url"], chat)
        self.assertEqual(
            webpush_dispatch._push_spec(reply)["url"], f"{chat}/thread/{root.message_id}"
        )

    def test_a_reply_under_a_card_opens_the_thread_for_a_member(self):
        TaskMaster.objects.filter(pk=self.held.pk).update(reporter=self.colleague)
        card = self.card(self.held)

        _, pushes, _ = self.send(self.channel, parent=card)

        self.assertEqual(
            pushes[self.cid]["url"], f"/workspace/chat/pm/{self.channel.id}/thread/{card.id}"
        )

    def test_a_threads_address_still_names_its_chat(self):
        """The rule a waiting email of a plain message is held to when it is sent."""
        room = self.chat()
        chat = f"/workspace/chat/gm/{room.id}"

        self.assertEqual(chat_id_of_url(chat), room.id)
        self.assertEqual(chat_id_of_url(f"{chat}/thread/{room.id}"), room.id)
        for url in (
            "",
            "/workspace/chat",
            "/workspace/chat/gm/x",
            f"/workspace/notes/my/{room.id}",
        ):
            self.assertIsNone(chat_id_of_url(url))
