"""MIP-3926: one activity can be set back to not done, and the person's devices hear of it."""

from __future__ import annotations

import uuid
from unittest import mock

from django.test import override_settings

from origin.models.chat.unified_models import Activity
from origin.services import realtime_push
from origin.tests.test_activity_feed_tombstone import FeedBase


class ActivityReadFlagTests(FeedBase):
    def setUp(self):
        super().setUp()
        self.chat = self.group_chat(self.user, self.user2)
        self.row = self.activity(self.chat)
        patcher = mock.patch.object(realtime_push, "push_activity_read")
        self.push = patcher.start()
        self.addCleanup(patcher.stop)

    def put(self, body=None, row_id=None):
        url = f"/api/v3/activities/{row_id or self.row.id}/read/"
        if body is None:
            return self.client.put(url)
        return self.client.put(url, body, format="json")

    def is_read(self):
        return Activity.objects.get(pk=self.row.pk).is_read

    def test_done_then_not_done(self):
        for body in (None, {}, {"is_read": True}):
            Activity.objects.filter(pk=self.row.pk).update(is_read=False)
            self.assertEqual(self.put(body).json(), {"updated": 1})
            self.assertTrue(self.is_read())
        res = self.put({"is_read": False})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"updated": 1})
        self.assertFalse(self.is_read())

    def test_the_row_is_listed_as_unread_again(self):
        self.put()
        self.put({"is_read": False})
        data = self.get(read_state="1")
        self.assertEqual(data["unread_ids"], [str(self.row.id)])

    def test_each_change_is_told_to_the_persons_devices(self):
        self.put()
        self.push.assert_called_once_with(self.user.id, [self.row.id], True)
        self.push.reset_mock()
        self.put({"is_read": False})
        self.push.assert_called_once_with(self.user.id, [self.row.id], False)

    def test_no_change_tells_nobody(self):
        self.assertEqual(self.put({"is_read": False}).json(), {"updated": 0})
        self.push.assert_not_called()

    def test_somebody_elses_answers_as_if_it_did_not_exist(self):
        Activity.objects.filter(pk=self.row.pk).update(recipient=self.user2, is_read=True)
        theirs = self.put({"is_read": False})
        missing = self.put({"is_read": False}, row_id=uuid.uuid4())
        self.assertEqual((theirs.status_code, theirs.json()), (missing.status_code, missing.json()))
        self.assertEqual(theirs.json(), {"updated": 0})
        self.assertTrue(self.is_read())
        self.push.assert_not_called()

    def test_signed_out_is_refused(self):
        Activity.objects.filter(pk=self.row.pk).update(is_read=True)
        self.client.force_authenticate(user=None)
        self.client.credentials()
        self.assertEqual(self.put({"is_read": False}).status_code, 401)
        self.assertTrue(self.is_read())

    def test_a_value_that_is_not_true_or_false_is_refused(self):
        for body in ({"is_read": "false"}, {"is_read": 0}, {"is_read": None}, [False]):
            res = self.put(body)
            self.assertEqual(res.status_code, 400, body)
        self.assertFalse(self.is_read())
        self.push.assert_not_called()


@override_settings(SOCKETS_INTERNAL_URL="http://sockets:1", SOCKETS_INTERNAL_SECRET="s")
class PushActivityReadTests(FeedBase):
    def test_posts_ids_and_the_flag_after_commit(self):
        row_id = uuid.uuid4()
        with mock.patch.object(realtime_push, "_post") as post:
            with self.captureOnCommitCallbacks(execute=True):
                realtime_push.push_activity_read(self.user.id, [row_id], False)
                post.assert_not_called()
        post.assert_called_once_with(
            {"userId": str(self.user.id), "activityIds": [str(row_id)], "isRead": False},
            "/internal/broadcast/activity-read",
            "activity-read",
        )

    def test_silent_without_a_sockets_address(self):
        with override_settings(SOCKETS_INTERNAL_URL=""):
            with mock.patch.object(realtime_push, "_post") as post:
                with self.captureOnCommitCallbacks(execute=True):
                    realtime_push.push_activity_read(self.user.id, [uuid.uuid4()], True)
        post.assert_not_called()
