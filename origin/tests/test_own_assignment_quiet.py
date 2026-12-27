"""A task made for oneself is not announced (MIP-4141).

The create form files a row in the Activity feed for it, and that row was pushed and mailed as
"Ken assigned you a task" to Ken, while the open page said nothing. A task the person's own AI app
makes for them files no such row: the group "What my AI apps do" has a switch for it.
"""

from unittest import mock

from origin.models.chat.unified_models import ActivityType
from origin.models.common.notification_models import Activity
from origin.services import webpush_dispatch

from .test_task_card_app import AppBase


class OwnAssignmentTests(AppBase):
    def announced(self, make):
        """The rows `make` hands to the push dispatcher and to the e-mail queue."""
        pushed, mailed = [], []

        def queued(kind, _dispatch, rows, *_):
            if kind == "activities":
                pushed.extend(rows)

        with (
            mock.patch.object(webpush_dispatch, "_off_request", side_effect=queued),
            mock.patch(
                "origin.services.email_enqueue.enqueue_email_for_activities",
                side_effect=mailed.extend,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            make()
        return (
            [str(row.recipient_id) for row in pushed],
            [str(row.recipient_id) for row in mailed],
        )

    def finish_the_form(self, assignee):
        """The create form: a scaffold row, which its save makes the task."""
        task = self._quick_add(is_init_task=True, title="Draft")
        payload = self._payload(assignee=str(assignee.id), task_id=task.task_id, title="Write it")
        return self.announced(
            lambda: self.assertEqual(
                self.client.put("/api/v2/task/", payload, format="json").status_code, 200
            )
        )

    def test_a_task_made_for_oneself_is_in_the_feed_and_nowhere_else(self):
        self.assertEqual(self.finish_the_form(self.user), ([], []))

        row = Activity.objects.get(recipient=self.user)
        self.assertEqual(
            (row.activity_type, row.meta), (ActivityType.MENTION, {"taskAssign": True})
        )

    def test_one_made_for_somebody_else_is_announced(self):
        them = str(self.user2.id)
        self.assertEqual(self.finish_the_form(self.user2), ([them], [them]))

    def test_one_the_persons_own_ai_app_makes_for_them_files_no_row(self):
        made = self.announced(lambda: self._create(assignee_id=str(self.user.id)))

        self.assertEqual(made, ([], []))
        self.assertFalse(Activity.objects.filter(recipient=self.user).exists())
