"""A join request withdrawn by a removal is read, synced and announced (MIP-2625).

`withdraw_join_requests` closes the card with a bulk update: without its own `is_read`,
`ts_updated_at` and push, the receiver's badge kept counting a card with no buttons, the delta
sync never saw it, and an open app was not told.
"""

import json
from datetime import timedelta
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from origin.models.common.inbox_models import InboxItems
from origin.services import realtime_push, unread_badge

from .test_member_removal import Base

SOCKETS = "http://sockets.internal:8889"
SECRET = "test-only-sockets-internal-secret"
INBOX = "/api/v2/inbox/"


@override_settings(SOCKETS_INTERNAL_URL=SOCKETS, SOCKETS_INTERNAL_SECRET=SECRET)
class WithdrawnRequestInboxTests(Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(realtime_push.session, "post")
        self.post = patcher.start()
        self.post.return_value = mock.Mock(status_code=200)
        self.addCleanup(patcher.stop)

    def request(self, receiver, status="pending", **kw):
        item = InboxItems.objects.create(
            team=self.team,
            sender=self.viewer,
            receiver=receiver,
            item_type=2,
            item_body={"title": "t", "text": "x"},
            item_optionals={"project_id": self.project.project_id},
            request_status=status,
            **kw,
        )
        # An old row, so a delta checkpoint taken now is after it.
        InboxItems.objects.filter(pk=item.pk).update(
            ts_updated_at=timezone.now() - timedelta(days=1)
        )
        return item

    def inbox(self, user, **params):
        self.auth(user)
        res = self.client.get(
            INBOX, {"team_id": str(self.team.team_id), "user_id": str(user.id), **params}
        )
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def badge(self):
        owner = str(self.owner.id)
        counts = unread_badge._unread_inbox([owner], str(self.team.team_id), False)
        return counts.get(owner, 0)

    def told(self):
        return sorted(
            json.loads(call.kwargs["data"])["userId"]
            for call in self.post.call_args_list
            if call.args[0].endswith("/internal/broadcast/inbox")
        )

    def remove(self):
        self.auth(self.owner)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.remove_project(self.viewer)
        self.assertEqual(res.status_code, 200, res.content)

    def test_it_is_read_and_the_delta_sync_returns_it(self):
        item = self.request(self.owner)
        checkpoint = self.inbox(self.owner)["server_time"]
        self.assertEqual(self.badge(), 1)

        self.remove()

        self.assertEqual(self.badge(), 0)

        (entry,) = self.inbox(self.owner, since=checkpoint)["data"]["items"]
        self.assertEqual(
            (entry["itemId"], entry["isRead"], entry["requestStatus"]),
            (item.item_id, True, "rejected"),
        )
        unread = [i for i in self.inbox(self.owner)["data"]["items"] if not i["isRead"]]
        self.assertEqual(unread, [])

    def test_each_receiver_is_told_once(self):
        self.request(self.owner)
        self.request(self.owner)
        self.request(self.editor)
        self.post.reset_mock()

        self.remove()

        self.assertEqual(self.told(), sorted([str(self.owner.id), str(self.editor.id)]))

    def test_an_answered_request_is_not_touched_and_nobody_is_told(self):
        done = self.request(self.owner, status="approved", is_read=False)
        before = InboxItems.objects.get(pk=done.pk).ts_updated_at
        self.post.reset_mock()

        self.remove()

        done.refresh_from_db()
        self.assertEqual(
            (done.request_status, done.is_read, done.ts_updated_at), ("approved", False, before)
        )
        self.assertEqual(self.told(), [])
