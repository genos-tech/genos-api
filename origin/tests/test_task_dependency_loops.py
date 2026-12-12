"""The app's "add a dependency" call refuses a loop of any length (MIP-3157).

The `update_task_dependencies` tool has its own cases in `test_update_task_dependencies`;
both read the one walk in `origin.services.task_dependency_loops`.
"""

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.project.prj_models import ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskDependency
from origin.services.task_dependency_loops import path_along_blocks

from .test_update_task_dependencies import DependencyBase

URL = "/api/v2/task/dependency/"


class DependencyLoopTests(DependencyBase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(user=self.user)

    def _post(self, blocker, blocked):
        return self.client.post(
            URL,
            {"blocker_task_id": blocker.task_id, "blocked_task_id": blocked.task_id},
            format="json",
        )

    def _chain(self, tasks):
        for blocker, blocked in zip(tasks, tasks[1:]):
            self._link(blocker, blocked)

    def assertLoopRefused(self, blocker, blocked):
        before = self._edges()
        res = self._post(blocker, blocked)
        self.assertEqual(res.status_code, 400, res.content)
        self.assertIn("would make a loop", res.json()["error"])
        self.assertEqual(self._edges(), before)
        return res.json()["error"]

    def test_the_direct_reverse_link_keeps_its_own_message(self):
        self._link(self.a, self.b)
        res = self._post(self.b, self.a)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["error"], "The reverse dependency already exists.")

    def test_a_loop_of_three_is_refused_and_named(self):
        self._chain([self.a, self.b, self.c])
        message = self.assertLoopRefused(self.c, self.a)
        self.assertIn("HK-1 “Task 1” → HK-2 “Task 2” → HK-3 “Task 3” → HK-1 “Task 1”", message)

    def test_a_loop_of_four_is_refused(self):
        d = self._task(4)
        self._chain([self.a, self.b, self.c, d])
        self.assertLoopRefused(d, self.a)

    def test_a_long_loop_counts_the_middle(self):
        tasks = [self.a, self.b, self.c, *(self._task(n) for n in range(4, 11))]
        self._chain(tasks)
        message = self.assertLoopRefused(tasks[-1], tasks[0])
        # 10 tasks and the first again: 4 named, 4 counted, 3 named.
        self.assertIn("HK-4 “Task 4” → (4 more) → HK-9 “Task 9”", message)

    def test_a_loop_across_milestones_and_projects_is_refused(self):
        web = self._project(self.team, "Web", "WB")
        d = self._task(1, project=web)
        for task, title in ((self.b, "First"), (self.c, "Second")):
            task.milestone = MilestoneMaster.objects.create(
                team=self.team, project=self.project, title=title
            )
            task.save()
        self._chain([self.a, self.b, self.c, d])
        self.assertIn("WB-1", self.assertLoopRefused(d, self.a))

    def test_a_long_chain_and_a_shortcut_are_accepted(self):
        tasks = [self.a, self.b, self.c, *(self._task(n) for n in range(4, 13))]
        self._chain(tasks[:-1])
        self.assertEqual(self._post(tasks[-2], tasks[-1]).status_code, 201)
        # A second way from the first task to the last is a diamond, not a loop.
        self.assertEqual(self._post(tasks[0], tasks[-1]).status_code, 201)

    def test_a_loop_already_saved_does_not_stop_a_link_beside_it(self):
        self._chain([self.a, self.b, self.c, self.a])
        d = self._task(4)
        self.assertEqual(self._post(self.a, d).status_code, 201)

    def test_a_loop_through_a_deleted_task_does_not_count(self):
        """Nobody can open the deleted task to remove its links, so they must not refuse."""
        d = self._task(4)
        self._chain([self.a, self.b, self.c, d])
        self.c.is_deleted = True
        self.c.save()
        self.assertEqual(self._post(d, self.a).status_code, 201)

    def test_several_walks_share_what_they_read(self):
        self._chain([self.a, self.b, self.c])
        cache = {}
        path_along_blocks(self.team.team_id, self.a.task_id, 0, cache=cache)
        with self.assertNumQueries(0):
            self.assertEqual(
                path_along_blocks(self.team.team_id, self.a.task_id, self.c.task_id, cache=cache),
                [self.a.task_id, self.b.task_id, self.c.task_id],
            )

    def test_a_task_the_caller_cannot_open_is_not_named(self):
        private = self._project(self.team, "Private", "PV", owner=self.user2)
        hidden = self._task(9, project=private, owner=self.user2)
        hidden.title = "Secret acquisition"
        hidden.save()
        self.assertFalse(
            ProjectMembers.objects.filter(project=private, attendee=self.user).exists()
        )
        self._chain([self.a, hidden, self.c])
        message = self.assertLoopRefused(self.c, self.a)
        self.assertIn("(a task you can't see)", message)
        self.assertNotIn("Secret", message)
        self.assertNotIn("PV-9", message)

    def test_the_walk_reads_one_query_per_level(self):
        # Two branches side by side: four tasks, but two levels below the start.
        d, e = self._task(4), self._task(5)
        self._link(self.a, self.b)
        self._link(self.a, self.c)
        self._link(self.b, d)
        self._link(self.c, e)
        with CaptureQueriesContext(connection) as queries:
            self.assertIsNone(path_along_blocks(self.team.team_id, self.a.task_id, 0))
        # a; b and c; d and e.
        self.assertEqual(len(queries), 3)
        self.assertEqual(TaskDependency.objects.count(), 4)
