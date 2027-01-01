"""MIP-4201: `GET /api/v2/agent/board/`, the Inbox's "Agent work" tab.

What these tests pin is mostly what a list may NOT claim: a read is not work, filing a task is not
working on it, a colleague's app is never shown, "finished" is a report from today, "planned" is not
started, and a task the viewer can not open is nowhere. Also that the number of queries does not
grow with the workspace.
"""

from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from oauth2_provider.models import Application

from origin.models.common.agent_call_models import AgentCall
from origin.models.common.api_key_models import ApiKey
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.team_models import TeamMaster
from origin.models.common.trial_models import CoreTrial
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster, ProjectMembers, ProjectStatus
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.models.task.task_question_models import TaskQuestion
from origin.search_engine import quota
from origin.tests.test_base import BaseAPITestCase

URL = "/api/v2/agent/board/"

CLAUDE = {"kind": "oauth", "app": "claude", "connection_id": "conn-1", "client_name": "My Claude"}
KEY = {"kind": "api_key", "key_id": "k-1", "key_name": "Laptop", "key_prefix": "gk_x"}
SECTIONS = ("active", "finished", "planned", "unconfirmed")


class _Base(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = self.make_project("Launch", "LAU", members=(self.user, self.user2))

    def make_project(self, name, code, *, members, owner=None):
        owner = owner or members[0]
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name=name,
            code=code,
            owner=owner,
            project_system_user=owner,
        )
        for member in members:
            ProjectMembers.objects.create(team=self.team, project=project, attendee=member)
        return project

    def task(self, title="Spec", status="WIP", *, assignee="me", project=None, **extra):
        task = TaskMaster.objects.create(
            team=self.team,
            project=project or self.project,
            reporter=extra.pop("reporter", self.user),
            assignee=self.user if assignee == "me" else assignee,
            title=title,
            status=status,
            **extra,
        )
        TaskActivity.objects.filter(task=task).delete()  # the setup rows carry no `via`
        return task

    def act(
        self,
        task,
        *,
        actor=None,
        via=CLAUDE,
        action="status_changed",
        new="WIP",
        minutes_ago=0,
        **metadata,
    ):
        if via is not None:
            metadata["via"] = via
        row = TaskActivity.objects.create(
            team=self.team,
            project=task.project,
            task=task,
            actor=actor or self.user,
            action_type=action,
            new_value=new,
            metadata=metadata,
        )
        self.stamp(task, row, minutes_ago)
        return row

    def stamp(self, task, row, minutes_ago):
        """Date a history row, and move the task's `last_progress_at` as `_record` would."""
        at = timezone.now() - timedelta(minutes=minutes_ago)
        TaskActivity.objects.filter(pk=row.pk).update(ts_created_at=at)
        task.refresh_from_db(fields=["last_progress_at"])
        if task.last_progress_at is None or task.last_progress_at < at:
            TaskMaster.objects.filter(pk=task.pk).update(last_progress_at=at)

    def comment(self, task, text, comment_id, *, actor=None, via=CLAUDE, minutes_ago=0):
        """A comment and the history row its signal writes, then marked as the app's."""
        comment = TaskComments.objects.create(
            task=task,
            sender=actor or self.user,
            comment_id=comment_id,
            comment_body=[{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
        )
        row = TaskActivity.objects.get(
            task=task, action_type="comment_added", metadata__commentId=comment_id
        )
        metadata = {**row.metadata, **({"via": via} if via else {})}
        TaskActivity.objects.filter(pk=row.pk).update(actor=actor or self.user, metadata=metadata)
        self.stamp(task, row, minutes_ago)
        return comment

    def call(self, task, *, user=None, op="write", tool="update_task", minutes_ago=0, **extra):
        row = AgentCall.objects.create(
            user=user or self.user,
            team=self.team,
            credential_kind="oauth",
            credential_id="cred",
            app_family="claude",
            run_id="run-1",
            tool=tool,
            op=op,
            outcome=extra.pop("outcome", "ok"),
            targets=[{"type": "task", "id": str(task.task_id)}],
        )
        AgentCall.objects.filter(pk=row.pk).update(
            ts=timezone.now() - timedelta(minutes=minutes_ago)
        )
        return row

    def get(self, viewer=None, **params):
        self.authenticate(viewer or self.user)
        res = self.client.get(URL, {"team_id": str(self.team.team_id), **params})
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def ids(self, data, section):
        return [row["task_id"] for row in data[section]["items"]]

    def assertNowhere(self, data, task):
        for section in SECTIONS:
            self.assertNotIn(task.task_id, self.ids(data, section), section)

    def assertOnlyIn(self, data, task, wanted):
        for section in SECTIONS:
            held = task.task_id in self.ids(data, section)
            self.assertEqual(held, section == wanted, f"{section}: {self.ids(data, section)}")


class TheContract(_Base):
    def test_a_signed_in_member_of_the_team_only(self):
        res = self.client.get(URL, {"team_id": str(self.team.team_id)})
        self.assertIn(res.status_code, (401, 403))
        outsider = self.user2.__class__.objects.create_user(
            username="outsider", email="outsider@example.com", password="pw-outsider-1"
        )
        self.authenticate(outsider)
        self.assertEqual(self.client.get(URL, {"team_id": str(self.team.team_id)}).status_code, 404)
        self.assertEqual(
            self.client.get(URL, {"team_id": str(self.team.team_id), "summary": 1}).status_code, 404
        )

    def test_team_id_is_required(self):
        self.authenticate(self.user)
        self.assertEqual(self.client.get(URL).status_code, 400)
        self.assertEqual(self.client.get(URL, {"team_id": "x"}).status_code, 400)

    def test_empty(self):
        data = self.get()
        self.assertFalse(data["connected"])
        self.assertIsNone(data["trial_ends_at"])
        for section in SECTIONS:
            self.assertEqual(data[section], {"items": [], "total": 0})


class Connected(_Base):
    def connect(self, **extra):
        app = Application.objects.create(
            name="Claude",
            client_type="public",
            authorization_grant_type="authorization-code",
            redirect_uris="https://example.com/cb",
        )
        McpConnection.objects.create(
            user=self.user, application=app, default_team=self.team, **extra
        )

    def test_summary_is_two_facts(self):
        self.assertEqual(self.get(summary=1), {"connected": False, "trial_ends_at": None})
        self.connect()
        self.assertEqual(self.get(summary=1), {"connected": True, "trial_ends_at": None})

    def test_a_revoked_connection_was_still_a_connection(self):
        self.connect(revoked_at=timezone.now())
        self.assertTrue(self.get(summary=1)["connected"])

    def test_a_key_used_by_an_app_counts_and_a_rest_script_does_not(self):
        self.call(self.task(), op="read", tool="rest_get_task")
        self.assertFalse(self.get(summary=1)["connected"])
        self.call(self.task(), op="read", tool="get_task")
        self.assertTrue(self.get(summary=1)["connected"])

    def test_a_used_api_key_counts(self):
        key = ApiKey.objects.create(
            user=self.user, team=self.team, name="k", prefix="gk_1", key_hash="h"
        )
        self.assertFalse(self.get(summary=1)["connected"])
        ApiKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now())
        self.assertTrue(self.get(summary=1)["connected"])

    def test_a_colleagues_connection_is_not_mine(self):
        self.call(self.task(), user=self.user2)
        self.assertFalse(self.get(summary=1)["connected"])

    def test_the_trial_end_shows_only_while_it_runs(self):
        trial = CoreTrial.objects.create(user=self.user, ends_at=timezone.now() + timedelta(days=3))
        quota.invalidate_effective_tier([str(self.user.id)])
        self.assertEqual(self.get(summary=1)["trial_ends_at"], trial.ends_at.isoformat())
        CoreTrial.objects.filter(pk=trial.pk).update(ends_at=timezone.now() - timedelta(days=1))
        quota.invalidate_effective_tier([str(self.user.id)])
        self.assertIsNone(self.get(summary=1)["trial_ends_at"])

    def test_no_trial_line_for_a_person_with_a_plan(self):
        CoreTrial.objects.create(user=self.user, ends_at=timezone.now() + timedelta(days=3))
        CustomUser.objects.filter(pk=self.user.pk).update(tier="core")
        quota.invalidate_effective_tier([str(self.user.id)])
        self.assertIsNone(self.get(summary=1)["trial_ends_at"])


class ActiveNow(_Base):
    def test_a_write_in_the_last_half_hour(self):
        task = self.task()
        self.call(task, minutes_ago=2)
        data = self.get()
        self.assertOnlyIn(data, task, "active")
        row = data["active"]["items"][0]
        self.assertEqual(row["app"], "claude")
        self.assertEqual(row["display_id"], task.display_id)
        self.assertEqual(row["project_name"], "Launch")

    def test_reading_is_not_working_on_it(self):
        task = self.task(status="Open")
        self.call(task, op="read", tool="get_task")
        self.assertNowhere(self.get(), task)

    def test_a_refused_write_is_not_a_change(self):
        task = self.task(status="Open")
        self.call(task, outcome="refused_scope")
        self.assertNowhere(self.get(), task)

    def test_a_colleagues_app_is_never_shown(self):
        task = self.task()
        self.call(task, user=self.user2)
        self.act(task, actor=self.user2)
        self.assertNowhere(self.get(), task)

    def test_a_change_by_hand_is_not_an_apps(self):
        task = self.task()
        self.act(task, via=None)
        self.assertNowhere(self.get(), task)

    def test_without_the_call_log_the_history_says_it(self):
        task = self.task(status="Pending", assignee=self.user2)
        self.act(task, via=KEY, new="Pending", minutes_ago=5)
        data = self.get()
        self.assertOnlyIn(data, task, "active")
        self.assertEqual(data["active"]["items"][0]["app"], "api_key")

    def test_filing_a_task_is_not_working_on_it(self):
        task = self.task(status="Open", due_date=timezone.now().date())
        self.call(task, tool="create_task")
        self.act(task, action="created", new={"status": "Open"})
        data = self.get()
        self.assertOnlyIn(data, task, "planned")

    def test_a_change_after_filing_is_work(self):
        task = self.task(status="Open", due_date=timezone.now().date())
        self.act(task, action="created", new={"status": "Open"}, minutes_ago=3)
        self.comment(task, "Looking at it", 1)
        self.assertOnlyIn(self.get(), task, "active")

    def test_a_task_filed_as_in_progress_is_active(self):
        task = self.task()
        self.act(task, action="created", new={"status": "WIP"})
        self.assertOnlyIn(self.get(), task, "active")

    def test_newest_first(self):
        old, new = self.task("old"), self.task("new")
        self.call(old, minutes_ago=20)
        self.call(new, minutes_ago=1)
        self.assertEqual(self.ids(self.get(), "active"), [new.task_id, old.task_id])


class FinishedToday(_Base):
    def close(self, task, **kwargs):
        TaskMaster.objects.filter(pk=task.pk).update(status="Closed")
        return self.act(task, new="Closed", **kwargs)

    def test_closed_by_my_app_today(self):
        task = self.task()
        self.close(task, minutes_ago=0)
        self.call(task)
        data = self.get()
        self.assertOnlyIn(data, task, "finished")
        self.assertEqual(data["finished"]["items"][0]["app"], "claude")
        self.assertIsNotNone(data["finished"]["items"][0]["at"])

    def test_not_when_closed_by_hand_or_by_a_colleagues_app(self):
        by_hand, theirs = self.task("a"), self.task("b")
        self.close(by_hand, via=None)
        self.close(theirs, actor=self.user2)
        data = self.get()
        self.assertNowhere(data, by_hand)
        self.assertNowhere(data, theirs)

    def test_not_yesterday(self):
        task = self.task()
        self.close(task, minutes_ago=60 * 25)
        self.assertNowhere(self.get(), task)

    def test_today_is_the_viewers_day(self):
        self.user.__class__.objects.filter(pk=self.user.pk).update(timezone="Asia/Tokyo")
        self.user.refresh_from_db()
        task = self.task()
        row = self.close(task)
        # 01:00 in Tokyo on the 2nd is 16:00 UTC on the 1st.
        now = datetime(2027, 1, 1, 16, 0, tzinfo=dt_timezone.utc)
        for hour, wanted in ((15, 1), (14, 0)):  # 00:30 Tokyo today, 23:30 yesterday
            with self.subTest(hour=hour):
                at = now.replace(hour=hour, minute=30)
                TaskActivity.objects.filter(pk=row.pk).update(ts_created_at=at)
                TaskMaster.objects.filter(pk=task.pk).update(ts_updated_at=at, last_progress_at=at)
                with patch("django.utils.timezone.now", return_value=now):
                    self.assertEqual(len(self.ids(self.get(), "finished")), wanted)

    def test_not_when_a_person_closed_it_again(self):
        task = self.task()
        self.close(task, minutes_ago=30)
        self.act(task, via=None, new="Open", minutes_ago=20)
        self.close(task, via=None, minutes_ago=10)
        self.assertNowhere(self.get(), task)

    def test_not_when_a_merge_closed_it_again(self):
        task = self.task()
        self.close(task, minutes_ago=30)
        self.act(task, via=None, new="Open", minutes_ago=20)
        self.act(task, via=None, new="Closed", minutes_ago=10, closedByPrMerge="1")
        self.assertNowhere(self.get(), task)

    def test_filed_as_already_done(self):
        task = self.task(status="Closed")
        self.act(task, action="created", new={"status": "Closed"})
        self.assertOnlyIn(self.get(), task, "finished")

    def test_not_when_reopened(self):
        task = self.task(status="Open")
        self.act(task, new="Closed", minutes_ago=50)
        self.assertNowhere(self.get(), task)


class Planned(_Base):
    def planned(self, title="t", **extra):
        via = extra.pop("via", CLAUDE)
        task = self.task(title, "Open", **extra)
        self.act(task, via=via, action="created", new={"status": "Open"}, minutes_ago=60 * 48)
        return task

    def test_due_today_or_earlier_or_ready(self):
        today = timezone.now().date()
        ready = ProjectStatus.objects.create(
            project=self.project, name="Ready", category="Open", builtin_key="In Review"
        )
        renamed = ProjectStatus.objects.create(
            project=self.make_project("Two", "TWO", members=(self.user,)),
            name="Go",
            category="Open",
            builtin_key="In Review",
        )
        due = self.planned("due", due_date=today)
        late = self.planned("late", due_date=today - timedelta(days=4))
        marked = self.planned("ready", custom_status=ready)
        under_another_name = self.planned("go", custom_status=renamed, project=renamed.project)
        later = self.planned("later", due_date=today + timedelta(days=2))
        no_date = self.planned("none")
        data = self.get()
        self.assertEqual(
            self.ids(data, "planned"),
            [late.task_id, due.task_id, marked.task_id, under_another_name.task_id],
        )
        self.assertNowhere(data, later)
        self.assertNowhere(data, no_date)
        self.assertIsNone(data["planned"]["items"][0]["at"])

    def test_only_mine_and_only_what_an_app_wrote(self):
        today = timezone.now().date()
        theirs = self.planned("theirs", due_date=today, assignee=self.user2)
        by_hand = self.planned("hand", due_date=today, via=None)
        data = self.get()
        self.assertNowhere(data, theirs)
        self.assertNowhere(data, by_hand)

    def test_by_due_date_then_priority(self):
        today = timezone.now().date()
        low = self.planned("low", due_date=today, priority="Low")
        high = self.planned("high", due_date=today, priority="Critical")
        self.assertEqual(self.ids(self.get(), "planned"), [high.task_id, low.task_id])


class NotConfirmed(_Base):
    def test_in_progress_with_an_old_sign(self):
        task = self.task()
        self.act(task, minutes_ago=60 * 24 * 12)
        data = self.get()
        self.assertOnlyIn(data, task, "unconfirmed")
        self.assertEqual(data["unconfirmed"]["items"][0]["app"], "claude")

    def test_the_call_log_can_be_the_newest_sign(self):
        task = self.task()
        self.act(task, minutes_ago=600)
        self.call(task, minutes_ago=45)
        at = self.get()["unconfirmed"]["items"][0]["at"]
        self.assertGreater(at, (timezone.now() - timedelta(minutes=50)).isoformat())

    def test_no_sign_from_an_app_is_not_agent_work(self):
        task = self.task()
        self.act(task, via=None)
        self.assertNowhere(self.get(), task)

    def test_only_my_own_tasks(self):
        task = self.task(assignee=self.user2)
        self.act(task, minutes_ago=90)
        self.assertNowhere(self.get(), task)


class LeftOut(_Base):
    def test_a_milestones_own_row(self):
        task = self.task(is_milestone=True)
        self.call(task)
        self.assertNowhere(self.get(), task)

    def test_a_parent_in_progress_only_through_its_child(self):
        parent = self.task("parent")
        between = self.task("between", "Open", parent_task_id=parent.task_id)
        child = self.task("child", parent_task_id=between.task_id)
        self.act(parent, new="WIP", minutes_ago=1)  # moved to WIP because the child is
        self.call(parent, minutes_ago=1)
        self.act(child, minutes_ago=90)
        data = self.get()
        self.assertNowhere(data, parent)
        self.assertOnlyIn(data, child, "unconfirmed")

    def test_a_parent_the_app_wrote_on_is_active(self):
        parent = self.task("parent")
        self.task("child", parent_task_id=parent.task_id)
        self.comment(parent, "The plan is set", 1)
        self.assertOnlyIn(self.get(), parent, "active")

    def test_a_side_effect_is_not_work(self):
        moved, derived = self.task("moved"), self.task("derived")
        self.act(moved, cascade="milestone_move")
        self.act(derived, derivedFromDependencies=True)
        data = self.get()
        self.assertNowhere(data, moved)
        self.assertNowhere(data, derived)

    def test_a_task_of_another_teams_project(self):
        other = TeamMaster.objects.create(team_name="Other", owner=self.user2)
        project = self.make_project("Theirs", "THR", members=(self.user2, self.user))
        ProjectMaster.objects.filter(pk=project.pk).update(team=other)
        task = self.task(project=project)
        self.call(task)
        self.act(task)
        self.assertNowhere(self.get(), task)

    def test_a_task_under_a_closed_parent_is_not_in_progress(self):
        parent = self.task("parent", "Closed")
        child = self.task("child", parent_task_id=parent.task_id)
        self.act(child, minutes_ago=90)
        other = self.task("other", parent_task_id=parent.task_id)
        self.call(other)
        data = self.get()
        self.assertNowhere(data, child)
        self.assertNowhere(data, other)

    def test_a_task_i_can_not_open(self):
        hidden = self.make_project("Hidden", "HID", members=(self.user2,))
        task = self.task(project=hidden, assignee=self.user2, reporter=self.user2)
        self.call(task)
        self.act(task)
        self.assertNowhere(self.get(), task)

    def test_a_deleted_task(self):
        task = self.task()
        self.call(task)
        TaskMaster.objects.filter(pk=task.pk).update(is_deleted=True)
        self.assertNowhere(self.get(), task)

    @override_settings(AGENT_QUESTIONS=True)
    def test_a_task_with_an_open_question_is_only_in_needs_you(self):
        task = self.task()
        self.comment(task, "Which one?", 1)
        TaskQuestion.objects.create(
            team=self.team,
            task=task,
            comment_id=1,
            asked_by=self.user,
            decider=self.user,
            question="Which one?",
        )
        self.assertNowhere(self.get(), task)
        with override_settings(AGENT_QUESTIONS=False):
            self.assertOnlyIn(self.get(), task, "active")


class Updates(_Base):
    def test_the_last_three_newest_first(self):
        task = self.task()
        self.comment(task, "one", 1, minutes_ago=40)
        self.comment(task, "two\nlines", 2, minutes_ago=30)
        self.act(task, new="WIP", minutes_ago=20)
        gone = self.comment(task, "gone", 3, minutes_ago=10)
        TaskComments.objects.filter(pk=gone.pk).update(is_deleted=True)
        self.comment(task, "x" * 500, 4, actor=self.user2, minutes_ago=1)
        self.call(task)
        updates = self.get()["active"]["items"][0]["updates"]
        self.assertEqual([u["kind"] for u in updates], ["comment", "status", "comment"])
        self.assertEqual(len(updates[0]["text"]), 160)
        # A colleague by name, never by their app; my own app by its name.
        self.assertEqual((updates[0]["app"], updates[0]["name"]), (None, self.user2.username))
        self.assertEqual((updates[1]["app"], updates[1]["name"]), ("claude", None))
        self.assertEqual(updates[1]["status"], "WIP")
        self.assertEqual(updates[2]["text"], "two lines")

    def test_no_key_or_connection_name_leaves(self):
        task = self.task()
        self.act(task, via=KEY)
        self.comment(task, "done", 1, via=CLAUDE)
        text = repr(self.get())
        for secret in ("k-1", "Laptop", "gk_x", "conn-1", "My Claude"):
            self.assertNotIn(secret, text)


class Bounded(_Base):
    def fill(self, n):
        today = timezone.now().date()
        for i in range(n):
            wip = self.task(f"w{i}")
            self.act(wip, minutes_ago=90)
            active = self.task(f"a{i}")
            self.call(active)
            self.comment(active, "note", 1)
            open_ = self.task(f"p{i}", "Open", due_date=today)
            self.act(open_, action="created", new={"status": "Open"}, minutes_ago=90)

    def count(self):
        self.authenticate(self.user)
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(URL, {"team_id": str(self.team.team_id)})
        return len(ctx.captured_queries)

    def test_the_queries_do_not_grow_with_the_workspace(self):
        self.fill(2)
        few = self.count()
        self.fill(20)
        self.assertEqual(self.count(), few)
        self.assertLessEqual(few, 30)

    def test_a_long_list_is_cut_and_says_how_long_it_is(self):
        with patch("origin.services.agent_board.ITEMS_CAP", 3):
            self.fill(5)
            data = self.get()
        self.assertEqual(len(data["unconfirmed"]["items"]), 3)
        self.assertEqual(data["unconfirmed"]["total"], 5)
