"""MIP-3509: `repair_status_comments` rewrites stored status-change comments so their references and
web links read like the ones posted today.

The rows are built as the old code stored them (one literal text piece, a trailing empty paragraph)
with the thread mirror written by the live writer. Nothing is notified, nothing shows as edited, a
second run writes nothing, and `--restore` puts the old values back.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import Activity, Message
from origin.models.common.team_models import TeamMaster
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services.task_status_reason import post_status_change_comment
from origin.services.unified_writer import (
    soft_delete_task_comment_as_thread_reply,
    task_comment_message_uuid,
    write_task_comment_as_thread_reply,
)
from origin.tests.test_status_reason_references import PREFIX, ReferenceBase, shown

COMMAND = "repair_status_comments"


def paragraph(text, styles=None):
    content = [{"text": text, "type": "text", "styles": styles or {}}] if text else []
    return {
        "id": str(uuid.uuid4()),
        "type": "paragraph",
        "props": {"textColor": "default", "textAlignment": "left", "backgroundColor": "default"},
        "content": content,
        "children": [],
    }


class RepairBase(ReferenceBase):
    def setUp(self):
        super().setUp()
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        self.backup = os.path.join(folder, "backup.json")

    def old(self, reason, *, task=None, sender="me", mirror=True, styles=None, text=None):
        """A status comment as it was stored before the reason's references were read."""
        task = task or self.task
        sender_id = self.user.id if sender == "me" else sender
        number = TaskComments.objects.filter(task=task).count() + 1
        body = [paragraph(text or PREFIX + reason, styles), paragraph("")]
        comment = TaskComments.objects.create(
            task=task, sender_id=sender_id, comment_id=number, comment_body=body
        )
        if mirror:
            written = write_task_comment_as_thread_reply(
                task_id=task.task_id,
                comment_id=number,
                sender_id=str(sender_id) if sender_id else None,
                body=body,
                project_id=task.project_id,
                bypass_flag=True,
            )
            self.assertIsNotNone(written)
        return comment

    def reference(self):
        return f"see [#x](task:{self.other.task_id}) and [PR](https://example.com/1)"

    def repaired_line(self):
        return PREFIX + "see {task:%s} and {link:https://example.com/1|PR}" % self.other.task_id

    def run_command(self, *args):
        out = StringIO()
        call_command(COMMAND, *args, stdout=out)
        return out.getvalue()

    def apply(self, path=None):
        return self.run_command("--apply", "--backup", path or self.backup)

    def restore(self):
        return self.run_command("--restore", self.backup)

    def mirror(self, comment):
        return Message.objects.get(
            id=task_comment_message_uuid(comment.task_id, comment.comment_id)
        )

    def state(self):
        """Every stored value a run could touch."""
        return (
            list(TaskComments.objects.order_by("pk").values()),
            list(Message.objects.order_by("pk").values()),
        )


class Report(RepairBase):
    def test_it_writes_nothing_and_prints_counts_and_ids_only(self):
        comment = self.old(self.reference())
        before = self.state()
        out = self.run_command()
        self.assertEqual(self.state(), before)
        self.assertIn("Comments matched: 1 on 1 task(s)", out)
        self.assertIn("comments to rewrite: 1 on 1 task(s)", out)
        self.assertIn("thread copies to rewrite: 1", out)
        self.assertIn(f"task {comment.task_id} comment {comment.comment_id}", out)
        for text in ("Status:", "see", "example.com", "The other task"):
            self.assertNotIn(text, out)
        self.assertFalse(os.path.exists(self.backup))

    def test_comments_without_references_and_new_comments_are_not_matched(self):
        self.old("merged, nothing else")
        self.old("", text=f"Plain comment about [#x](task:{self.other.task_id})")
        self.post(self.reference())
        self.assertIn("Comments matched: 0 on 0 task(s)", self.run_command())


class Apply(RepairBase):
    def test_it_reads_like_a_comment_posted_today_in_both_places(self):
        comment = self.old(self.reference())
        old_block_id = comment.comment_body[0]["id"]
        new = self.post(self.reference())
        self.apply()
        comment.refresh_from_db()
        self.assertEqual(shown(comment), self.repaired_line())
        self.assertEqual(comment.comment_body[0]["content"], new.comment_body[0]["content"])
        self.assertEqual(comment.comment_body[0]["id"], old_block_id)
        self.assertEqual(comment.comment_body[1]["content"], [])
        mirror = self.mirror(comment)
        self.assertEqual(mirror.body, comment.comment_body)
        new_mirror = self.mirror(new)
        self.assertEqual(mirror.body_text, new_mirror.body_text)

    def test_nothing_shows_as_edited_and_open_apps_get_the_thread_copy(self):
        comment = self.old(self.reference())
        mirror = self.mirror(comment)
        self.apply()
        after = TaskComments.objects.get(pk=comment.pk)
        self.assertEqual(after.ts_updated_at, comment.ts_updated_at)
        self.assertEqual(after.ts_sent_at, comment.ts_sent_at)
        copy = self.mirror(comment)
        self.assertIsNone(copy.edited_at)
        self.assertEqual(copy.ts_sent_at, mirror.ts_sent_at)
        self.assertEqual(copy.metadata, mirror.metadata)
        self.assertGreater(copy.ts_updated_at, mirror.ts_updated_at)

    def test_no_signal_notification_or_push(self):
        self.old(f"[@Other](user:{self.user2.id}) " + self.reference())
        history = TaskActivity.objects.count()
        notices = Activity.objects.count()
        with (
            mock.patch("django.db.models.signals.post_save.send") as saved,
            mock.patch("django.db.models.signals.pre_save.send") as saving,
            mock.patch("origin.services.realtime_push.push_task_comment") as push_comment,
            mock.patch("origin.services.realtime_push.push_message") as push_message,
            mock.patch("origin.services.webpush_dispatch.schedule_push_for_activities") as push,
        ):
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                self.apply()
        self.assertEqual(callbacks, [])
        for call in (saved, saving, push_comment, push_message, push):
            call.assert_not_called()
        self.assertEqual(TaskActivity.objects.count(), history)
        self.assertEqual(Activity.objects.count(), notices)
        self.assertNotIn("mention", repr([c.comment_body for c in TaskComments.objects.all()]))

    def test_a_second_apply_changes_nothing(self):
        self.old(self.reference())
        self.apply()
        before = self.state()
        with open(self.backup) as handle:
            saved = handle.read()
        for path in (self.backup, self.backup + ".2"):
            out = self.apply(path)
            self.assertIn("Nothing to write", out)
            self.assertEqual(self.state(), before)
        self.assertFalse(os.path.exists(self.backup + ".2"))
        with open(self.backup) as handle:
            self.assertEqual(handle.read(), saved)

    def test_apply_needs_a_backup_path(self):
        self.old(self.reference())
        before = self.state()
        with self.assertRaisesMessage(CommandError, "--backup"):
            self.run_command("--apply")
        self.assertEqual(self.state(), before)

    def test_an_existing_file_is_not_overwritten_and_nothing_is_written(self):
        self.old(self.reference())
        with open(self.backup, "w") as handle:
            handle.write("kept")
        before = self.state()
        with self.assertRaises(CommandError):
            self.apply()
        self.assertEqual(self.state(), before)
        with open(self.backup) as handle:
            self.assertEqual(handle.read(), "kept")

    def test_a_backup_that_cannot_be_saved_stops_the_run(self):
        self.old(self.reference())
        before = self.state()
        with self.assertRaises(CommandError):
            self.apply(os.path.join(self.backup, "no-such-folder", "b.json"))
        self.assertEqual(self.state(), before)

    def test_the_backup_is_for_the_owner_of_the_file_only(self):
        self.old(self.reference())
        self.apply()
        self.assertEqual(os.stat(self.backup).st_mode & 0o777, 0o600)

    def test_a_failure_while_writing_leaves_every_row_as_it_was(self):
        self.old(self.reference())
        self.old(self.reference())
        before = self.state()
        with mock.patch.object(
            Message.objects.all().__class__, "update", side_effect=RuntimeError("boom")
        ):
            with self.assertRaises(RuntimeError):
                self.apply()
        self.assertEqual(self.state(), before)

    def test_one_reference_is_read_once_per_writer(self):
        self.old(self.reference())
        with CaptureQueriesContext(connection) as one:
            self.run_command()
        for _ in range(4):
            self.old(self.reference())
        with CaptureQueriesContext(connection) as five:
            self.run_command()
        self.assertEqual(len(five.captured_queries), len(one.captured_queries))


class RowsAsTheyAre(RepairBase):
    def test_a_comment_whose_sender_is_gone_is_counted_and_left(self):
        self.old(self.reference(), sender=None)
        before = self.state()
        out = self.apply()
        self.assertIn("left, no sender: 1", out)
        self.assertEqual(self.state(), before)

    def test_a_deleted_comment_is_left_alone(self):
        comment = self.old(self.reference())
        TaskComments.objects.filter(pk=comment.pk).update(is_deleted=True)
        before = self.state()
        self.assertIn("Comments matched: 0", self.apply())
        self.assertEqual(self.state(), before)

    def test_a_reference_the_writer_can_no_longer_open_shows_its_label(self):
        hidden_project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Hidden plans",
            code="HID",
            owner=self.user2,
            project_system_user=self.user2,
        )
        hidden = TaskMaster.objects.create(
            team=self.team,
            project=hidden_project,
            reporter=self.user2,
            title="Secret title",
            status="Open",
            project_task_number=3,
        )
        comment = self.old(f"after [#the thing](task:{hidden.task_id})")
        kept = self.old(f"[@o](user:{self.user2.id}) " + self.reference())
        out = self.run_command()
        self.assertIn("a reference keeps its label only: 1", out)
        self.assertIn(f"comment {comment.comment_id} (label only)", out)
        self.assertNotIn(f"comment {kept.comment_id} (label only)", out)
        self.apply()
        comment.refresh_from_db()
        self.assertEqual(shown(comment), PREFIX + "after #the thing")
        self.assertEqual(self.mirror(comment).body, comment.comment_body)

    def test_a_comment_in_another_team_points_only_at_what_its_team_holds(self):
        team = TeamMaster.objects.create(team_name="Other team", owner=self.user)
        project = ProjectMaster.objects.create(
            team=team,
            project_name="Theirs",
            code="THR",
            owner=self.user,
            project_system_user=self.user,
        )
        own = TaskMaster.objects.create(
            team=team,
            project=project,
            reporter=self.user,
            title="Theirs",
            status="Open",
            project_task_number=1,
        )
        comment = self.old(
            f"[#a](task:{self.other.task_id}) [#b](task:{own.task_id})", task=own, mirror=False
        )
        self.apply()
        comment.refresh_from_db()
        self.assertEqual(shown(comment), PREFIX + "#a {task:%s}" % own.task_id)

    def test_a_row_that_would_read_the_same_is_not_written(self):
        comment = self.old("after #ZZZ-9")
        before = self.state()
        out = self.apply()
        self.assertIn("left, would read the same: 1", out)
        self.assertEqual(self.state(), before)
        self.assertEqual(comment.comment_body, TaskComments.objects.get().comment_body)

    def test_a_styled_line_is_left(self):
        self.old(self.reference(), styles={"bold": True})
        before = self.state()
        self.assertIn("left, styled text: 1", self.apply())
        self.assertEqual(self.state(), before)

    def test_a_comment_without_a_thread_copy_is_still_repaired(self):
        comment = self.old(self.reference(), mirror=False)
        out = self.apply()
        self.assertIn("no thread copy to rewrite: 1", out)
        comment.refresh_from_db()
        self.assertEqual(shown(comment), self.repaired_line())
        self.assertFalse(Message.objects.filter(metadata__taskCommentId=1).exists())

    def test_a_deleted_thread_copy_stays_deleted(self):
        comment = self.old(self.reference())
        soft_delete_task_comment_as_thread_reply(
            task_id=comment.task_id, comment_id=comment.comment_id
        )
        copy = self.mirror(comment)
        self.apply()
        self.assertEqual(
            (self.mirror(comment).body, self.mirror(comment).ts_updated_at),
            (copy.body, copy.ts_updated_at),
        )

    def test_a_thread_copy_with_other_words_keeps_them(self):
        comment = self.old(self.reference())
        other = [paragraph("Status: Open → Closed: rewritten in the thread")]
        Message.objects.filter(id=self.mirror(comment).id).update(body=other)
        out = self.apply()
        self.assertIn("thread copy says something else: 1", out)
        self.assertEqual(self.mirror(comment).body, other)


class Restore(RepairBase):
    def test_it_puts_the_old_values_back(self):
        first = self.old(self.reference())
        second = self.old(self.reference(), mirror=False)
        comments, messages = self.state()
        self.apply()
        repaired_at = self.mirror(first).ts_updated_at
        out = self.restore()
        self.assertIn("comments put back: 2", out)
        self.assertIn("thread copies put back: 1", out)
        after_comments, after_messages = self.state()
        self.assertEqual(after_comments, comments)
        for row in (*messages, *after_messages):
            row.pop("ts_updated_at")  # moves, so open apps read the old text again
        self.assertEqual(after_messages, messages)
        self.assertGreater(self.mirror(first).ts_updated_at, repaired_at)
        second.refresh_from_db()
        self.assertEqual(shown(second), PREFIX + self.reference())

    def test_a_row_changed_since_the_repair_is_left(self):
        comment = self.old(self.reference())
        self.apply()
        mine = [paragraph("edited afterwards")]
        TaskComments.objects.filter(pk=comment.pk).update(comment_body=mine)
        out = self.restore()
        self.assertIn("comments put back: 0", out)
        self.assertIn("left, changed since: 1", out)
        self.assertEqual(TaskComments.objects.get(pk=comment.pk).comment_body, mine)
        self.assertEqual(
            self.mirror(comment).body[0]["content"][0]["text"], PREFIX + self.reference()
        )

    def test_a_second_restore_changes_nothing(self):
        self.old(self.reference())
        self.apply()
        self.restore()
        before = self.state()
        out = self.restore()
        self.assertIn("comments put back: 0", out)
        self.assertEqual(self.state(), before)

    def test_restore_takes_no_other_option_and_needs_a_readable_file(self):
        for args in (
            ("--restore", self.backup, "--apply"),
            ("--restore", self.backup),
        ):
            with self.subTest(args=args[2:]), self.assertRaises(CommandError):
                self.run_command(*args)

    def test_the_backup_holds_the_old_values(self):
        comment = self.old(self.reference())
        old_body = comment.comment_body
        self.apply()
        with open(self.backup) as handle:
            data = json.load(handle)
        self.assertEqual(data["comments"][0]["old"], old_body)
        self.assertEqual(data["messages"][0]["old"], old_body)


class Posting(RepairBase):
    def test_the_helper_used_above_matches_the_live_path(self):
        """Guards the fixtures: the line the live code posts today is the one the repair writes."""
        with self.captureOnCommitCallbacks(execute=True):
            comment = post_status_change_comment(
                task_id=self.task.task_id,
                actor_id=str(self.user.id),
                old="Open",
                new="Closed",
                reason=self.reference(),
            )
        self.assertEqual(shown(comment), self.repaired_line())
