"""`list_tasks` with `task_ids` and `latest_comment` (MIP-4223), through the MCP endpoint."""

from __future__ import annotations

import json

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.common.agent_call_models import AgentCall
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.task_models import TaskComments
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.list_tasks import LIST_TASKS
from origin.tests.test_mcp_open_work import OpenWorkBase
from origin.views.public.mcp import latest_comment


class LatestCommentTests(OpenWorkBase):
    def _list(self, **args):
        text, is_error = self._tool_text(self._call("list_tasks", args))
        self.assertFalse(is_error, text)
        self.text = text
        return json.loads(text[text.index("\n{") + 1 :])

    def test_named_tasks_come_with_their_status_and_newest_comment(self):
        paper = self._task("Order paper", "Pending")
        self._comment(paper, "First.")
        self._comment(paper, "The printer rang: **Friday**.")
        ink = self._task("Order ink")
        self._task("Not asked for")
        gone = self._comment(ink, "Taken back.")
        TaskComments.objects.filter(pk=gone.pk).update(is_deleted=True)

        body = self._list(task_ids=[paper.display_id, str(ink.task_id)], latest_comment=True)
        rows = {r["title"]: r for r in body["tasks"]}
        self.assertEqual(set(rows), {"Order paper", "Order ink"})
        comment = rows["Order paper"]["latest_comment"]
        self.assertEqual(rows["Order paper"]["status"], "Pending")
        self.assertIn("The printer rang: **Friday**.", comment["text"])
        self.assertEqual((comment["comment_id"], comment["by"]), (2, self.user.username))
        self.assertTrue(comment["at"])
        self.assertNotIn("cut", comment)
        self.assertIsNone(rows["Order ink"]["latest_comment"])
        self.assertNotIn("not_listed", body)

    def test_the_newest_comment_and_the_who_is_on_it_mark_share_a_row(self):
        task = self._task("Order paper")
        self._comment(task, "Sent.")
        AgentCall.objects.create(
            user=self.user,
            team=self.team,
            credential_kind="oauth",
            credential_id="another-session",
            app_family="chatgpt",
            run_id="another-run",
            tool="update_task",
            op="write",
            outcome="ok",
            targets=[{"type": "task", "id": str(task.task_id)}],
        )
        (row,) = self._list(task_ids=[task.display_id], latest_comment=True)["tasks"]
        self.assertIn("Sent.", row["latest_comment"]["text"])
        self.assertIn("chatgpt", row["recent_agent"])

    def test_genos_own_note_says_so(self):
        task = self._task("Order paper")
        self._comment(task, "Merged.", sender=None)
        body = self._list(task_ids=[task.display_id], latest_comment=True)
        self.assertEqual(body["tasks"][0]["latest_comment"]["by"], "Genos")

    def test_a_reference_that_cannot_be_listed_is_named_and_says_nothing_more(self):
        mine = self._task("Order paper")
        hidden = ProjectMaster.objects.create(
            team=self.team,
            project_name="Secret",
            code="SEC",
            owner=self.user2,
            project_system_user=self.user2,
        )
        theirs = self._task(
            "Theirs", project=hidden, milestone=None, assignee=None, reporter_id=self.user2.id
        )
        self._comment(theirs, "Do not show me.", sender=self.user2)
        asked = [mine.display_id, str(theirs.task_id), "SEC-1", "987654321", "nonsense"]
        body = self._list(task_ids=asked, latest_comment=True)
        self.assertEqual([r["title"] for r in body["tasks"]], ["Order paper"])
        self.assertEqual(body["not_listed"], asked[1:])
        self.assertNotIn("Do not show me", self.text)

    def test_a_later_page_does_not_call_an_earlier_pages_task_missing(self):
        ids = [self._task("One").display_id, self._task("Two").display_id]
        first = self._list(task_ids=ids, limit=1)
        second = self._list(task_ids=ids, limit=1, cursor=first["next_cursor"])
        self.assertEqual(len(second["tasks"]), 1)
        self.assertNotIn("not_listed", second)

    def test_nothing_readable_named_lists_nothing(self):
        self._task("Order paper")
        body = self._list(task_ids=["NOPE-1"])
        self.assertEqual(body["tasks"], [])

    def test_too_many_or_empty_is_refused(self):
        for task_ids in ([], ["1"] * (latest_comment.MAX_TASK_IDS + 1)):
            text, is_error = self._tool_text(self._call("list_tasks", {"task_ids": task_ids}))
            self.assertTrue(is_error, text)
            self.assertIn("task_ids", text)

    def test_long_comments_are_cut_to_share_one_budget(self):
        tasks = [self._task(f"Task {n}") for n in range(30)]
        for task in tasks:
            self._comment(task, "word " * 2_000)
        body = self._list(task_ids=[t.display_id for t in tasks], latest_comment=True)
        self.assertEqual(len(body["tasks"]), 30)  # more than the usual page of 20
        texts = [r["latest_comment"] for r in body["tasks"]]
        self.assertTrue(all(c["cut"] and c["text"].endswith("…") for c in texts))
        self.assertLessEqual(sum(len(c["text"]) for c in texts), latest_comment.BUDGET)

    def test_the_queries_do_not_grow_with_the_rows(self):
        def cost(count):
            tasks = [self._task(f"T{count}-{n}") for n in range(count)]
            for task in tasks:
                self._comment(task, "Said.")
            args = {"task_ids": [str(t.task_id) for t in tasks], "latest_comment": True}
            with CaptureQueriesContext(connection) as seen:
                self._list(**args)
            return sum("taskcomments" in q["sql"].lower() for q in seen.captured_queries)

        self.assertEqual(cost(2), cost(12))

    def test_without_the_arguments_the_rows_are_what_they_were(self):
        task = self._task("Order paper")
        self._comment(task, "Said.")
        body = self._list(project_id=self.project.project_id)
        self.assertFalse(any("latest_comment" in r for r in body["tasks"]))

    def test_the_in_app_tool_ignores_task_ids(self):
        one, two = self._task("One"), self._task("Two")
        ctx = ToolContext(user_id=str(self.user.id), team_id=str(self.team.team_id))
        rows = LIST_TASKS.run({"task_ids": [one.task_id]}, ctx)["tasks"]
        self.assertTrue({one.task_id, two.task_id} <= {r["task_id"] for r in rows})
        self.assertNotIn("task_ids", LIST_TASKS.parameters_schema["properties"])
