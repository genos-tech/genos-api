"""The preview line of a task comment (MIP-3698): a task reference reads as its display id.

The line is `body_text` of the comment's mirror message, which the activity feed, the unread list
and the Web Push show.
"""

from origin.models.project.prj_models import ProjectMaster
from origin.models.task.task_models import TaskMaster
from origin.services import unified_writer
from origin.tests.test_base import BaseAPITestCase
from origin.views.chat.modules.common import generate_first_line


def text(value):
    return {"type": "text", "text": value, "styles": {}}


def task_ref(display_id="MIP-12"):
    props = {"projectId": "1", "taskId": "13", "title": "Renew the certificate"}
    if display_id is not None:
        props["displayId"] = display_id
    return {"type": "hashTask", "props": props}


def paragraph(*content):
    return [{"type": "paragraph", "content": list(content)}]


class TaskCommentFirstLineTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Preview",
            owner=self.user,
            project_system_user=self.user,
        )
        self.task = TaskMaster.objects.create(
            team=self.team, project=project, title="T", status="Open"
        )

    def write(self, body, comment_id=1):
        return unified_writer.write_task_comment_as_thread_reply(
            task_id=self.task.task_id,
            comment_id=comment_id,
            sender_id=str(self.user.id),
            body=body,
            bypass_flag=True,
        )

    def test_a_task_reference_reads_as_its_display_id(self):
        mirror = self.write(paragraph(text("see "), task_ref(), text(" ")))
        self.assertEqual(mirror.body_text, "see MIP-12")

    def test_a_comment_that_is_only_a_task_reference(self):
        self.assertEqual(self.write(paragraph(task_ref())).body_text, "MIP-12")

    def test_an_edit_takes_the_same_line(self):
        self.write(paragraph(text("before")))
        mirror = unified_writer.update_task_comment_thread_reply(
            task_id=self.task.task_id,
            comment_id=1,
            body=paragraph(text("now see "), task_ref()),
        )
        self.assertEqual(mirror.body_text, "now see MIP-12")

    def test_a_reference_without_a_display_id_is_left_out(self):
        for comment_id, display_id in enumerate((None, "", 12), start=1):
            with self.subTest(display_id=display_id):
                mirror = self.write(paragraph(text("see"), task_ref(display_id)), comment_id)
                self.assertEqual(mirror.body_text, "see")

    def test_other_references_are_left_out(self):
        mirror = self.write(
            paragraph(
                text("see"),
                {"type": "hashNote", "props": {"noteId": "4", "title": "Plan"}},
                {"type": "hashChat", "props": {"chatId": "5", "chatName": "design"}},
                {"type": "hashProject", "props": {"projectId": "1", "projectName": "Launch"}},
            )
        )
        self.assertEqual(mirror.body_text, "see")

    def test_a_chat_message_line_is_unchanged(self):
        """Only a comment asks for display ids: other callers of the helper read as before."""
        block = paragraph(text("see"), task_ref())[0]
        self.assertEqual(generate_first_line.get(block), "see")
