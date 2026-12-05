"""MIP-2843: the Recents list reads what it shows, and nothing per stored row."""

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.services.task_recents import RECENT_TASKS_PER_PROJECT

from .test_task_recents import LIST, RecentsBase


class RecentsCostTests(RecentsBase):
    def add(self, count):
        for i in range(count):
            task = self.make_task(title=f"T{i}", assignee=self.user2, content=[{"x": "body"}])
            self.assertEqual(self.open(task.task_id).status_code, 200)

    def list_sql(self):
        self.authenticate(self.user)
        with CaptureQueriesContext(connection) as ctx:
            res = self.client.get(LIST, {"team_id": str(self.team.team_id)})
        self.assertEqual(res.status_code, 200)
        return res.data, [q["sql"] for q in ctx.captured_queries]

    def test_queries_do_not_grow_and_unshown_columns_are_not_read(self):
        self.add(2)
        _, few = self.list_sql()
        self.add(RECENT_TASKS_PER_PROJECT + 3)
        rows, many = self.list_sql()
        self.assertEqual(len(rows), RECENT_TASKS_PER_PROJECT)
        self.assertEqual(len(many), len(few))
        self.assertEqual(rows[0]["assigneeName"], self.user2.username)
        self.assertEqual(rows[0]["projectName"], self.project.project_name)
        reads = [sql for sql in many if '"task_taskmaster"."title"' in sql or "title" in sql]
        self.assertTrue(reads)
        for sql in reads:
            self.assertNotIn('"content"', sql)
            self.assertNotIn('"about_me"', sql)
