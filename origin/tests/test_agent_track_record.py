"""MIP-2834: how the member's own AI apps' task changes held up (`agent_track_record`), and the MCP
tool `get_my_agent_track_record`.

The seeded data below is small enough to count by hand; each test says what it expects and why.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext, ToolError
from origin.search_engine.agent.tools.base import MCP_ONLY_REGISTRY
from origin.services import agent_track_record
from origin.services.task_body_restore import restore_task_body
from origin.tests.test_agent_sessions import _row as call_row
from origin.tests.test_base import BaseAPITestCase
from origin.views.public.mcp.tools import BY_NAME, published

A = TaskActivityActionType
NOW = timezone.now()
CLAUDE = {"kind": "oauth", "connection_id": "c1", "client_name": "Claude", "app": "claude"}
KEY = {"kind": "api_key", "key_id": "k1", "key_name": "script", "key_prefix": "gk_1"}
APP = {"kind": "app"}
BODY = [{"type": "paragraph", "content": [{"type": "text", "text": "spec"}]}]


class _Seed(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.carol = get_user_model().objects.create_user(
            username="carol", email="carol@example.com", password="x"
        )
        TeamMembers.objects.create(team=self.team, attendee=self.carol)
        self.project = self._project("PRJ", [self.user, self.user2, self.carol])

    def _project(self, code, members):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name=code,
            code=code,
            owner=members[0],
            project_system_user=members[0],
        )
        for m in members:
            ProjectMembers.objects.create(team=self.team, project=project, attendee=m)
        return project

    def task(self, project=None, **kw):
        return TaskMaster.objects.create(
            team=self.team,
            project=project or self.project,
            reporter=self.user2,
            title="T",
            status="Open",
            **kw,
        )

    def act(self, task, actor, action, old=None, new=None, *, via, hours_ago, **meta):
        metadata = dict(meta)
        if via is not None:
            metadata["via"] = via
        row = TaskActivity.objects.create(
            team=self.team,
            project=task.project,
            task=task,
            actor=actor,
            action_type=action,
            field_name={A.STATUS: "status", A.DUE_DATE: "due_date"}.get(action, "content"),
            old_value=old,
            new_value=new,
            metadata=metadata,
        )
        TaskActivity.objects.filter(pk=row.pk).update(
            ts_created_at=NOW - timedelta(hours=hours_ago)
        )
        return row

    def build(self, viewer=None, **kw):
        return agent_track_record.build(
            viewer_id=(viewer or self.user).id, team_id=str(self.team.team_id), now=NOW, **kw
        )

    def agent(self, out, label):
        return next(r for r in out["agents"] if r["agent"] == label)


class ClosesReopened(_Seed):
    def test_a_close_counts_only_when_the_next_status_change_is_a_person_reopening_it(self):
        t1, t2, t3 = self.task(), self.task(), self.task()
        a, b = self.user, self.user2
        # T1: Claude closes, B reopens a day later: counted.
        self.act(t1, a, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=48)
        self.act(t1, b, A.STATUS, "Closed", "Open", via=APP, hours_ago=24)
        # T2: Claude closes, Claude moves it to WIP, then B reopens: another change came between.
        self.act(t2, a, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=48)
        self.act(t2, a, A.STATUS, "Closed", "WIP", via=CLAUDE, hours_ago=40)
        self.act(t2, b, A.STATUS, "WIP", "Open", via=APP, hours_ago=30)
        # T3: closed and left closed.
        self.act(t3, a, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=10)
        claude = self.agent(self.build(), "claude")
        self.assertEqual(claude["closes_reopened"], {"count": 1, "of": 3})
        # T2's own Closed -> WIP by Claude is a status change too, and B's later change does not
        # set back "Closed", so it is not "changed back".
        self.assertEqual(claude["status_changed_back"], {"count": 0, "of": 1})

    def test_a_reopen_long_after_still_counts(self):
        t = self.task()
        self.act(t, self.user, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=20 * 24)
        self.act(t, self.user2, A.STATUS, "Closed", "Open", via=APP, hours_ago=24)
        self.assertEqual(self.agent(self.build(), "claude")["closes_reopened"]["count"], 1)


class ChangedBack(_Seed):
    def test_status_set_back_within_two_days_and_only_to_the_value_replaced(self):
        t4, t5, t6 = self.task(), self.task(), self.task()
        a, b = self.user, self.user2
        self.act(t4, a, A.STATUS, "Open", "WIP", via=KEY, hours_ago=40)
        self.act(t4, b, A.STATUS, "WIP", "Open", via=APP, hours_ago=10)  # 30 h later: counted
        self.act(t5, a, A.STATUS, "Open", "WIP", via=KEY, hours_ago=100)
        self.act(t5, b, A.STATUS, "WIP", "Open", via=APP, hours_ago=28)  # 72 h later: too late
        self.act(t6, a, A.STATUS, "Open", "WIP", via=KEY, hours_ago=5)
        self.act(t6, b, A.STATUS, "WIP", "Blocked", via=APP, hours_ago=3)  # not set back
        key = self.agent(self.build(), "api_key")
        self.assertEqual(key["status_changed_back"], {"count": 1, "of": 3})
        self.assertEqual(key["closes_reopened"], {"count": 0, "of": 0})

    def test_due_date_set_back(self):
        t7 = self.task()
        self.act(t7, self.user, A.DUE_DATE, "2026-12-10", "2026-12-20", via=CLAUDE, hours_ago=30)
        self.act(t7, self.user2, A.DUE_DATE, "2026-12-20", "2026-12-10", via=APP, hours_ago=8)
        self.assertEqual(
            self.agent(self.build(), "claude")["due_date_changed_back"], {"count": 1, "of": 1}
        )

    def test_a_cleared_date_set_back_to_none_counts(self):
        t = self.task()
        self.act(t, self.user, A.DUE_DATE, None, "2026-12-20", via=CLAUDE, hours_ago=30)
        self.act(t, self.user2, A.DUE_DATE, "2026-12-20", None, via=APP, hours_ago=8)
        self.assertEqual(self.agent(self.build(), "claude")["due_date_changed_back"]["count"], 1)


class Bodies(_Seed):
    def test_restored_and_edited(self):
        t8, t9 = self.task(), self.task()
        a, b = self.user, self.user2
        r8 = self.act(t8, a, A.DESCRIPTION, BODY, via=CLAUDE, hours_ago=30, previousBodyKept=True)
        self.act(
            t8,
            b,
            A.DESCRIPTION,
            BODY,
            via=APP,
            hours_ago=20,
            previousBodyKept=True,
            restoredFrom=r8.activity_id,
        )
        self.act(t9, a, A.DESCRIPTION, BODY, via=CLAUDE, hours_ago=30, previousBodyKept=True)
        self.act(t9, b, A.DESCRIPTION, via=APP, hours_ago=25)
        claude = self.agent(self.build(), "claude")
        self.assertEqual(claude["bodies_restored"], {"count": 1, "of": 2})
        self.assertEqual(claude["bodies_edited"], {"count": 2, "of": 2})
        # Two distinct changes were changed by a person; a body rewrite is one change, not two.
        self.assertEqual(claude["summary"], "Changed by a person soon after: 2 of 2 changes.")

    def test_the_restore_service_names_the_row_it_put_back(self):
        t = self.task(content=[{"type": "paragraph", "content": []}])
        kept = self.act(
            t, self.user, A.DESCRIPTION, BODY, via=CLAUDE, hours_ago=2, previousBodyKept=True
        )
        with mock.patch("origin.services.collab_push.push_task_body"):
            restore_task_body(task=t, activity_id=kept.activity_id, actor_id=self.user2.id)
        row = (
            TaskActivity.objects.filter(task=t, action_type=A.DESCRIPTION)
            .order_by("-activity_id")
            .first()
        )
        self.assertEqual(row.metadata.get("restoredFrom"), kept.activity_id)
        self.assertTrue(row.metadata.get("previousBodyKept"))


class Calls(_Seed):
    def test_refused_calls_and_sessions_with_no_completion_comment(self):
        a = self.user
        for i in range(10):
            call_row(a, self.team, "r" * 32, outcome="refused_limit" if i < 2 else "ok")
        s1, s2, s3 = "1" * 32, "2" * 32, "3" * 32
        call_row(a, self.team, s1, tool="update_task", op="write")
        call_row(a, self.team, s1, tool="add_comment", op="write")
        call_row(a, self.team, s2, tool="update_task", op="write")
        call_row(a, self.team, s3, tool="get_task", op="read")
        claude = self.agent(self.build(), "claude")
        self.assertEqual(claude["calls_refused"], {"count": 2, "of": 14})
        self.assertEqual(claude["sessions_without_completion_comment"], {"count": 1, "of": 2})


class OnlyTheCallersOwn(_Seed):
    def test_another_members_apps_never_show(self):
        t = self.task()
        self.act(t, self.carol, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=30)
        self.act(t, self.user2, A.STATUS, "Closed", "Open", via=APP, hours_ago=20)
        call_row(self.carol, self.team, "c" * 32, outcome="refused_scope")
        mine = self.build()
        self.assertEqual(mine["agents"], [])
        self.assertEqual(mine["items"], [])
        carol = self.build(viewer=self.carol)
        self.assertEqual(self.agent(carol, "claude")["closes_reopened"], {"count": 1, "of": 1})
        self.assertEqual(self.agent(carol, "claude")["calls_refused"], {"count": 1, "of": 1})

    def test_automatic_rows_are_not_app_changes(self):
        t = self.task()
        self.act(
            t, self.user, A.STATUS, "WIP", "Closed", via=KEY, hours_ago=30, closedByPrMerge=True
        )
        self.act(
            t,
            self.user,
            A.STATUS,
            "Open",
            "Blocked",
            via=KEY,
            hours_ago=29,
            derivedFromDependencies=True,
        )
        self.act(
            t,
            self.user,
            A.STATUS,
            "Blocked",
            "WIP",
            via=KEY,
            hours_ago=28,
            cascade="milestone_move",
        )
        self.assertEqual(self.build()["agents"], [])

    def test_a_person_is_the_web_app_only(self):
        t = self.task()
        self.act(t, self.user, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=30)
        self.act(t, self.user2, A.STATUS, "Closed", "Open", via={"kind": "agent"}, hours_ago=20)
        self.assertEqual(self.agent(self.build(), "claude")["closes_reopened"]["count"], 0)

    def test_a_task_the_caller_cannot_open_drops_out(self):
        hidden = self.task(project=self._project("HID", [self.user2]))
        self.act(hidden, self.user, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=30)
        self.act(hidden, self.user2, A.STATUS, "Closed", "Open", via=APP, hours_ago=20)
        self.assertEqual(self.build()["agents"], [])

    def test_the_window(self):
        t = self.task()
        self.act(t, self.user, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=10 * 24)
        self.assertEqual(self.build(days=7)["agents"], [])
        self.assertEqual(self.agent(self.build(days=14), "claude")["closes_reopened"]["of"], 1)


class Items(_Seed):
    def test_items_link_to_the_task_and_both_rows(self):
        t = self.task()
        close = self.act(t, self.user, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=30)
        reopen = self.act(t, self.user2, A.STATUS, "Closed", "Open", via=APP, hours_ago=6)
        [item] = self.build()["items"]
        self.assertEqual(item["measure"], "closes_reopened")
        self.assertEqual(item["task_id"], t.task_id)
        self.assertEqual(item["display_id"], t.display_id)
        self.assertEqual(item["project_id"], self.project.project_id)
        self.assertEqual(item["agent_activity_id"], close.activity_id)
        self.assertEqual(item["person_activity_id"], reopen.activity_id)
        self.assertEqual(item["hours_between"], 24.0)

    def test_the_query_count_does_not_grow(self):
        def seed(n):
            for _ in range(n):
                t = self.task()
                self.act(t, self.user, A.STATUS, "WIP", "Closed", via=CLAUDE, hours_ago=30)
                self.act(t, self.user2, A.STATUS, "Closed", "Open", via=APP, hours_ago=6)
            call_row(self.user, self.team, "q" * 32, tool="update_task", op="write")

        seed(1)
        with CaptureQueriesContext(connection) as one:
            self.build()
        seed(30)
        with CaptureQueriesContext(connection) as many:
            out = self.build()
        self.assertEqual(self.agent(out, "claude")["closes_reopened"], {"count": 31, "of": 31})
        self.assertEqual(len(out["items"]), agent_track_record.MAX_ITEMS)
        self.assertEqual(len(one.captured_queries), len(many.captured_queries))
        # The access rule's project lookups (3), the app rows, the later rows, the call totals, the
        # sessions and the display ids.
        self.assertEqual(len(many.captured_queries), 8)


class TheTool(_Seed):
    def ctx(self):
        return ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))

    def test_listed_only_while_the_switch_is_on(self):
        entry = BY_NAME["get_my_agent_track_record"]
        self.assertFalse(published(entry))
        with override_settings(AGENT_TRACK_RECORD=True):
            self.assertTrue(published(entry))

    def test_days_must_be_one_of_the_windows(self):
        tool = MCP_ONLY_REGISTRY["get_my_agent_track_record"]
        with self.assertRaisesMessage(ToolError, "7, 14, 31"):
            tool.run({"days": 30}, self.ctx())
        with self.assertRaisesMessage(ToolError, "claude"):
            tool.run({"agent": "cursor"}, self.ctx())

    def test_an_answer_with_nothing_to_say(self):
        out = MCP_ONLY_REGISTRY["get_my_agent_track_record"].run({}, self.ctx())
        self.assertEqual(out["agents"], [])
        self.assertEqual(out["window"]["days"], 31)
        self.assertIn("never 'wrong'", out["wording"])
