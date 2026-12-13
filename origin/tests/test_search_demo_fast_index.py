"""MIP-3245: a demo team is indexed in seconds, to the same documents as the ordinary team pass.

- chunks are written without vectors first, then with them;
- vectors are reused across demo teams by text, and the rest are embedded several at a time;
- the web process's first write carries the vectors already cached (MIP-3258);
- a failure in either head start leaves the ordinary pass to do the work;
- only demo teams take this path.
"""

from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import Channel, Message
from origin.search_engine import demo_index, ingestion
from origin.search_engine.chunkers.base import CHAT_TYPE_PM
from origin.search_engine.management.commands import opensearch_reindex
from origin.search_engine.models import RagChunk
from origin.tests.test_search_team_scoped_reindex import TeamScopedFixture, _bn


def _vector(text):
    return [float(len(text) % 7), 0.5, 0.25]


class DemoIndexCase(TeamScopedFixture):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.tid = str(self.team.team_id)
        self.log = []  # ("write", action) and ("embed", text), in order
        self.fail_embeds = 0

        def embed(texts):
            if self.fail_embeds:
                self.fail_embeds -= 1
                raise RuntimeError("provider down")
            self.log.extend(("embed", t) for t in texts)
            return [_vector(t) for t in texts]

        def bulk(actions):
            self.log.extend(("write", a) for a in actions)
            return ingestion.BulkResult()

        patches = [
            mock.patch.object(ingestion, "embed_texts", side_effect=embed),
            mock.patch.object(ingestion, "_bulk_index", side_effect=bulk),
            mock.patch.object(ingestion, "get_active_embedding_model_name", return_value="m1"),
            mock.patch.object(demo_index, "get_active_embedding_dimensions", return_value=3),
            mock.patch.object(ingestion, "get_index_alias", return_value="rag-test"),
            mock.patch.object(ingestion, "get_client"),
            mock.patch.object(ingestion.os_helpers, "bulk", return_value=(0, [])),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def embedded(self):
        return [x for kind, x in self.log if kind == "embed"]

    def documents(self):
        """The last document written with a vector, per chunk id."""
        return {
            a["_id"]: a["_source"]
            for kind, a in self.log
            if kind == "write" and "embedding" in a.get("_source", {})
        }

    def assert_fully_indexed(self):
        again = ingestion.ingest_all(team_id=self.tid)
        self.assertEqual(
            (again.chunks_new, again.chunks_changed, again.chunks_metadata_only), (0, 0, 0)
        )
        self.assertEqual(again.chunks_unchanged, again.chunks_total)
        self.assertEqual(again.chunks_deleted, 0)
        self.assertGreater(again.chunks_total, 0)


class TestIndexDemoTeam(DemoIndexCase):
    def test_writes_what_the_ordinary_pass_writes(self):
        ingestion.ingest_all(team_id=self.tid)
        ordinary = self.documents()
        RagChunk.objects.all().delete()
        self.log.clear()

        demo_index.index_demo_team(self.tid)

        self.assertEqual(self.documents(), ordinary)
        self.assert_fully_indexed()

    def test_every_chunk_is_findable_by_keyword_before_anything_is_embedded(self):
        demo_index.index_demo_team(self.tid)

        first_embed = next(i for i, (kind, _) in enumerate(self.log) if kind == "embed")
        early = [a for _, a in self.log[:first_embed]]
        self.assertEqual({a["_id"] for a in early}, set(self.documents()))
        for action in early:
            self.assertEqual(action["_op_type"], "create")
            self.assertNotIn("embedding", action["_source"])
            self.assertNotIn("embedding_model", action["_source"])
            self.assertTrue(action["_source"]["search_text"])

    def test_the_same_texts_are_not_embedded_again_for_another_demo_team(self):
        demo_index.index_demo_team(self.tid)
        self.assertTrue(self.embedded())
        first = self.documents()
        RagChunk.objects.all().delete()  # as for the next visitor: same texts, no rows yet
        self.log.clear()

        demo_index.index_demo_team(self.tid)

        self.assertEqual(self.embedded(), [])
        self.assertEqual(self.documents(), first)

    def test_only_the_first_pass_of_a_team_adds_to_the_cache(self):
        demo_index.index_demo_team(self.tid)
        channel = Channel.objects.get(project__team=self.team, kind=CHAT_TYPE_PM)
        Message.objects.create(channel=channel, sender=self.user, seq=4, body=_bn("typed later"))
        with mock.patch.object(demo_index.cache, "set_many") as set_many:
            demo_index.index_demo_team(self.tid)

        self.assertTrue(any("typed later" in t for t in self.embedded()))
        set_many.assert_not_called()

    def test_a_second_run_leaves_the_stored_vectors_alone(self):
        demo_index.index_demo_team(self.tid)
        self.log.clear()
        cache.clear()

        stats = demo_index.index_demo_team(self.tid)

        self.assertEqual(self.log, [])
        self.assertEqual(stats.chunks_unchanged, stats.chunks_total)

    def test_a_provider_failure_while_embedding_ahead_is_retried_by_the_full_pass(self):
        self.fail_embeds = 1
        with self.assertLogs(demo_index.log, "WARNING"):
            stats = demo_index.index_demo_team(self.tid)

        self.assertEqual(stats.errors, [])
        self.assert_fully_indexed()

    def test_a_provider_that_stays_down_leaves_the_chunks_for_the_cron(self):
        self.fail_embeds = 10_000
        with self.assertLogs(demo_index.log, "WARNING"):
            stats = demo_index.index_demo_team(self.tid)

        self.assertTrue(stats.errors)
        self.fail_embeds = 0
        later = ingestion.ingest_all(team_id=self.tid)
        self.assertEqual(later.chunks_changed, later.chunks_total)
        self.assertEqual(later.errors, [])

    def test_a_failed_keyword_write_still_indexes(self):
        with mock.patch.object(ingestion, "write_without_vectors", side_effect=RuntimeError("x")):
            with self.assertLogs(demo_index.log, "WARNING"):
                demo_index.index_demo_team(self.tid)

        self.assert_fully_indexed()

    def test_a_keyword_write_beforehand_leaves_it_the_first_pass(self):
        demo_index.write_keywords(self.tid)
        self.assertEqual(self.embedded(), [])
        written = {a["_id"] for kind, a in self.log if kind == "write"}
        self.assertEqual(
            set(RagChunk.objects.values_list("chunk_id", "embedding_model")),
            {(cid, ingestion.VECTOR_PENDING) for cid in written},
        )
        with mock.patch.object(demo_index.cache, "set_many") as set_many:
            demo_index.index_demo_team(self.tid)

        set_many.assert_called_once()
        self.assertEqual(set(self.documents()), written)
        self.assert_fully_indexed()

    def next_visitor(self):
        """The same sample as a team nothing is tracked for yet, with a warm cache."""
        demo_index.index_demo_team(self.tid)
        first = self.documents()
        RagChunk.objects.all().delete()
        self.log.clear()
        return first

    def test_the_first_write_carries_the_cached_vectors(self):
        first = self.next_visitor()

        demo_index.write_keywords(self.tid)

        self.assertEqual(self.embedded(), [])
        self.assertEqual(self.documents(), first)
        self.assertEqual({a["_op_type"] for _, a in self.log}, {"create"})
        self.assertEqual(set(RagChunk.objects.values_list("embedding_model", flat=True)), {"m1"})
        self.log.clear()
        demo_index.index_demo_team(self.tid)
        self.assertEqual(self.log, [])
        self.assert_fully_indexed()

    def test_a_text_that_is_not_cached_is_left_for_the_pass_that_follows_and_remembered(self):
        self.next_visitor()
        channel = Channel.objects.get(project__team=self.team, kind=CHAT_TYPE_PM)
        Message.objects.create(channel=channel, sender=self.user, seq=4, body=_bn("only here"))

        demo_index.write_keywords(self.tid)
        pending = RagChunk.objects.filter(embedding_model=ingestion.VECTOR_PENDING).count()
        self.assertGreater(pending, 0)
        self.assertGreater(RagChunk.objects.filter(embedding_model="m1").count(), 0)
        with mock.patch.object(demo_index.cache, "set_many") as set_many:
            demo_index.index_demo_team(self.tid)

        self.assertTrue(self.embedded())
        self.assertTrue(all("only here" in t for t in self.embedded()))
        set_many.assert_called_once()
        self.assert_fully_indexed()
        # The mark is read once: a later pass, which sees what the visitor wrote, adds nothing.
        Message.objects.create(channel=channel, sender=self.user, seq=5, body=_bn("typed later"))
        with mock.patch.object(demo_index.cache, "set_many") as set_many:
            demo_index.index_demo_team(self.tid)
        set_many.assert_not_called()

    def test_the_first_write_sends_the_documents_in_slices(self):
        total = len(self.next_visitor())
        with self.settings(SEARCH_ENGINE={**settings.SEARCH_ENGINE, "RAG_INGEST_SLICE_SIZE": 2}):
            demo_index.write_keywords(self.tid)

        sizes = [len(c.args[0]) for c in ingestion._bulk_index.call_args_list]
        self.assertEqual(sum(sizes[-((total + 1) // 2) :]), total)
        self.assertLessEqual(max(sizes[-((total + 1) // 2) :]), 2)

    def test_the_keyword_write_does_not_query_per_chunk(self):
        entities = list(
            demo_index._team_entities(self.tid, set(ingestion.TEAM_SCOPED_ENTITY_TYPES))
        )
        self.assertGreater(len(entities), 1)
        with CaptureQueriesContext(connection) as queries:
            written = ingestion.write_without_vectors(entities)

        self.assertEqual(written, sum(len(e.chunks) for e in entities))
        statements = [q["sql"] for q in queries if "search_engine_ragchunk" in q["sql"]]
        self.assertEqual([s.split()[0] for s in statements], ["SELECT", "INSERT"])

    def test_the_keyword_write_alone_never_raises(self):
        with mock.patch.object(ingestion, "write_without_vectors", side_effect=RuntimeError("x")):
            with self.assertLogs(demo_index.log, "WARNING"):
                demo_index.write_keywords(self.tid)

    def test_it_runs_every_team_lane(self):
        self.assertEqual(tuple(demo_index._LANES), ingestion.TEAM_SCOPED_ENTITY_TYPES)


class TestCommandChoosesTheDemoPass(TeamScopedFixture):
    def setUp(self):
        super().setUp()
        patches = {
            "client": mock.patch.object(opensearch_reindex, "get_client"),
            "ingest": mock.patch.object(opensearch_reindex, "ingest_all"),
            "demo": mock.patch.object(opensearch_reindex, "index_demo_team"),
            "warn": mock.patch.object(opensearch_reindex.Command, "_warn_on_schema_mismatch"),
        }
        self.m = {k: p.start() for k, p in patches.items()}
        for p in patches.values():
            self.addCleanup(p.stop)
        self.m["ingest"].return_value = self.m["demo"].return_value = ingestion.IngestionStats()

    def test_a_demo_team_takes_the_demo_pass(self):
        self.team.is_demo = True
        self.team.save(update_fields=["is_demo"])
        call_command("opensearch_reindex", team_id=str(self.team.team_id))
        self.m["demo"].assert_called_once_with(str(self.team.team_id), None)
        self.m["ingest"].assert_not_called()

    def test_another_team_and_a_dry_run_take_the_ordinary_pass(self):
        call_command("opensearch_reindex", team_id=str(self.team.team_id))
        self.team.is_demo = True
        self.team.save(update_fields=["is_demo"])
        call_command("opensearch_reindex", team_id=str(self.team.team_id), dry_run=True)
        self.assertEqual(self.m["ingest"].call_count, 2)
        self.m["demo"].assert_not_called()
