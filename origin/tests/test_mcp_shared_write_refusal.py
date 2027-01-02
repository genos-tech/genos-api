"""A write that names another team's shared work says why it is refused (MIP-4298).

From a team a project is shared with, the read tools show its tasks. The write tools change only
the connection's own team, and used to answer "not found" for a task the same connection had just
read. Whoever may read the task is now told it can be read and not changed, and why. Everyone else
gets the answer a missing id gets.

Team A shares a project with team B; `b_viewer` is admitted and `b_editor` is not.
"""

from django.test import override_settings

from origin.models.common.api_key_models import SCOPE_WRITE, ApiKey, generate_key, hash_key
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.list_projects import LIST_PROJECTS
from origin.services.external_grants import revoke_grant

from .test_mcp_endpoint import MCP, _mcp_enabled_everywhere
from .test_shared_project_notes_list import _SharedProject

# The words of the refusal a person who can read the task gets.
READ_ONLY = "can be read here but not changed"


def _settings():
    # `add_comment` takes `question` only while its switch is on, as it is in production.
    return override_settings(SEARCH_ENGINE=_mcp_enabled_everywhere(), AGENT_QUESTIONS=True)


@_settings()
class _Writes(_SharedProject):
    ceiling = None

    def setUp(self):
        super().setUp()
        self.project.code = "HOST"
        self.project.save(update_fields=["code"])
        if self.ceiling:
            self.grant.role_ceiling = self.ceiling
            self.grant.save(update_fields=["role_ceiling"])
        self.task.refresh_from_db()

    def call(self, name, arguments, person=None):
        person = person or self.b_viewer
        raw = generate_key()
        ApiKey.objects.create(
            user=person,
            team=self.team_b,
            name="bot",
            prefix=raw[:12],
            key_hash=hash_key(raw),
            scope=SCOPE_WRITE,
            allow_destructive=True,
        )
        self.client.force_authenticate(user=None)
        self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {raw}")
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        response = self.client.post(f"{MCP}?team_id={self.team_b.team_id}", body, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        assert "result" in response.json(), (name, response.json())
        return response.json()["result"]

    def said(self, name, arguments, person=None) -> str:
        """The words of a refused call."""
        result = self.call(name, arguments, person)
        self.assertTrue(result.get("isError"), result)
        return result["content"][0]["text"]

    def writes(self, ref):
        """Every write that names one task, the task as `ref`."""
        return (
            ("update_task", {"task_id": ref, "title": "Renamed"}),
            ("update_task", {"task_id": ref, "status": "Rejected", "reason": "Old"}),
            (
                "update_tasks_bulk",
                {"updates": [{"task_id": ref, "priority": "Low", "rationale": "Later"}]},
            ),
            ("add_comment", {"task_id": ref, "body_text": "Hello"}),
            ("add_comment", {"task_id": ref, "body_text": "Q", "question": {"text": "Which?"}}),
            ("update_comment", {"task_id": ref, "comment_id": 1, "body_text": "Hello"}),
            ("delete_comment", {"task_id": ref, "comment_id": 1}),
            ("add_task_delivery", {"task_id": ref, "branch": "fix/x", "repo": "a/b"}),
            ("remove_task_delivery", {"task_id": ref, "branch": "fix/x", "repo": "a/b"}),
            ("restore_task_body", {"task_id": ref, "activity_id": 1}),
            ("comment_on_task_body", {"task_id": ref, "anchor_text": "a", "text": "b"}),
            (
                "update_task_dependencies",
                {"add": [{"blocker_task_id": ref, "blocked_task_id": self.other_ref(ref)}]},
            ),
        )

    def other_ref(self, ref):
        """The shared task's parent, named the way `ref` names the task."""
        return self.parent.display_id if isinstance(ref, str) else self.parent.task_id

    def assert_untouched(self):
        self.task.refresh_from_db()
        self.assertEqual((self.task.title, self.task.status), ("Replace the seal", "Open"))
        self.assertFalse(TaskComments.objects.filter(task=self.task).exists())


@_settings()
class ReadableSharedTaskTests(_Writes):
    def test_the_three_tools_agree(self):
        listed = self.call("list_tasks", {"project_id": self.project.project_id})
        self.assertIn(self.task.display_id, listed["content"][0]["text"])
        self.assertFalse(self.call("get_task", {"task_id": self.task.display_id}).get("isError"))
        ctx = ToolContext(team_id=str(self.team_b.team_id), user_id=str(self.b_viewer.id))
        rows = self.call("list_projects", {})["structuredContent"]["projects"]
        self.assertEqual(rows, LIST_PROJECTS.run({}, ctx)["projects"])
        self.assertIn(True, [row.get("shared_from_another_team") for row in rows])
        self.assertIn(READ_ONLY, self.said("update_task", {"task_id": self.task.task_id}))

    def test_every_write_by_id_says_why(self):
        for name, arguments in self.writes(self.task.task_id):
            with self.subTest(tool=name, arguments=arguments):
                words = self.said(name, arguments)
                self.assertIn(READ_ONLY, words)
                self.assertIn(self.task.display_id, words)
                self.assertIn("in the Genos app", words)
        self.assert_untouched()

    def test_every_write_by_display_id_says_why(self):
        for name, arguments in self.writes(self.task.display_id):
            with self.subTest(tool=name, arguments=arguments):
                self.assertIn(READ_ONLY, self.said(name, arguments))
        self.assert_untouched()

    def test_a_new_task_in_the_shared_project_says_why(self):
        before = TaskMaster.objects.count()
        pid = self.project.project_id
        for name, arguments in (
            ("create_task", {"title": "New", "project_id": pid}),
            ("create_task_plan", {"project_id": pid, "tasks": [{"title": "New"}]}),
        ):
            with self.subTest(tool=name):
                words = self.said(name, arguments)
                self.assertIn(READ_ONLY, words)
                self.assertIn("in the Genos app", words)
        self.assertEqual(TaskMaster.objects.count(), before)

    def test_a_shared_parent_is_refused_alike_by_id_and_by_display_id(self):
        own = ProjectMaster.objects.create(
            team=self.team_b, project_name="Own", owner=self.b_viewer
        )
        ProjectMembers.objects.create(team=self.team_b, project=own, attendee=self.b_viewer)
        for ref in (self.task.task_id, self.task.display_id):
            with self.subTest(parent=ref):
                words = self.said(
                    "create_task", {"title": "Sub", "project_id": own.pk, "parent_task_id": ref}
                )
                self.assertIn(READ_ONLY, words)
        self.assertFalse(TaskMaster.objects.filter(project=own).exists())

    def test_a_member_of_the_owning_team_too_is_told_to_connect_there(self):
        TeamMembers.objects.create(team=self.team_a, attendee=self.b_viewer)
        words = self.said("update_task", {"task_id": self.task.task_id, "title": "Renamed"})
        self.assertIn("connected to the team that owns it", words)


@_settings()
class ViewOnlyShareTests(_Writes):
    ceiling = "viewer"

    def test_the_answer_does_not_send_them_to_the_app(self):
        for name, arguments in (
            ("update_task", {"task_id": self.task.task_id, "title": "Renamed"}),
            ("create_task", {"title": "New", "project_id": self.project.project_id}),
        ):
            with self.subTest(tool=name):
                words = self.said(name, arguments)
                self.assertIn("View only", words)
                self.assertNotIn("To change it", words)


@_settings()
class UnreadableSharedTaskTests(_Writes):
    """Whoever cannot read the task hears what they would for an id nobody has."""

    MISSING = 987654321

    def assert_says_nothing(self, person):
        for name, arguments in self.writes(self.task.task_id):
            with self.subTest(tool=name, arguments=arguments):
                real = self.said(name, arguments, person)
                absent = self.said(name, self._renamed(arguments), person)
                self.assertEqual(real.replace(str(self.task.task_id), str(self.MISSING)), absent)
        for name, arguments in self.writes(self.task.display_id):
            with self.subTest(tool=name, arguments=arguments):
                words = self.said(name, arguments, person)
                self.assertNotIn(READ_ONLY, words)
                self.assertNotIn("Replace the seal", words)
        pid = self.project.project_id
        words = self.said("create_task", {"title": "New", "project_id": pid}, person)
        self.assertEqual(words, f"Project {pid} not found.")
        self.assert_untouched()

    def _renamed(self, arguments):
        """`arguments` with the task id of nobody."""
        text = repr(arguments).replace(str(self.task.task_id), str(self.MISSING))
        return eval(text)  # noqa: S307 - our own literals

    def test_a_person_who_was_not_admitted(self):
        self.assert_says_nothing(self.b_editor)

    def test_the_share_ended(self):
        revoke_grant(self.grant, self.a_owner)
        self.assert_says_nothing(self.b_viewer)

    def test_the_task_was_deleted(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(is_deleted=True)
        words = self.said("update_task", {"task_id": self.task.task_id, "title": "x"})
        self.assertEqual(words, f"Task {self.task.task_id} not found.")

    def test_a_project_that_is_not_shared(self):
        other = self.other_project()
        hidden = self.make_task("Secret work", project=other)
        words = self.said("update_task", {"task_id": hidden.task_id, "title": "x"})
        self.assertEqual(words, f"Task {hidden.task_id} not found.")
        self.assertEqual(
            self.said("create_task", {"title": "New", "project_id": other.project_id}),
            f"Project {other.project_id} not found.",
        )
        self.assertTrue(ProjectMaster.objects.filter(pk=other.pk).exists())
