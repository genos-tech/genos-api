"""A card rewrite that overlaps a delete stores nothing on the deleted message (MIP-3648).

The delete runs on another database connection with real commits.
"""

import threading

from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import Message, MessageMention
from origin.services import chat_messages
from origin.tests.test_edit_beside_delete import EditBesideDeleteBase
from origin.views.chat.message_views import rewrite_card_message, rewrite_card_messages


def _card(user):
    return [
        {
            "type": "paragraph",
            "content": [
                {"type": "text", "text": "new title "},
                {"type": "mention", "props": {"userId": str(user.id)}},
            ],
        }
    ]


class CardRewriteBesideDeleteTests(EditBesideDeleteBase):
    def card(self, seq=1):
        message = Message.objects.create(
            channel=self.channel, seq=seq, sender=self.sender, body=[], body_text="old title"
        )
        return Message.objects.select_related("channel").get(pk=message.pk)

    def rewrite(self, card):
        rewrite_card_message(
            card, body=_card(self.owner), body_text="new title", metadata={}, server_built=True
        )

    def delete(self, card):
        chat_messages.delete_message(self.owner, card.id)

    def assert_nothing_stored(self, card):
        self.assert_no_text(card.id)
        self.assertFalse(MessageMention.objects.filter(message_id=card.id).exists())

    def test_a_live_card_is_rewritten(self):
        card = self.card()
        self.rewrite(card)
        stored = Message.objects.get(pk=card.pk)
        self.assertEqual(stored.body_text, "new title")
        self.assertTrue(
            MessageMention.objects.filter(message=card, mentioned_user=self.owner).exists()
        )

    def test_a_card_deleted_since_it_was_read(self):
        card = self.card()
        errors = []
        self.run_on_another_connection(lambda: self.delete(card), errors).join(30)
        self.assertEqual(errors, [])
        self.rewrite(card)
        self.assert_nothing_stored(card)

    def test_a_rewrite_that_starts_before_the_delete_has_committed(self):
        card = self.card()
        deleted, may_commit = threading.Event(), threading.Event()
        errors = []

        def delete():
            with transaction.atomic():
                self.delete(card)
                deleted.set()
                may_commit.wait(10)

        deleting = self.run_on_another_connection(delete, errors)
        self.assertTrue(deleted.wait(10))
        rewriting = self.run_on_another_connection(lambda: self.rewrite(card), errors)
        rewriting.join(1)  # it waits for the delete
        may_commit.set()
        deleting.join(30)
        rewriting.join(30)
        self.assertFalse(deleting.is_alive() or rewriting.is_alive())
        self.assertEqual(errors, [])
        self.assert_nothing_stored(card)

    def test_of_many_cards_only_the_live_ones_are_rewritten(self):
        gone, live = self.card(1), self.card(2)
        self.delete(Message.objects.get(pk=gone.pk))
        rewrite_card_messages([(card, _card(self.owner), "new title", {}) for card in (gone, live)])
        self.assert_nothing_stored(gone)
        self.assertEqual(Message.objects.get(pk=live.pk).body_text, "new title")

    def test_many_cards_cost_the_queries_of_one(self):
        def queries(cards):
            with CaptureQueriesContext(connection) as captured:
                rewrite_card_messages([(c, _card(self.owner), "new title", {}) for c in cards])
            return len(captured)

        self.assertEqual(queries([self.card(1)]), queries([self.card(s) for s in (2, 3, 4)]))
