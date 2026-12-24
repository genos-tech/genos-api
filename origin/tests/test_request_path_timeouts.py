"""Timeouts on what a request thread waits for (MIP-2730).

The web service has 8 threads. A dead or slow Postgres, OpenSearch, Vertex or LLM used to hold one
for 10 s per call (or until gunicorn's 60 s killed the whole worker), and a few of them stall every
endpoint, not only search. Each of these has a limit now, and a failure the callers already handle
(keyword-only search, the pre-rerank order).
"""

import threading
import time
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, override_settings
from opensearchpy import OpenSearch

from apis.settings import db_timeout_options
from origin.search_engine import reranker
from origin.search_engine.embeddings import vertex_embedder
from origin.search_engine.opensearch_client import with_query_timeout


class DatabaseTimeoutOptionsTests(SimpleTestCase):
    def web(self, base=None, **kw):
        return db_timeout_options(
            base,
            under_gunicorn=True,
            connect_s=kw.get("connect_s", 5),
            statement_ms=kw.get("ms", 30000),
        )

    def test_the_web_process_gets_both_limits(self):
        self.assertEqual(
            self.web(), {"connect_timeout": 5, "options": "-c statement_timeout=30000"}
        )

    def test_any_other_process_gets_no_statement_limit(self):
        # manage.py, the crons, migrations, the reindex and run-now children: they run for minutes.
        out = db_timeout_options(None, under_gunicorn=False, connect_s=5, statement_ms=30000)
        self.assertEqual(out, {"connect_timeout": 5})

    def test_zero_turns_each_limit_off(self):
        self.assertEqual(self.web(ms=0), {"connect_timeout": 5})
        self.assertEqual(self.web(connect_s=0), {"options": "-c statement_timeout=30000"})

    def test_values_the_url_already_carries_are_kept(self):
        base = {"connect_timeout": 20, "options": "-c statement_timeout=5000", "sslmode": "require"}
        self.assertEqual(self.web(base), base)

    def test_other_startup_options_are_kept_and_extended(self):
        out = self.web({"options": "-c search_path=origin"})
        self.assertEqual(out["options"], "-c search_path=origin -c statement_timeout=30000")

    def test_the_input_is_not_changed(self):
        base = {"sslmode": "require"}
        self.web(base)
        self.assertEqual(base, {"sslmode": "require"})


class OpenSearchQueryTimeoutTests(SimpleTestCase):
    def real_client(self):
        return OpenSearch(hosts=[{"host": "127.0.0.1", "port": 1}])

    def test_typeahead_and_agent_get_their_own_limit(self):
        real = self.real_client()
        with (
            override_settings(
                SEARCH_ENGINE={"OPENSEARCH_QUERY_TIMEOUT_S": 3, "OPENSEARCH_AGENT_TIMEOUT_S": 8}
            ),
            mock.patch.object(real, "search", return_value={}) as search,
        ):
            with_query_timeout(real, for_agent=False).search(index="i", body={})
            with_query_timeout(real, for_agent=True).search(index="i", body={})
        self.assertEqual([c.kwargs["request_timeout"] for c in search.call_args_list], [3, 8])

    def test_a_limit_the_caller_sets_wins(self):
        real = self.real_client()
        with (
            override_settings(SEARCH_ENGINE={"OPENSEARCH_QUERY_TIMEOUT_S": 3}),
            mock.patch.object(real, "search", return_value={}) as search,
        ):
            with_query_timeout(real, for_agent=False).search(index="i", body={}, request_timeout=1)
        self.assertEqual(search.call_args.kwargs["request_timeout"], 1)

    def test_zero_means_the_plain_client(self):
        real = self.real_client()
        with override_settings(SEARCH_ENGINE={"OPENSEARCH_QUERY_TIMEOUT_S": 0}):
            self.assertIs(with_query_timeout(real, for_agent=False), real)

    def test_everything_but_search_passes_straight_through(self):
        real = self.real_client()
        with override_settings(SEARCH_ENGINE={"OPENSEARCH_QUERY_TIMEOUT_S": 3}):
            wrapped = with_query_timeout(real, for_agent=False)
        self.assertIs(wrapped.indices, real.indices)

    def test_a_test_double_is_left_alone(self):
        double = mock.Mock()
        self.assertIs(with_query_timeout(double, for_agent=False), double)

    def test_a_real_slow_node_gives_up_in_time(self):
        """Not a mock: a socket that accepts and never answers, against the real client."""
        import socket  # noqa: PLC0415

        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(5)
        port = server.getsockname()[1]
        client = OpenSearch(hosts=[{"host": "127.0.0.1", "port": port}], max_retries=0)
        try:
            with override_settings(SEARCH_ENGINE={"OPENSEARCH_QUERY_TIMEOUT_S": 0.5}):
                started = time.monotonic()
                with self.assertRaises(Exception):
                    with_query_timeout(client, for_agent=False).search(index="i", body={})
                elapsed = time.monotonic() - started
        finally:
            server.close()
        self.assertLess(elapsed, 3)  # the client's own default is 10 s


class QueryEmbeddingTests(SimpleTestCase):
    def embed(self, task_type, **settings_):
        calls = []

        def fake_retry(client, batch, model, config, max_retries=3):
            calls.append({"config": config, "max_retries": max_retries})
            return [[0.0] * 4 for _ in batch]

        cfg = {
            "VERTEX_EMBEDDING_MODEL": "m",
            "VERTEX_EMBEDDING_DIMENSIONS": 4,
            "EMBEDDING_BATCH_SIZE": 100,
            **settings_,
        }
        with (
            override_settings(SEARCH_ENGINE=cfg),
            mock.patch.object(vertex_embedder, "_embed_with_retry", side_effect=fake_retry),
            mock.patch.object(vertex_embedder, "_get_client", return_value=object()),
        ):
            vertex_embedder.VertexEmbedder().embed(["hello"], task_type)
        return calls[0]

    def test_a_query_has_a_deadline_and_no_sleeping_retry(self):
        call = self.embed("query", EMBED_QUERY_TIMEOUT_S=3)
        self.assertEqual(call["max_retries"], 1)
        self.assertEqual(call["config"].http_options.timeout, 3000)

    def test_indexing_keeps_its_retries_and_has_no_new_deadline(self):
        call = self.embed("document", EMBED_QUERY_TIMEOUT_S=3)
        self.assertEqual(call["max_retries"], 3)
        self.assertIsNone(call["config"].http_options)

    def test_zero_removes_the_query_deadline_but_not_the_single_attempt(self):
        call = self.embed("query", EMBED_QUERY_TIMEOUT_S=0)
        self.assertIsNone(call["config"].http_options)
        self.assertEqual(call["max_retries"], 1)

    def test_a_single_attempt_does_not_sleep(self):
        client = mock.Mock()
        client.models.embed_content.side_effect = RuntimeError("429")
        with (
            mock.patch.object(vertex_embedder.time, "sleep") as sleep,
            self.assertRaises(RuntimeError),
        ):
            vertex_embedder._embed_with_retry(client, ["x"], "m", object(), 1)
        sleep.assert_not_called()
        self.assertEqual(client.models.embed_content.call_count, 1)


class _Model:
    def __init__(self, delay=0.0, text="[1, 0]"):
        self.delay, self.text, self.finished = delay, text, threading.Event()

    def generate_step(self, **_kwargs):
        time.sleep(self.delay)
        yield self.text, None
        self.finished.set()


ENTITIES = [{"entity_id": f"e{i}", "title": f"t{i}", "snippet": "s"} for i in range(1, 4)]


class RerankDeadlineTests(SimpleTestCase):
    def run_rerank(self, model, timeout):
        with (
            override_settings(
                SEARCH_ENGINE={"RAG_RERANK_TIMEOUT_S": timeout, "RAG_RERANK_FUSION": False}
            ),
            mock.patch.object(reranker, "get_model_client", return_value=model),
            mock.patch.object(reranker, "get_llm_choice", return_value=None),
            mock.patch.object(reranker, "subprocess_model_override", return_value=None),
            mock.patch.object(reranker, "subprocess_params", return_value=None),
            mock.patch.object(reranker.db.connections, "close_all"),
        ):
            started = time.monotonic()
            out = reranker._rerank_llm(query="q", entities=ENTITIES, input_k=3, output_k=3)
            return out, time.monotonic() - started

    def test_an_answer_in_time_is_used(self):
        out, _ = self.run_rerank(_Model(text="[1, 0]"), timeout=5)
        self.assertEqual([e["entity_id"] for e in out][:2], ["e2", "e1"])

    def test_a_slow_model_falls_back_to_the_original_order_after_the_deadline(self):
        model = _Model(delay=2.0)
        out, elapsed = self.run_rerank(model, timeout=0.3)
        self.assertEqual([e["entity_id"] for e in out], ["e1", "e2", "e3"])
        self.assertLess(elapsed, 1.5)  # not the model's 2 s

    def test_zero_runs_inline_with_no_deadline(self):
        out, _ = self.run_rerank(_Model(delay=0.2, text="[2, 1, 0]"), timeout=0)
        self.assertEqual([e["entity_id"] for e in out], ["e3", "e2", "e1"])

    def test_the_run_without_a_deadline_does_not_use_a_thread(self):
        names = []
        reranker._run_with_deadline(lambda: names.append(threading.current_thread().name), 0)
        self.assertEqual(names, [threading.current_thread().name])

    def test_the_helper_gets_the_request_context(self):
        import contextvars  # noqa: PLC0415

        var = contextvars.ContextVar("v", default="none")
        var.set("request-1")
        with mock.patch.object(reranker.db.connections, "close_all") as close_all:
            seen = reranker._run_with_deadline(var.get, 2)
        self.assertEqual(seen, "request-1")
        close_all.assert_called()  # the helper closes the connection it may have opened

    def test_a_model_error_is_still_the_pre_rerank_order(self):
        class Boom:
            def generate_step(self, **_):
                raise RuntimeError("provider down")
                yield  # pragma: no cover

        out, _ = self.run_rerank(Boom(), timeout=2)
        self.assertEqual([e["entity_id"] for e in out], ["e1", "e2", "e3"])


class SearchUsesTheDeadlineTests(SimpleTestCase):
    """`search()` itself: every OpenSearch call it makes on the request path carries a limit."""

    def timeouts(self, **kw):
        from origin.search_engine import search as S  # noqa: PLC0415

        real = OpenSearch(hosts=[{"host": "127.0.0.1", "port": 1}])
        seen = []

        def fake_search(*args, **kwargs):
            seen.append(kwargs.get("request_timeout"))
            return {"hits": {"hits": []}}

        with (
            override_settings(
                SEARCH_ENGINE={
                    **settings.SEARCH_ENGINE,
                    "OPENSEARCH_QUERY_TIMEOUT_S": 3,
                    "OPENSEARCH_AGENT_TIMEOUT_S": 8,
                    "OPENSEARCH_QUERY_DEADLINE_S": 2.5,
                    "OPENSEARCH_AGENT_DEADLINE_S": 8,
                    "RAG_USE_RERANKER": False,
                    "RAG_GRAPH_EXPANSION": False,
                }
            ),
            mock.patch.object(real, "search", side_effect=fake_search),
            mock.patch.object(S, "get_client", return_value=real),
            mock.patch.object(S, "get_index_alias", return_value="rag"),
            mock.patch.object(S, "get_message_retention_days", return_value=None),
            mock.patch.object(S, "get_agent_history_retention_days", return_value=None),
            mock.patch.object(S, "embed_one", return_value=[0.1]),
            mock.patch.object(S, "_run_vector", return_value=[]),
            mock.patch.object(S, "resolve_milestone_mirrors", side_effect=lambda rows: rows),
            mock.patch("origin.search_engine.friendly_titles.apply_friendly_titles"),
        ):
            S.search(query="invoice export", team_id="t", user_id="u", use_vector=False, **kw)
        return seen

    def test_typeahead_calls_carry_the_short_limit(self):
        seen = self.timeouts()
        self.assertTrue(seen)
        self.assertLessEqual(max(seen), 2.5)  # the whole search's time, under the per-call 3

    def test_the_agent_path_carries_the_longer_limit(self):
        seen = self.timeouts(for_agent=True)
        self.assertTrue(seen)
        self.assertTrue(all(3 < s <= 8 for s in seen), seen)
