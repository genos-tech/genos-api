"""A task's and a milestone's collaborators come in the order they were added (MIP-3523)."""

from django.urls import reverse

from origin.models.task.task_models import TaskMaster
from origin.serializers.task.task_serializers import TaskMasterSerializer
from origin.views.task.milestone_views import _serialize_milestone

from .test_milestone_list_queries import MilestoneListBase

Through = TaskMaster.collaborators.through


class CollaboratorOrderTests(MilestoneListBase):
    def _add_three(self, task):
        """Added in neither the order of their ids nor, after the first join row is rewritten,
        the table's physical order: an unordered read would show one of those."""
        people = sorted(self.people[:3], key=lambda p: p.id, reverse=True)
        for person in people:
            task.collaborators.add(person)
        first = Through.objects.filter(taskmaster=task).order_by("id").first()
        Through.objects.filter(pk=first.pk).update(taskmaster=task)
        return [str(p.id) for p in people]

    def test_the_milestone_list_and_a_single_milestone(self):
        m = self._milestone("Ordered")
        added = self._add_three(m.task)

        (item,) = self._list().json()["milestones"]
        self.assertEqual([c["userId"] for c in item["collaborators"]], added)

        m.refresh_from_db()
        single = _serialize_milestone(m)
        self.assertEqual([str(c["userId"]) for c in single["collaborators"]], added)

        detail = self.client.get(reverse("milestone_detail", args=[m.milestone_id]))
        self.assertEqual([c["userId"] for c in detail.json()["milestone"]["collaborators"]], added)

    def test_the_task_reads(self):
        task = self._task("T")
        TaskMaster.objects.filter(pk=task.pk).update(chat_type=2, chat_id="c-1", thread_id="th-1")
        added = self._add_three(task)
        params = {"team_id": str(self.team.team_id), "project_id": self.project.project_id}

        one = self.client.get(reverse("get_task"), {**params, "task_id": task.task_id})
        self.assertEqual(one.status_code, 200, one.content)
        self.assertEqual([str(c["userId"]) for c in one.json()[0]["collaborators"]], added)

        data = TaskMasterSerializer(TaskMaster.objects.get(pk=task.pk)).data
        self.assertEqual([str(pk) for pk in data["collaborators"]], added)
