"""MIP-2733: search steps that do not depend on each other run side by side, and chat titles
are read in one batch."""

import threading
import time
from unittest import mock

from django.test import SimpleTestCase

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.search_engine import search as S
from origin.search_engine.friendly_titles import apply_friendly_titles
from origin.tests.test_base import BaseAPITestCase

WAIT_S = 5


class ParallelLaneTests(SimpleTestCase):
    def test_keyword_queries_of_one_search_run_together(self):
        # Three queries (any word, all words, phrase): each waits until all have started.
        together = threading.Barrier(3, timeout=WAIT_S)
        client = mock.Mock(spec=["search"])

        def search(index, body, **_):
            together.wait()
            return {"hits": {"hits": [{"_id": "a", "_source": {}}]}}

        client.search.side_effect = search
        hits = S._run_keyword(client, "rag", "two words", [], 20, tiered=True)
        self.assertEqual([h["_id"] for h in hits], ["a"])
        self.assertEqual(client.search.call_count, 3)

    def test_the_embedding_runs_beside_the_keyword_lane(self):
        together = threading.Barrier(2, timeout=WAIT_S)

        def embed(text):
            together.wait()
            return [0.1]

        def keyword(*args, **kwargs):
            together.wait()
            return []

        with (
            mock.patch.object(S, "embed_one", side_effect=embed),
            mock.patch.object(S, "_run_keyword", side_effect=keyword),
            mock.patch.object(S, "_run_vector", return_value=[]) as vector,
        ):
            run = S._variant_runner(
                client=None,
                index="rag",
                base_filter=[],
                pool_size=20,
                use_vector=True,
                for_agent=False,
                ef_search=64,
                tiered=True,
                context_terms=None,
            )
            run("q")
        self.assertEqual(vector.call_args.args[2], [0.1])

    def test_a_failed_keyword_lane_still_waits_for_the_embedding(self):
        finished = []
        started = threading.Event()

        def embed(text):
            started.set()
            time.sleep(0.1)
            finished.append(text)
            return [0.1]

        def keyword(*args, **kwargs):
            started.wait(WAIT_S)
            raise RuntimeError("keyword lane down")

        with (
            mock.patch.object(S, "embed_one", side_effect=embed),
            mock.patch.object(S, "_run_keyword", side_effect=keyword),
        ):
            run = S._variant_runner(
                client=None,
                index="rag",
                base_filter=[],
                pool_size=20,
                use_vector=True,
                for_agent=False,
                ef_search=64,
                tiered=True,
                context_terms=None,
            )
            with self.assertRaises(RuntimeError):
                run("q")
        self.assertEqual(finished, ["q"])


class BatchedChatTitleTests(BaseAPITestCase):
    def _row(self, label, channel):
        return {"entity_type": "chat", "chat_type": label, "chat_id": str(channel.id), "title": "?"}

    def test_queries_do_not_grow_with_the_number_of_chats(self):
        rows = []
        for n in range(5):
            dm = Channel.objects.create(team=self.team, kind=ChannelKind.DM, owner=self.user)
            ChannelMember.objects.create(channel=dm, user=self.user)
            ChannelMember.objects.create(channel=dm, user=self.user2)
            gm = Channel.objects.create(
                team=self.team, kind=ChannelKind.GM, owner=self.user, title=f"group {n}"
            )
            rows += [self._row("dm", dm), self._row("gm", gm)]
        # A row whose label does not match the chat keeps the title it had.
        rows.append(self._row("mdm", gm))
        with self.assertNumQueries(3):  # channels, DM members, partners
            apply_friendly_titles(rows, str(self.user.id))
        self.assertEqual(
            [r["title"] for r in rows[:4]],
            [self.user2.username, "group 0", self.user2.username, "group 1"],
        )
        self.assertEqual(rows[-1]["title"], "?")
