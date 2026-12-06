"""MIP-2952: `GET /api/v2/agent/work/?run_id=`, the changes of one of the viewer's own sessions.

The Agent Activity tab opens a session's changes in a dialog. The list must hold every change of
that session (past the first page too), only the viewer's own writes, only from that session's
app and time span, and a run id that is not the viewer's answers 404 like an unknown one.
"""

from datetime import timedelta

from django.utils import timezone

from origin.models.common.agent_call_models import AgentCall
from origin.models.common.team_models import TeamMaster
from origin.models.task.task_activity_models import TaskActivity
from origin.tests.test_agent_work import CLAUDE, KEY, URL, _Base

RUN = "a" * 32
OTHER_RUN = "b" * 32
THEIRS = "c" * 32


def _call(user, team, run, ts, **kw):
    fields = {
        "user": user,
        "team": team,
        "credential_kind": "oauth",
        "credential_id": "cred-1",
        "app_family": "claude",
        "run_id": run,
        "tool": "update_task",
        "op": "write",
        "outcome": "ok",
        "targets": [],
        "count": 1,
    }
    fields.update(kw)
    row = AgentCall.objects.create(**fields)
    AgentCall.objects.filter(pk=row.pk).update(ts=ts)
    return row


class TheRunFilter(_Base):
    def setUp(self):
        super().setUp()
        self.t0 = timezone.now() - timedelta(hours=3)
        _call(self.user, self.team, RUN, self.t0)
        _call(self.user, self.team, RUN, self.t0 + timedelta(minutes=10))
        _call(self.user2, self.team, THEIRS, self.t0)

    def write(self, actor, via, minutes):
        row = self.act(actor, via)
        TaskActivity.objects.filter(pk=row.pk).update(
            ts_created_at=self.t0 + timedelta(minutes=minutes)
        )
        return row

    def ids(self, **params):
        return [i["id"] for i in self.items(self.user, **params)]

    def test_it_lists_only_the_changes_inside_the_session_by_the_viewer_with_that_app(self):
        inside = [self.write(self.user, CLAUDE, m) for m in (0, 5, 10)]
        self.write(self.user, CLAUDE, 30)  # after the session
        self.write(self.user, CLAUDE, -30)  # before it
        self.write(self.user, KEY, 5)  # another app
        self.write(self.user2, CLAUDE, 5)  # a teammate's change in the same window
        got = self.ids(run_id=RUN)
        self.assertCountEqual(got, [f"activity:{r.activity_id}" for r in inside])

    def test_it_pages_past_the_first_page(self):
        rows = [self.write(self.user, CLAUDE, m % 10) for m in range(5)]
        first = self.get(self.user, run_id=RUN, limit=2)
        self.assertIsNotNone(first["next_cursor"])
        seen = [i["id"] for g in first["groups"] for i in g["items"]]
        cursor = first["next_cursor"]
        while cursor:
            page = self.get(self.user, run_id=RUN, limit=2, cursor=cursor)
            seen += [i["id"] for g in page["groups"] for i in g["items"]]
            cursor = page["next_cursor"]
        self.assertCountEqual(seen, [f"activity:{r.activity_id}" for r in rows])

    def test_a_teammates_run_is_a_404_and_shows_nothing(self):
        self.write(self.user2, CLAUDE, 0)
        self.authenticate(self.user)
        res = self.client.get(URL, {"team_id": str(self.team.team_id), "run_id": THEIRS})
        self.assertEqual(res.status_code, 404)

    def test_an_unknown_or_overlong_run_is_a_404(self):
        self.authenticate(self.user)
        for run in ("f" * 32, "x" * 80):
            res = self.client.get(URL, {"team_id": str(self.team.team_id), "run_id": run})
            self.assertEqual(res.status_code, 404)

    def test_a_run_of_another_team_is_a_404(self):
        other_team = TeamMaster.objects.create(team_name="Elsewhere", owner=self.user)
        _call(self.user, other_team, OTHER_RUN, self.t0)
        self.authenticate(self.user)
        res = self.client.get(URL, {"team_id": str(self.team.team_id), "run_id": OTHER_RUN})
        self.assertEqual(res.status_code, 404)

    def test_without_run_id_nothing_changes(self):
        self.write(self.user, CLAUDE, 30)
        self.assertEqual(len(self.ids()), 1)
