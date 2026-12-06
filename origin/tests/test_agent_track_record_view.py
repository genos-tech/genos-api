"""MIP-2834: `GET /api/v2/agent/track-record/`, the app's "Changed by a person soon after" block.

Same seeded shape as `test_agent_track_record`: A (self.user) has a Claude connection, B (self.user2)
is a person using the web app, C (carol) is a teammate with their own Claude.
"""

from __future__ import annotations

from django.test import override_settings

from origin.models.task.task_activity_models import TaskActivityActionType
from origin.tests.test_agent_track_record import APP, CLAUDE, KEY, A, _Seed

URL = "/api/v2/agent/track-record/"
ON = override_settings(AGENT_TRACK_RECORD=True)


class TheEndpoint(_Seed):
    def get(self, *, viewer=None, **query):
        self.authenticate(viewer or self.user)
        query.setdefault("team_id", str(self.team.team_id))
        return self.client.get(URL, query)

    def seed(self):
        t1 = self.task()
        self.act(t1, self.user, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=48)
        self.act(t1, self.user2, A.STATUS, "Closed", "Open", via=APP, hours_ago=24)
        t2 = self.task()
        self.act(t2, self.user, A.STATUS, "Open", "WIP", via=KEY, hours_ago=40)
        self.act(t2, self.user2, A.STATUS, "WIP", "Open", via=APP, hours_ago=30)
        return t1, t2

    def test_the_owner_sees_own_counts_and_named_items(self):
        t1, _ = self.seed()
        with ON:
            body = self.get(days=7).json()
        self.assertTrue(body["enabled"])
        claude = next(a for a in body["agents"] if a["agent"] == "claude")
        self.assertEqual(claude["closes_reopened"], {"count": 1, "of": 1})
        self.assertEqual((claude["changed"], claude["changes"]), (1, 1))
        key = next(a for a in body["agents"] if a["agent"] == "api_key")
        self.assertEqual(key["status_changed_back"], {"count": 1, "of": 1})
        item = next(i for i in body["items"] if i["task_id"] == t1.task_id)
        self.assertEqual(item["title"], "T")
        self.assertEqual(item["measure"], "closes_reopened")
        self.assertEqual(item["person_value"], "Open")
        self.assertIn("display_id", item)

    def test_a_teammates_apps_never_appear_not_even_as_a_count(self):
        t1, _ = self.seed()
        self.act(t1, self.carol, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=20)
        self.act(t1, self.user2, A.STATUS, "Closed", "Open", via=APP, hours_ago=10)
        with ON:
            body = self.get(days=7).json()
            mine = self.get(viewer=self.carol, days=7).json()
        claude = next(a for a in body["agents"] if a["agent"] == "claude")
        self.assertEqual(claude["closes_reopened"], {"count": 1, "of": 1})
        self.assertEqual([i["agent"] for i in body["items"] if i["agent"] == "claude"], ["claude"])
        # Carol sees only her own close, and none of A's apps.
        self.assertEqual([a["agent"] for a in mine["agents"]], ["claude"])
        self.assertEqual(mine["agents"][0]["closes_reopened"], {"count": 1, "of": 1})
        self.assertEqual(len(mine["items"]), 1)

    def test_a_teammate_filter_or_the_person_filter_has_no_apps(self):
        self.seed()
        with ON:
            other = self.get(days=7, user_id=str(self.user2.id)).json()
            person = self.get(days=7, agent="person").json()
            me = self.get(days=7, user_id=str(self.user.id)).json()
        self.assertEqual(other["agents"], [])
        self.assertEqual(person["agents"], [])
        self.assertEqual(len(me["agents"]), 2)

    def test_the_switch_off_answers_as_no_changes(self):
        self.seed()
        body = self.get(days=7).json()
        self.assertFalse(body["enabled"])
        self.assertEqual((body["agents"], body["items"]), ([], []))

    def test_a_small_count_says_how_many_changes_there_were(self):
        self.seed()
        with ON:
            body = self.get(days=7).json()
        for agent in body["agents"]:
            self.assertLess(agent["changes"], 10)

    def test_period_and_project_filters(self):
        self.seed()
        other = self._project("OTH", [self.user, self.user2])
        t3 = self.task(project=other)
        self.act(t3, self.user, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=3 * 24)
        self.act(t3, self.user2, A.STATUS, "Closed", "Open", via=APP, hours_ago=2 * 24)
        with ON:
            one_day = self.get(days=1).json()
            only_other = self.get(days=7, project_id=other.project_id).json()
            only_first = self.get(days=7, project_id=self.project.project_id).json()
        self.assertEqual(one_day["agents"], [])
        self.assertEqual([a["agent"] for a in only_other["agents"]], ["claude"])
        self.assertEqual(only_other["agents"][0]["closes_reopened"], {"count": 1, "of": 1})
        self.assertEqual(only_other["agents"][0]["calls_refused"], {"count": 0, "of": 0})
        claude = next(a for a in only_first["agents"] if a["agent"] == "claude")
        self.assertEqual(claude["closes_reopened"], {"count": 1, "of": 1})

    def test_nothing_changed_by_the_apps_is_an_empty_list(self):
        with ON:
            body = self.get(days=31).json()
        self.assertEqual((body["agents"], body["items"]), ([], []))

    def test_bad_queries_and_other_teams(self):
        with ON:
            self.authenticate(self.user)
            self.assertEqual(self.client.get(URL).status_code, 400)
            self.assertEqual(self.get(days=0).status_code, 400)
            self.assertEqual(self.get(days=99).status_code, 400)
            self.assertEqual(self.get(agent="cursor").status_code, 400)
            self.assertEqual(self.get(user_id="nope").status_code, 400)
            missing = self.get(team_id="00000000-0000-0000-0000-000000000000")
        self.assertEqual(missing.status_code, 404)

    def test_a_body_is_never_in_the_answer(self):
        t = self.task()
        self.act(
            t,
            self.user,
            TaskActivityActionType.DESCRIPTION,
            None,
            [{"type": "paragraph", "content": [{"type": "text", "text": "secret plan"}]}],
            via=CLAUDE,
            hours_ago=5,
            previousBodyKept=True,
        )
        self.act(t, self.user2, TaskActivityActionType.DESCRIPTION, None, [], via=APP, hours_ago=3)
        with ON:
            body = self.get(days=7).json()
        self.assertEqual(body["agents"][0]["bodies_edited"], {"count": 1, "of": 1})
        self.assertNotIn("secret plan", str(body))
