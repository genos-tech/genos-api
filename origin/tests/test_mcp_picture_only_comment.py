"""`get_task` lists a comment that is only a picture or a file (MIP-4224).

Such a comment has no plain text, and the tool used to skip it, so an AI app did not know it was
there. The in-app agent's answer stays as it was.
"""

from __future__ import annotations

from origin.models.task.task_models import TaskComments
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.fetch_task import FETCH_TASK
from origin.tests.test_mcp_endpoint import McpBase


def _media(block_type: str, name: str) -> dict:
    return {
        "type": block_type,
        "props": {"url": f"/media/tasks/{name}", "name": name, "caption": ""},
        "children": [],
    }


class TestCommentWithOnlyAPictureOrAFile(McpBase):
    def setUp(self):
        super().setUp()
        for comment_id, body in (
            (1, [_media("image", "shot.png")]),
            (2, [_media("file", "report.pdf")]),
            (3, [{"type": "paragraph", "content": [], "children": []}]),
        ):
            TaskComments.objects.create(
                task=self.task, comment_id=comment_id, sender=self.user, comment_body=body
            )
        self._key()

    def test_both_are_listed_with_their_author_and_time(self):
        result = self._result(self._call("get_task", {"task_id": "WRD-7"}))

        comments = result["structuredContent"]["comments"]
        # The empty one (3) is still left out.
        self.assertEqual([c["comment_id"] for c in comments], [1, 2])
        self.assertIn("shot.png", comments[0]["markdown"])
        self.assertIn("report.pdf", comments[1]["markdown"])
        for comment in comments:
            self.assertEqual(comment["sender_id"], str(self.user.pk))
            self.assertTrue(comment["ts"])

    def test_the_in_app_agent_answer_is_unchanged(self):
        ctx = ToolContext(user_id=str(self.user.pk), team_id=str(self.team.team_id))

        result = FETCH_TASK.run({"task_id": self.task.task_id}, ctx)

        self.assertEqual(result["comments"], [])
