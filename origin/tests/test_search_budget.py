"""A whole search has a deadline, searches have a cap, and a slow node degrades (MIP-2898)."""

from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, override_settings
from opensearchpy import OpenSearch
from opensearchpy.exceptions import ConnectionTimeout, RequestError

from origin.search_engine import search as S
from origin.search_engine import search_budget as B
from origin.search_engine.opensearch_client import with_query_timeout
from origin.tests.test_base import BaseAPITestCase

URL = "/api/v2/search/"


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


class SearchBudgetTests(SimpleTestCase):
    def spend(self, budget, clock, seconds):
        with budget.call() as timeout:
            clock.now += seconds
        return timeout

    def test_a_call_gets_the_smaller_of_its_limit_and_the_time_left(self):
        clock = Clock()
        budget = B.SearchBudget(8, 3, clock=clock)
        self.assertEqual(self.spend(budget, clock, 6), 3)
        self.assertEqual(self.spend(budget, clock, 0), 2)

    def test_time_between_calls_is_not_counted(self):
        clock = Clock()
        budget = B.SearchBudget(2, 3, clock=clock)
        self.spend(budget, clock, 0.5)
        clock.now += 10
        self.assertEqual(self.spend(budget, clock, 0), 1.5)

    def test_calls_side_by_side_are_counted_once(self):
        clock = Clock()
        budget = B.SearchBudget(8, 0, clock=clock)
        with budget.call():
            with budget.call():
                clock.now += 3
        self.assertEqual(self.spend(budget, clock, 0), 5)

    def test_no_call_starts_after_the_deadline(self):
        clock = Clock()
        client = mock.Mock()
        wrapped = B.BudgetClient(client, B.SearchBudget(2, 3, clock=clock))
        self.spend(wrapped.budget, clock, 2)
        with self.assertRaises(B.SearchDeadlineExceeded):
            wrapped.search(index="i", body={})
        client.search.assert_not_called()
        self.assertTrue(wrapped.budget.degraded)

    def test_zero_means_no_deadline(self):
        with B.SearchBudget(0, 3).call() as timeout:
            self.assertIsNone(timeout)

    def test_the_request_path_client_makes_one_attempt(self):
        real = OpenSearch(hosts=[{"host": "127.0.0.1", "port": 1}])
        with override_settings(SEARCH_ENGINE={"OPENSEARCH_QUERY_TIMEOUT_S": 3}):
            wrapped = with_query_timeout(real, for_agent=False)
        self.assertEqual(wrapped.transport.max_retries, 0)
        self.assertEqual(real.transport.max_retries, 3)
        self.assertIs(wrapped.transport.connection_pool, real.transport.connection_pool)

    def test_a_bad_request_is_not_unavailability(self):
        self.assertFalse(B.is_unavailable(RequestError(400, "parsing_exception", {})))
        self.assertTrue(B.is_unavailable(ConnectionTimeout("TIMEOUT", "timed out", None)))
        self.assertTrue(B.is_unavailable(TimeoutError("timed out")))


def _hit():
    return {
        "_id": "task:1:0",
        "_source": {
            "entity_type": "task",
            "entity_id": "task:1",
            "chunk_type": "task_title_content",
            "title": "invoice export",
        },
    }


class SlowNodeSearchTests(SimpleTestCase):
    """`search()` against a fake node, on a fake clock."""

    def run_search(self, answer, **kw):
        client = mock.Mock()
        client.search.side_effect = answer
        with (
            override_settings(
                SEARCH_ENGINE={
                    **settings.SEARCH_ENGINE,
                    "RAG_USE_RERANKER": False,
                    "RAG_GRAPH_EXPANSION": False,
                }
            ),
            mock.patch.object(S, "get_client", return_value=client),
            mock.patch.object(S, "get_index_alias", return_value="rag"),
            mock.patch.object(S, "get_message_retention_days", return_value=None),
            mock.patch.object(S, "get_agent_history_retention_days", return_value=None),
            mock.patch.object(S, "embed_one", return_value=[0.1]),
            mock.patch.object(S, "resolve_milestone_mirrors", side_effect=lambda rows: rows),
            mock.patch("origin.search_engine.friendly_titles.apply_friendly_titles"),
        ):
            return S.search(query="invoice", team_id="t", user_id="u", **kw)

    @staticmethod
    def keyword_times_out(**kwargs):
        if "knn" in str(kwargs["body"]):
            return {"hits": {"hits": [_hit()]}}
        raise TimeoutError("timed out")

    def test_a_keyword_timeout_gives_degraded_vector_results(self):
        out = self.run_search(self.keyword_times_out, min_score=0, min_score_ratio=0)
        self.assertTrue(out["degraded"])
        self.assertEqual([r["entity_id"] for r in out["results"]], ["task:1"])

    def test_no_answer_at_all_is_unavailable(self):
        with self.assertRaises(B.SearchUnavailable):
            self.run_search(TimeoutError("timed out"))

    def test_the_agent_still_fails_on_a_keyword_timeout(self):
        with self.assertRaises(TimeoutError):
            self.run_search(self.keyword_times_out, for_agent=True)

    def test_a_healthy_search_says_nothing_about_degraded(self):
        out = self.run_search(lambda **_: {"hits": {"hits": []}})
        self.assertNotIn("degraded", out)

    def test_a_bad_request_still_raises(self):
        with self.assertRaises(RequestError):
            self.run_search(RequestError(400, "parsing_exception", {}))

    def test_eval_mode_keeps_failing_loudly(self):
        with self.assertRaises(TimeoutError):
            self.run_search(TimeoutError("timed out"), mode="eval")


class SearchViewLimitTests(BaseAPITestCase):
    def post(self):
        self.authenticate(self.user)
        return self.client.post(
            URL, {"query": "q", "team_id": str(self.team.team_id)}, format="json"
        )

    def assert_try_again(self, response, error):
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"error": error})
        self.assertEqual(response["Retry-After"], "1")

    def test_no_free_slot_is_503_and_a_freed_slot_serves_again(self):
        with (
            override_settings(
                SEARCH_ENGINE={
                    **settings.SEARCH_ENGINE,
                    "SEARCH_MAX_CONCURRENT": 1,
                    "SEARCH_SLOT_WAIT_S": 0,
                }
            ),
            mock.patch("origin.search_engine.views.search", return_value={"results": []}) as run,
        ):
            with B.search_slot() as free:
                self.assertTrue(free)
                self.assert_try_again(self.post(), "search_busy")
            run.assert_not_called()
            self.assertEqual(self.post().status_code, 200)

    def test_an_unavailable_node_is_503_and_releases_the_slot(self):
        with (
            override_settings(SEARCH_ENGINE={**settings.SEARCH_ENGINE, "SEARCH_MAX_CONCURRENT": 1}),
            mock.patch("origin.search_engine.views.search", side_effect=B.SearchUnavailable()),
        ):
            self.assert_try_again(self.post(), "search_unavailable")
            self.assert_try_again(self.post(), "search_unavailable")
