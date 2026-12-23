"""An Inbox card rewritten for a deleted account reaches the open app (MIP-3445).

The app syncs the Inbox by `ts_updated_at` and is told to by `inbox.changed`; `QuerySet.update()`
runs neither. Each receiver's app is told once, however many of their cards were rewritten.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.utils import timezone

from origin.models.common.inbox_models import InboxItems
from origin.services import deleted_account_leftovers, realtime_push
from origin.services.account_deletion import delete_account
from origin.tests.test_deleted_account_derived_names import _CLIENT, NAME, Base, _client

_REMINDER_CARD = 9


class CardsSyncTests(Base):
    def setUp(self):
        super().setUp()
        self.old = timezone.now() - timedelta(days=3)

    def cards(self):
        """Two notices and one reminder card, all held by the mate, all dated in the past."""
        rows = [
            self.notice(self.doomed, self.mate, f"{NAME} shared a note"),
            self.notice(self.doomed, self.mate, f"{NAME} shared a task"),
            InboxItems.objects.create(
                team=self.team,
                sender=self.doomed,
                receiver=self.mate,
                item_type=_REMINDER_CARD,
                item_body={"title": f"Reminder about {NAME}'s message", "text": "preview"},
                item_optionals={"sender_name": NAME},
            ),
        ]
        InboxItems.objects.filter(pk__in=[r.pk for r in rows]).update(ts_updated_at=self.old)
        return rows

    def assert_synced_and_told_once(self, rows, push, since):
        for row in rows:
            row.refresh_from_db()
            self.assertNotIn(NAME, str(row.item_body) + str(row.item_optionals))
            self.assertGreater(row.ts_updated_at, since)
        push.assert_called_once_with(self.mate.id, self.team.team_id)

    def test_deletion_moves_the_clock_and_tells_the_receiver_once(self):
        rows = self.cards()
        since = timezone.now()
        with mock.patch(_CLIENT, return_value=_client()):
            with mock.patch.object(realtime_push, "push_inbox_changed") as push:
                delete_account(self.doomed)
        self.assert_synced_and_told_once(rows, push, since)

    def test_the_prune_does_the_same(self):
        rows = self.cards()
        User = type(self.doomed)
        User.objects.filter(pk=self.doomed.pk).update(is_deleted=True)
        since = timezone.now()
        with mock.patch(_CLIENT, return_value=_client(buckets=[NAME])):
            with mock.patch.object(realtime_push, "push_inbox_changed") as push:
                deleted_account_leftovers.prune(apply=True)
        self.assert_synced_and_told_once(rows, push, since)

    def test_a_dry_run_moves_nothing_and_tells_nobody(self):
        rows = self.cards()
        type(self.doomed).objects.filter(pk=self.doomed.pk).update(is_deleted=True)
        with mock.patch(_CLIENT, return_value=_client(buckets=[NAME])):
            with mock.patch.object(realtime_push, "push_inbox_changed") as push:
                deleted_account_leftovers.prune(apply=False)
        for row in rows:
            row.refresh_from_db()
            self.assertEqual(row.ts_updated_at, self.old)
        push.assert_not_called()

    def test_a_card_that_shows_the_sender_from_their_account_is_synced_too(self):
        """Its stored text never held the name: the app got it from `sender`."""
        row = InboxItems.objects.create(
            team=self.team,
            sender=self.doomed,
            receiver=self.mate,
            item_type=2,
            item_body={"title": "Request to join", "text": "x"},
            request_status="approved",
        )
        InboxItems.objects.filter(pk=row.pk).update(ts_updated_at=self.old)
        since = timezone.now()
        with mock.patch(_CLIENT, return_value=_client()):
            with mock.patch.object(realtime_push, "push_inbox_changed") as push:
                delete_account(self.doomed)
        row.refresh_from_db()
        self.assertGreater(row.ts_updated_at, since)
        self.assertEqual(row.request_status, "approved")
        push.assert_called_once_with(self.mate.id, self.team.team_id)
