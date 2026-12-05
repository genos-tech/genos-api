"""MIP-2733: a search that spends nothing writes no cost-meter row; one that spends is as before."""

from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.project.prj_models import ProjectMaster
from origin.search_engine import metered
from origin.search_engine.llm import spend
from origin.search_engine.models import AiRequestCost, AiSpendEvent

from .test_ai_attribution import METER_ON, _record_fake_llm_call, _RestoresRecorder
from .test_base import BaseAPITestCase

URL = "/api/v2/search/"
EMPTY = {"results": [], "total": 0}


@METER_ON
class SearchMeterOpensOnFirstSpendTests(_RestoresRecorder, BaseAPITestCase):
    def post(self, fake_search):
        self.authenticate(self.user)
        with patch("origin.search_engine.views.search", side_effect=fake_search) as called:
            res = self.client.post(
                URL, {"query": "report", "team_id": str(self.team.team_id)}, format="json"
            )
        self.assertEqual(res.status_code, 200, res.content)
        return called

    def test_a_search_that_spends_nothing_touches_no_meter_table(self):
        with CaptureQueriesContext(connection) as queries:
            self.post(lambda **kwargs: dict(EMPTY))
        tables = (AiRequestCost._meta.db_table, AiSpendEvent._meta.db_table)
        self.assertEqual([q["sql"] for q in queries if any(t in q["sql"] for t in tables)], [])
        self.assertIsNone(spend.current_context())

    def test_the_row_is_written_before_the_first_spend_and_only_once(self):
        seen = []

        def spends_twice(**kwargs):
            seen.append(AiRequestCost.objects.count())
            _record_fake_llm_call()
            seen.append(AiRequestCost.objects.count())
            _record_fake_llm_call()
            return dict(EMPTY)

        self.post(spends_twice)
        self.assertEqual(seen, [0, 1])
        row = AiRequestCost.objects.get()
        self.assertEqual((row.surface, row.call_count), ("search", 2))
        self.assertIsNotNone(row.finished_at)
        self.assertLessEqual(row.started_at, AiSpendEvent.objects.earliest("id").created_at)

    def test_only_the_teams_own_deleted_projects_are_excluded(self):
        mine = ProjectMaster.objects.create(
            team=self.team, project_name="gone", owner=self.user, is_deleted=True
        )
        with patch(
            "origin.search_engine.views.gone_project_ids", return_value={mine.project_id}
        ) as gone:
            called = self.post(lambda **kwargs: dict(EMPTY))
        gone.assert_called_once_with(str(self.team.team_id))
        self.assertEqual(called.call_args.kwargs["exclude_project_ids"], [str(mine.project_id)])

    def test_other_surfaces_still_open_at_the_start(self):
        with metered.metered_request(surface="search", user_id=str(self.user.id)):
            self.assertEqual(AiRequestCost.objects.count(), 1)
