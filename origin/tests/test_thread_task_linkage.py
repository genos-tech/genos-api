"""Chat-thread ↔ task linkage: several tasks per thread, milestone
linkage persistence, by-thread lookup hygiene, and the
`repair_task_thread_links` command.

Background: `TaskMaster.chat_type/chat_id/thread_id` record which chat
thread a task was created from. A thread can be the origin of any number
of tasks (MIP-653), milestones persist the same linkage on their backing
task row, and the by-thread lookup serves the tasks' chat fields so the
thread header can show them.
"""

import json
import threading
import uuid
from io import StringIO

from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_base import BaseAPITestCase
from origin.tests.transaction_support import CheapFlushTransactionTestCase


class ThreadLinkTestBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Linkage Project",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.channel = Channel.objects.create(
            team=self.team,
            kind=ChannelKind.DM,
            title="Linkage DM",
            owner=self.user,
        )
        # A task can only be linked to a chat its writer can read (MIP-1314).
        ChannelMember.objects.create(channel=self.channel, user=self.user)
        self.thread_root = Message.objects.create(
            channel=self.channel,
            sender=self.user,
            seq=1,
            body={},
            body_text="root",
        )
        self.authenticate()

    def make_task(self, *, title="Linked task", thread=None, **extra):
        fields = dict(
            team=self.team,
            project=self.project,
            assignee=self.user,
            reporter=self.user,
            title=title,
            status="Open",
        )
        if thread is not None:
            fields.update(
                chat_type=self.channel.kind,
                chat_id=str(self.channel.id),
                thread_id=str(thread.id),
            )
        fields.update(extra)
        return TaskMaster.objects.create(**fields)

    def finalize_put(self, task, thread):
        """Minimal create-form finalize PUT claiming `thread`."""
        return self.client.put(
            reverse("task_create"),
            {
                "task_id": task.task_id,
                "team": str(self.team.team_id),
                "project": self.project.project_id,
                "title": "Finalized",
                "chat_type": self.channel.kind,
                "chat_id": str(self.channel.id),
                "thread_id": str(thread.id),
            },
            format="json",
        )


class SeveralTasksPerThreadTests(ThreadLinkTestBase):
    """A thread can be the origin of any number of tasks and milestones (MIP-653)."""

    def task_ids(self):
        return list(
            TaskMaster.objects.filter(
                thread_id=str(self.thread_root.id), is_init_task=False
            ).values_list("task_id", flat=True)
        )

    def post_task(self):
        return self.client.post(
            reverse("task_create"),
            {
                "team": str(self.team.team_id),
                "project": self.project.project_id,
                "title": "Posted",
                "content": None,
                "assignee": str(self.user.id),
                "reporter": str(self.user.id),
                "status": "Open",
                "priority": None,
                "effort_level": None,
                "due_date": None,
                "links": [],
                "tags": [],
                "is_init_task": False,
                "chat_type": self.channel.kind,
                "chat_id": str(self.channel.id),
                "thread_id": str(self.thread_root.id),
            },
            format="json",
        )

    def post_milestone(self):
        return self.client.post(
            reverse("milestone_create"),
            {
                "project_id": self.project.project_id,
                "title": "Milestone from thread",
                "chat_type": self.channel.kind,
                "chat_id": str(self.channel.id),
                "thread_id": str(self.thread_root.id),
            },
            format="json",
        )

    def test_a_second_and_a_third_task_are_made_from_the_thread(self):
        self.make_task(thread=self.thread_root)
        for n in (2, 3):
            resp = self.post_task()
            self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
            self.assertEqual(len(self.task_ids()), n)

    def test_the_create_form_can_claim_a_thread_that_has_a_task(self):
        self.make_task(thread=self.thread_root)
        scaffold = self.make_task(title="Scaffold", is_init_task=True)

        resp = self.finalize_put(scaffold, self.thread_root)

        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        scaffold.refresh_from_db()
        self.assertEqual(scaffold.thread_id, str(self.thread_root.id))

    def test_a_milestone_and_a_task_can_share_the_thread(self):
        self.make_task(thread=self.thread_root)
        self.assertEqual(self.post_milestone().status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.post_milestone().status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.post_task().status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(self.task_ids()), 4)


class TwoPeopleAtTheSameMomentTests(CheapFlushTransactionTestCase):
    def test_both_tasks_are_made(self):
        people = [
            CustomUser.objects.create_user(
                username=n, email=f"{n}@example.com", password="x-pass-1"
            )
            for n in ("one", "two")
        ]
        team = TeamMaster.objects.create(team_name="T", team_email="t@example.com", owner=people[0])
        project = ProjectMaster.objects.create(
            team=team,
            project_name="P",
            code="PRJ",
            owner=people[0],
            project_system_user=people[0],
        )
        channel = Channel.objects.create(team=team, kind=ChannelKind.GM, title="GM")
        for person in people:
            TeamMembers.objects.create(team=team, attendee=person)
            ProjectMembers.objects.create(team=team, project=project, attendee=person)
            ChannelMember.objects.create(channel=channel, user=person)
        root = Message.objects.create(
            channel=channel, sender=people[0], seq=1, body={}, body_text="root"
        )
        barrier = threading.Barrier(2, timeout=20)
        answers = []

        def create(person):
            try:
                client = APIClient()
                client.force_authenticate(person)
                barrier.wait()
                resp = client.post(
                    reverse("task_create"),
                    {
                        "team": str(team.team_id),
                        "project": project.project_id,
                        "title": person.username,
                        "content": None,
                        "assignee": str(person.id),
                        "reporter": str(person.id),
                        "status": "Open",
                        "priority": None,
                        "effort_level": None,
                        "due_date": None,
                        "links": [],
                        "tags": [],
                        "is_init_task": False,
                        "chat_type": channel.kind,
                        "chat_id": str(channel.id),
                        "thread_id": str(root.id),
                    },
                    format="json",
                )
                answers.append(resp.status_code)
            finally:
                connection.close()

        threads = [threading.Thread(target=create, args=(p,)) for p in people]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)

        self.assertEqual(answers, [201, 201])
        self.assertEqual(
            set(TaskMaster.objects.filter(thread_id=str(root.id)).values_list("title", flat=True)),
            {"one", "two"},
        )


class MilestoneThreadLinkageTests(ThreadLinkTestBase):
    def test_milestone_create_persists_linkage_and_serializes_it(self):
        resp = self.client.post(
            reverse("milestone_create"),
            {
                "project_id": self.project.project_id,
                "title": "Milestone from thread",
                "chat_type": self.channel.kind,
                "chat_id": str(self.channel.id),
                "thread_id": str(self.thread_root.id),
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        payload = resp.data["milestone"]
        self.assertEqual(payload["chatType"], self.channel.kind)
        self.assertEqual(payload["chatId"], str(self.channel.id))
        self.assertEqual(payload["threadId"], str(self.thread_root.id))

        backing = TaskMaster.objects.get(task_id=payload["taskId"])
        self.assertEqual(backing.chat_id, str(self.channel.id))
        self.assertEqual(backing.thread_id, str(self.thread_root.id))
        self.assertEqual(backing.chat_type, self.channel.kind)

    def test_milestone_create_without_linkage_serializes_nulls(self):
        resp = self.client.post(
            reverse("milestone_create"),
            {"project_id": self.project.project_id, "title": "Plain milestone"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        payload = resp.data["milestone"]
        self.assertIsNone(payload["chatType"])
        self.assertIsNone(payload["chatId"])
        self.assertIsNone(payload["threadId"])


class GetTaskByThreadIdHygieneTests(ThreadLinkTestBase):
    def test_one_odd_row_does_not_hide_the_others(self):
        """The columns are free text, and a task can have lost its project."""
        good = self.make_task(title="Good", thread=self.thread_root)
        odd = self.make_task(
            title="Odd", thread=self.thread_root, priority="Urgent", effort_level="Huge"
        )
        rows = self.by_thread().data
        self.assertEqual([row["id"] for row in rows], [good.task_id, odd.task_id])
        self.assertEqual(rows[1]["priority"]["priority"], "Urgent")

    def by_thread(self):
        query = (
            f"team_id={self.team.team_id}&chat_type={self.channel.kind}"
            f"&chat_id={self.channel.id}&thread_id={self.thread_root.id}"
        )
        return self.client.get(f"{reverse('get_task_by_thread_id')}?{query}")

    def test_deleted_task_is_not_served(self):
        self.make_task(thread=self.thread_root, is_deleted=True)
        resp = self.by_thread()
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data, {})

    def hidden_project(self):
        """A project of the team that `self.user` is not on."""
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Hidden",
            owner=self.user2,
            project_system_user=self.user2,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user2)
        return project

    def test_every_task_is_served_oldest_first(self):
        """Oldest first: an app that knows one task per thread reads the first."""
        made = [self.make_task(thread=self.thread_root, title=f"T{i}").task_id for i in range(3)]
        resp = self.by_thread()
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual([row["id"] for row in resp.data], made)

    def test_a_closed_task_stays_listed_and_a_deleted_or_unfinished_one_is_not(self):
        closed = self.make_task(thread=self.thread_root, status="Closed")
        self.make_task(thread=self.thread_root, is_deleted=True)
        self.make_task(thread=self.thread_root, is_init_task=True)
        self.assertEqual([row["id"] for row in self.by_thread().data], [closed.task_id])

    def test_only_the_tasks_the_person_may_open_are_served_with_no_trace_of_the_others(self):
        hidden = self.hidden_project()
        theirs = {"project": hidden, "assignee": self.user2, "reporter": self.user2}
        # The oldest is the one they may not open: it used to hide every other one.
        self.make_task(thread=self.thread_root, title="Secret oldest", **theirs)
        mine = self.make_task(thread=self.thread_root, title="Mine")
        self.make_task(thread=self.thread_root, title="Secret newest", **theirs)

        resp = self.by_thread()

        self.assertEqual([row["id"] for row in resp.data], [mine.task_id])
        self.assertNotIn("Secret", json.dumps(resp.data, default=str))

        TaskMaster.objects.filter(pk=mine.pk).update(is_deleted=True)
        none_to_open = self.by_thread()
        TaskMaster.objects.filter(thread_id=str(self.thread_root.id)).delete()
        none_at_all = self.by_thread()
        self.assertEqual(none_to_open.data, {})
        self.assertEqual(none_to_open.data, none_at_all.data)
        self.assertEqual(none_to_open.status_code, none_at_all.status_code)

    def test_many_tasks_cost_the_queries_of_one(self):
        self.make_task(thread=self.thread_root)
        with CaptureQueriesContext(connection) as one:
            self.by_thread()
        for _ in range(6):
            self.make_task(thread=self.thread_root)
        with CaptureQueriesContext(connection) as seven:
            resp = self.by_thread()
        self.assertEqual(len(resp.data), 7)
        self.assertEqual(len(seven), len(one))

    def test_response_carries_chat_fields(self):
        self.make_task(thread=self.thread_root)
        resp = self.by_thread()
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        row = resp.data[0]
        self.assertEqual(row["chatType"], self.channel.kind)
        self.assertEqual(row["chatId"], str(self.channel.id))
        self.assertEqual(row["threadId"], str(self.thread_root.id))


class RepairCommandTests(ThreadLinkTestBase):
    def run_repair(self, *args):
        out = StringIO()
        call_command("repair_task_thread_links", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_reports_but_does_not_write(self):
        task = self.make_task(thread=self.thread_root)
        task.chat_id = str(uuid.uuid4())  # wrong channel
        task.save(update_fields=["chat_id"])

        self.run_repair()
        task.refresh_from_db()
        self.assertNotEqual(task.chat_id, str(self.channel.id))

    def test_wrong_channel_is_rewritten_from_message(self):
        task = self.make_task(thread=self.thread_root)
        task.chat_id = str(uuid.uuid4())
        task.chat_type = 3
        task.save(update_fields=["chat_id", "chat_type"])

        self.run_repair("--apply")
        task.refresh_from_db()
        self.assertEqual(task.chat_id, str(self.channel.id))
        self.assertEqual(task.chat_type, self.channel.kind)

    def test_reply_id_is_repointed_to_thread_root(self):
        reply = Message.objects.create(
            channel=self.channel,
            sender=self.user,
            seq=2,
            body={},
            parent=self.thread_root,
            thread_root=self.thread_root,
            is_thread_reply=True,
        )
        task = self.make_task(thread=reply)

        self.run_repair("--apply")
        task.refresh_from_db()
        self.assertEqual(task.thread_id, str(self.thread_root.id))

    def test_dangling_link_is_cleared(self):
        task = self.make_task(thread=self.thread_root)
        task.thread_id = str(uuid.uuid4())  # no such message
        task.save(update_fields=["thread_id"])

        self.run_repair("--apply")
        task.refresh_from_db()
        self.assertIsNone(task.thread_id)
        self.assertIsNone(task.chat_id)
        self.assertIsNone(task.chat_type)

    def test_legacy_numeric_link_is_untouched(self):
        task = self.make_task()
        task.chat_type = 1
        task.chat_id = "123"
        task.thread_id = "456"
        task.save(update_fields=["chat_type", "chat_id", "thread_id"])

        self.run_repair("--apply")
        task.refresh_from_db()
        self.assertEqual(task.thread_id, "456")
        self.assertEqual(task.chat_id, "123")
