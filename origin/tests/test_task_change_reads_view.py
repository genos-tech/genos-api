"""MIP-2833: the app card endpoint behind the Claude mark on a history row.

Pinned: the owner of the change gets the reads (same service as the MCP tool), a teammate gets no
reads and no count but the task's anchors with labels, an item the caller cannot open is left out,
and with `AGENT_CHANGE_READS` off every answer is the empty shape (no error that tells anything).
"""

from __future__ import annotations

from django.test import override_settings

from origin.tests.test_mcp_change_reads import ChangeReadsFixture as _Base

URL = "/api/v2/task/activity/reads/"


@override_settings(AGENT_CHANGE_READS=True)
class TaskChangeReadsView(_Base):
    def _get(self, user, activity_id=None, task_id=None):
        self.authenticate(user)
        return self.client.get(
            URL,
            {
                "task_id": task_id or self.task.task_id,
                "activity_id": activity_id or self.change.activity_id,
            },
        )

    def test_the_owner_gets_the_reads(self):
        self._read("task", self.context_task.task_id, 10)
        self._read("note", f"task:{self.decision.note_id}", 20)
        self._read("task", self.task.task_id, 2)
        for n in range(3):
            self._read("task", self.context_task.task_id + 100 + n, 90)
        res = self._get(self.user)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["change"]["app"], "claude")
        self.assertEqual([r["type"] for r in body["read_before"]], ["note", "task"])
        self.assertEqual(body["read_before"][0]["title"], "Decision: ship on Friday")
        self.assertEqual(body["earlier_in_session"], 3)
        self.assertNotIn("note", body)
        # Each link carries the app path it opens.
        self.assertEqual(
            body["read_before"][0]["path"],
            f"/workspace/notes/task/project/{self.project.project_id}"
            f"/task/{self.task.task_id}/note/{self.decision.note_id}",
        )
        self.assertEqual(
            body["read_before"][1]["path"],
            f"/workspace/tasks/project/{self.project.project_id}/task/{self.context_task.task_id}",
        )

    def test_a_teammate_gets_no_reads_no_count_and_labelled_anchors(self):
        self._read("task", self.context_task.task_id, 5)
        self._read("task", self.context_task.task_id, 90)
        body = self._get(self.user2).json()
        self.assertEqual(body["read_before"], [])
        self.assertEqual(body["earlier_in_session"], 0)
        self.assertNotIn("app", body["change"])
        self.assertNotIn(self.context_task.title, repr(body))
        self.assertEqual(
            [(a["anchor_type"], a["title"]) for a in body["anchors"]],
            [("note", "Decision: ship on Friday")],
        )
        self.assertIn("/note/", body["anchors"][0]["path"])

    def test_an_item_the_caller_cannot_open_is_left_out(self):
        from origin.models.project.prj_models import ProjectMaster
        from origin.models.task.task_models import TaskMaster

        hidden = ProjectMaster.objects.create(
            team=self.team,
            project_name="Hidden",
            code="HID",
            owner=self.user2,
            project_system_user=self.user2,
        )
        elsewhere = TaskMaster.objects.create(
            team=self.team, project=hidden, reporter=self.user2, title="Elsewhere", status="Open"
        )
        self._read("task", elsewhere.task_id, 5)
        body = self._get(self.user).json()
        self.assertEqual(body["read_before"], [])
        self.assertNotIn("Elsewhere", repr(body))

    def test_switch_off_answers_with_nothing_to_show(self):
        self._read("task", self.context_task.task_id, 5)
        with override_settings(AGENT_CHANGE_READS=False):
            for user in (self.user, self.user2):
                res = self._get(user)
                self.assertEqual(res.status_code, 200)
                self.assertEqual(
                    res.json(),
                    {"change": None, "read_before": [], "earlier_in_session": 0, "anchors": []},
                )

    def test_a_task_the_caller_cannot_open_is_404_and_bad_input_400(self):
        from django.contrib.auth import get_user_model  # noqa: PLC0415

        User = get_user_model()

        stranger = User.objects.create_user(username="s", email="s@example.com", password="x")
        self.assertEqual(self._get(stranger).status_code, 404)
        self.authenticate(self.user)
        self.assertEqual(self.client.get(URL, {"task_id": "x"}).status_code, 400)
        self.assertEqual(self._get(self.user, activity_id=99999999).status_code, 404)
