"""Deleting a reported item (MIP-3629): exactly that item, by who may answer, while it is open."""

import json
import uuid
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.models.common.content_report_models import ContentReport, ContentReportText
from origin.models.common.security_event_models import SecurityEvent
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.skills.skill_models import Skill
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskComments
from origin.services import content_reports, task_card_post, unified_writer
from origin.services.unified_writer import task_comment_message_uuid
from origin.tests.test_report_and_block import REPORTS, Base, paragraph


class DeleteBase(Base):
    def delete(self, user, report):
        return self.call(user, "post", f"{REPORTS}{report.pk}/delete-item/", {})

    def gone(self, message):
        message.refresh_from_db()
        return message.deleted_at is not None and message.body == [] and message.body_text == ""

    def report(self, item, user=None, **extra):
        res = self.send(user or self.mika, item, **extra)
        self.assertEqual(res.status_code, 201, res.data)
        return ContentReport.objects.get(pk=res.data["report"]["id"])

    def comment(self, text="Idiot", comment_id=3):
        return TaskComments.objects.create(
            task=self.task,
            sender=self.viktor,
            comment_id=comment_id,
            comment_body=paragraph(text),
        )

    def note(self, **extra):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.viktor, title="List", body=paragraph("Rude"), **extra
        )
        NotePermissionMaster.objects.create(
            team=self.team, user=self.mika, note_type=1, note_id=note.note_id, role_id=1
        )
        return note

    def note_report(self, note):
        return self.report({"kind": "note", "noteType": 1, "noteId": note.note_id})


class WhoMayDeleteTests(DeleteBase):
    def test_an_editor_deletes_the_reported_message_and_nothing_else(self):
        before, message, after = self.message(text="a"), self.message(), self.message(text="b")
        report = self.report_message(message=message)

        res = self.delete(self.editor, report)

        self.assertEqual(res.status_code, 200, res.data)
        data = res.data["report"]
        self.assertEqual(
            (data["status"], data["outcome"], data["canDeleteItem"]),
            ("answered", "item_deleted", False),
        )
        self.assertEqual(data["answeredBy"]["name"], "editor")
        self.assertIn("useless", data["copy"]["text"])
        self.assertTrue(self.gone(message))
        self.assertFalse(self.gone(before))
        self.assertFalse(self.gone(after))

    def test_who_cannot_answer_cannot_delete(self):
        message = self.message()
        report = self.report_message(message=message)
        missing = self.call(self.mika, "post", f"{REPORTS}{uuid.uuid4()}/delete-item/", {})
        self.assertEqual(missing.status_code, 404)
        for user in (self.mika, self.viktor, self.outsider, self.support):
            res = self.delete(user, report)
            self.assertEqual((res.status_code, res.data), (404, missing.data), user.username)
        self.assertFalse(self.gone(message))

    def test_a_manager_the_report_is_about_cannot_delete(self):
        message = self.message()
        report = self.report_message(message=message)
        TeamMembers.objects.filter(attendee=self.viktor).update(member_role="editor")
        self.assertEqual(self.delete(self.viktor, report).status_code, 404)
        TeamMaster.objects.filter(pk=self.team.pk).update(owner=self.viktor)
        self.assertEqual(self.delete(self.viktor, report).status_code, 404)
        self.assertFalse(self.gone(message))

    def test_a_report_for_support_is_deleted_from_by_support_only(self):
        message = self.message()
        report = self.report_message(message=message, toSupport=True)
        for user in (self.owner, self.editor):
            self.assertEqual(self.delete(user, report).status_code, 404)
        self.assertEqual(self.delete(self.support, report).status_code, 200)
        self.assertTrue(self.gone(message))

    def test_an_answered_report_gives_no_right_to_delete(self):
        message = self.message()
        report = self.report_message(message=message)
        content_reports.answer(self.editor, report.pk, "kept")
        for user in (self.editor, self.owner):
            res = self.delete(user, report)
            self.assertEqual((res.status_code, res.data["code"]), (409, "already_answered"))
        self.assertFalse(self.gone(message))

    def test_the_body_cannot_name_another_item(self):
        message, other = self.message(), self.message(text="other")
        report = self.report_message(message=message)
        self.call(
            self.editor,
            "post",
            f"{REPORTS}{report.pk}/delete-item/",
            {"item": self.item(other), "messageId": str(other.pk), "kind": "message"},
        )
        self.assertTrue(self.gone(message))
        self.assertFalse(self.gone(other))

    def test_an_item_that_is_in_another_team_now_is_left_alone(self):
        message = self.message()
        report = self.report_message(message=message)
        other_team = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.outsider
        )
        Channel.objects.filter(pk=self.channel.pk).update(team=other_team)
        res = self.delete(self.editor, report)
        self.assertEqual((res.status_code, res.data["code"]), (409, "item_moved"))
        report.refresh_from_db()
        self.assertEqual(report.status, "open")
        self.assertFalse(self.gone(message))

    def test_with_the_switch_off_nothing_is_deleted(self):
        message = self.message()
        report = self.report_message(message=message)
        with override_settings(REPORT_AND_BLOCK_ENABLED=False):
            self.assertEqual(self.delete(self.editor, report).status_code, 404)
        self.assertFalse(self.gone(message))


class WhatIsDeletedTests(DeleteBase):
    def test_a_reply_counts_its_parent_down(self):
        parent = self.message(text="Question")
        reply = self.message()
        Message.objects.filter(pk=parent.pk).update(reply_count=2)
        Message.objects.filter(pk=reply.pk).update(parent=parent, thread_root=parent)
        self.delete(self.editor, self.report_message(message=reply))
        parent.refresh_from_db()
        self.assertEqual((self.gone(reply), parent.reply_count), (True, 1))

    def test_a_task_comment_with_its_row_in_the_project_chat(self):
        channel = Channel.objects.get(kind=ChannelKind.PM, legacy_chat_id=self.project.project_id)
        for user in (self.mika, self.viktor):
            ChannelMember.objects.get_or_create(channel=channel, user=user)
        for start, comment_id in (("task", 3), ("chat", 4)):
            comment = self.comment(comment_id=comment_id)
            unified_writer.write_task_comment_as_thread_reply(
                task_id=self.task.task_id,
                comment_id=comment_id,
                sender_id=str(self.viktor.pk),
                body=comment.comment_body,
                bypass_flag=True,
            )
            mirror = Message.objects.get(
                pk=task_comment_message_uuid(self.task.task_id, comment_id)
            )
            by_task = self.report(
                {"kind": "task_comment", "taskId": self.task.task_id, "commentId": comment_id}
            )
            by_chat = self.report_message(self.mika, mirror)

            res = self.delete(self.editor, by_task if start == "task" else by_chat)

            self.assertEqual(res.status_code, 200, (start, res.data))
            comment.refresh_from_db()
            self.assertEqual((comment.is_deleted, comment.comment_body), (True, []), start)
            self.assertTrue(self.gone(mirror), start)
            for report in (by_task, by_chat):
                report.refresh_from_db()
                self.assertEqual(report.outcome, "item_deleted", start)
            history = TaskActivity.objects.filter(
                task=self.task,
                action_type=TaskActivityActionType.COMMENT_DELETED,
                metadata__commentId=comment_id,
            )
            self.assertEqual([a.actor for a in history], [self.editor], start)

    def test_a_message_that_only_claims_to_be_a_comment(self):
        comment = self.comment()
        root, message = self.message(text="root"), self.message()
        Message.objects.filter(pk=message.pk).update(
            task=self.task,
            is_thread_reply=True,
            parent=root,
            thread_root=root,
            metadata={"taskCommentId": comment.comment_id},
        )
        self.delete(self.editor, self.report_message(message=message))
        comment.refresh_from_db()
        self.assertEqual((self.gone(message), comment.is_deleted), (True, False))

    def test_the_tasks_history_does_not_name_genos_support(self):
        # Also when they are an editor of the team: they answer for Genos here.
        TeamMembers.objects.create(team=self.team, attendee=self.support, member_role="editor")
        self.comment()
        report = self.report(
            {"kind": "task_comment", "taskId": self.task.task_id, "commentId": 3}, toSupport=True
        )
        self.assertEqual(self.delete(self.support, report).status_code, 200)
        row = TaskActivity.objects.get(
            task=self.task, action_type=TaskActivityActionType.COMMENT_DELETED
        )
        self.assertIsNone(row.actor)

    def test_a_note_and_not_the_one_below_it(self):
        note = self.note()
        below = self.note(parent_note_id=note.note_id)
        # The note below is indexed again, for its author alone.
        report = self.note_report(note)
        with mock.patch("origin.services.note_delete.refresh_personal_notes") as refresh:
            with self.captureOnCommitCallbacks() as after:
                res = self.delete(self.owner, report)
            refresh.assert_not_called()  # not before the deletion has committed
            for callback in after:
                callback()
        refresh.assert_called_once_with({below.note_id})
        self.assertEqual(res.status_code, 200, res.data)
        below.refresh_from_db()
        self.assertIsNone(below.parent_note_id)
        self.assertEqual(
            list(PersonalNoteMaster.objects.values_list("note_id", flat=True)), [below.note_id]
        )

    def test_a_note_without_a_team(self):
        note = self.note()
        PersonalNoteMaster.objects.filter(pk=note.pk).update(team=None)
        report = self.note_report(note)
        self.assertEqual((report.team, report.audience), (None, "support"))
        self.assertEqual(self.delete(self.support, report).status_code, 200)
        self.assertFalse(PersonalNoteMaster.objects.filter(pk=note.pk).exists())

    def in_the_project_chat(self, body):
        """A message of Viktor's in the project's chat that names the task."""
        chat = Channel.objects.get(kind=ChannelKind.PM, legacy_chat_id=self.task.project_id)
        message = self.message(channel=chat)
        Message.objects.filter(pk=message.pk).update(task=self.task, body=body)
        report = ContentReport.objects.create(
            team=self.team,
            reporter=self.mika,
            reported_user=self.viktor,
            kind="message",
            item_key=str(message.pk),
            reason="spam",
            audience="team",
        )
        ContentReportText.objects.create(report=report, note="", item_copy="{}")
        return report

    def can_delete(self, report):
        return self.call(self.editor, "get", f"{REPORTS}{report.pk}/").data["report"][
            "canDeleteItem"
        ]

    def test_a_tasks_card_is_not_deleted_without_its_task(self):
        parts = task_card_post.header_parts(self.task.task_id, language_of=self.viktor.pk)
        report = self.in_the_project_chat(parts[0])
        self.assertIs(self.can_delete(report), False)
        res = self.delete(self.editor, report)
        self.assertEqual((res.status_code, res.data["code"]), (409, "cannot_delete"))
        self.assertIsNone(Message.objects.get(pk=report.item_key).deleted_at)

    def test_a_message_that_only_names_a_task_is_no_card(self):
        elsewhere = self.message()
        parts = task_card_post.header_parts(self.task.task_id, language_of=self.viktor.pk)
        Message.objects.filter(pk=elsewhere.pk).update(task=self.task, body=parts[0])
        for report in (
            self.in_the_project_chat(paragraph("Idiot")),
            self.report_message(message=elsewhere),
        ):
            self.assertIs(self.can_delete(report), True)
            self.assertEqual(self.delete(self.editor, report).status_code, 200)
            self.assertIsNotNone(Message.objects.get(pk=report.item_key).deleted_at)

    def test_the_text_of_a_skill_is_refused_and_the_report_stays_open(self):
        note = self.note()
        report = self.note_report(note)
        Skill.objects.create(team=self.team, owner=self.viktor, slug="s", note_id=note.note_id)
        res = self.delete(self.editor, report)
        self.assertEqual((res.status_code, res.data["code"]), (409, "cannot_delete"))
        report.refresh_from_db()
        self.assertEqual(report.status, "open")

    def test_a_person_is_not_an_item_to_delete(self):
        report = self.report(
            {"kind": "person", "teamId": str(self.team.team_id), "userId": str(self.viktor.pk)}
        )
        page = self.call(self.editor, "get", f"{REPORTS}{report.pk}/").data["report"]
        self.assertIs(page["canDeleteItem"], False)
        res = self.delete(self.editor, report)
        self.assertEqual((res.status_code, res.data["code"]), (409, "cannot_delete"))
        self.viktor.refresh_from_db()
        self.assertFalse(self.viktor.is_deleted)

    def test_an_item_that_is_gone_already_closes_the_report(self):
        deleted, erased = self.message(), self.message()
        reports = [self.report_message(message=m) for m in (deleted, erased)]
        when = timezone.now()
        Message.objects.filter(pk=deleted.pk).update(deleted_at=when)
        Message.objects.filter(pk=erased.pk).delete()
        for report in reports:
            res = self.delete(self.editor, report)
            self.assertEqual(
                (res.status_code, res.data["report"]["outcome"]), (200, "item_deleted")
            )
            event = SecurityEvent.objects.get(action="report.answered", target_id=str(report.pk))
            self.assertEqual(event.metadata, {"outcome": "item_deleted", "item": "already_gone"})
        deleted.refresh_from_db()
        self.assertEqual(deleted.deleted_at, when)


class OtherReportsTests(DeleteBase):
    def test_other_reports_of_the_item_close_with_it_unless_they_are_supports(self):
        ben, ann = self.person("ben"), self.person("ann")
        for user in (ben, ann):
            ChannelMember.objects.create(channel=self.channel, user=user)
        message = self.message()
        first = self.report_message(message=message)
        second = self.report_message(ben, message)
        for_support = self.report_message(ann, message, toSupport=True)
        elsewhere = self.report_message()

        self.assertEqual(self.delete(self.editor, second).status_code, 200)

        def state(report):
            report.refresh_from_db()
            return report.outcome

        self.assertEqual(
            [state(r) for r in (first, second, for_support, elsewhere)],
            ["item_deleted", "item_deleted", "", ""],
        )
        self.assertEqual(self.delete(self.support, for_support).status_code, 200)
        self.assertEqual(state(for_support), "item_deleted")

    def test_a_managers_own_report_of_it_stays_open(self):
        ChannelMember.objects.create(channel=self.channel, user=self.editor)
        message = self.message()
        own = self.report_message(self.editor, message)
        self.delete(self.editor, self.report_message(message=message))
        own.refresh_from_db()
        self.assertEqual(own.status, "open")

    def test_each_is_logged_with_who_and_without_a_word(self):
        ben = self.person("ben")
        ChannelMember.objects.create(channel=self.channel, user=ben)
        message = self.message(text="secret-text")
        with self.assertLogs("origin", level="INFO") as logs:
            reports = [
                self.report_message(u, message, note="secret-note") for u in (self.mika, ben)
            ]
            self.delete(self.editor, reports[0])
        events = SecurityEvent.objects.filter(action="report.answered")
        self.assertEqual({e.target_id for e in events}, {str(r.pk) for r in reports})
        self.assertEqual({str(e.actor_id) for e in events}, {str(self.editor.pk)})
        stored = json.dumps(list(events.values()), default=str) + "\n".join(logs.output)
        for word in ("secret", "viktor", "mika", str(self.viktor.pk)):
            self.assertNotIn(word, stored)
        self.assertEqual(ContentReportText.objects.count(), 2)
