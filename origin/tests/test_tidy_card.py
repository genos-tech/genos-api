"""The card "How this project is managed" (MIP-4099): each number, its list, and who may see it."""

from __future__ import annotations

from datetime import timedelta

from django.test.utils import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from origin.middleware.current_user import clear_current_user, set_current_user
from origin.models.common.inbox_models import ITEM_TYPE_GENOS_REPORT, InboxItems
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_tidy_check import TidyBase


class TestTheCard(TidyBase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.url = f"/api/v2/task/tidy-card/{self.project.project_id}/"
        # What the shared fixtures made is older than the window, and closed long ago.
        TaskMaster.objects.all().update(
            ts_created_at=timezone.now() - timedelta(days=30), status="Open"
        )

    def get(self, **query):
        return self.client.get(self.url, query)

    def made_by(self, title, via=None, **over):
        set_current_user(self.user, via=via)
        try:
            return self.make_task(title, **over)
        finally:
            clear_current_user()

    def by_ai(self, title, **over):
        return self.made_by(title, via={"kind": "oauth", "app": "claude"}, **over)

    def close(self, task):
        task.status = "Closed"
        task.save()

    def ids(self, which):
        res = self.get(list=which)
        self.assertEqual(res.status_code, 200)
        return [(s["heading"], [i["task_id"] for i in s["items"]]) for s in res.data["sections"]]

    def test_the_counts_and_the_list_behind_each(self):
        parent = self.made_by("Billing")
        placed = self.by_ai("Send the invoices", parent_task_id=parent.task_id)
        loose = self.by_ai("Fix the date format")
        repeated = self.make_task("Monthly report")  # nobody's hand: a repeat, a command
        old = self.make_task("Old work")
        TaskMaster.objects.filter(pk=old.pk).update(
            ts_created_at=timezone.now() - timedelta(days=30)
        )
        old.refresh_from_db()  # a save would put the first creation time back
        self.close(old)
        gone = self.make_task("Dropped")
        TaskMaster.objects.filter(pk=gone.pk).update(is_deleted=True)

        data = self.get().data

        self.assertEqual(data["new"], {"total": 4, "ai": 2, "people": 1, "auto": 1})
        # Billing has a sub-task, so it is a place itself.
        self.assertEqual((data["closed"], data["placed"]), (1, 2))
        self.assertEqual(
            self.ids("new"),
            [
                ("Made by AI apps", [loose.task_id, placed.task_id]),
                ("Made by people", [parent.task_id]),
                ("Made automatically", [repeated.task_id]),
            ],
        )
        self.assertEqual(self.ids("closed"), [("Closed", [old.task_id])])
        self.assertEqual(
            self.ids("placed"),
            [
                ("No parent or milestone", [repeated.task_id, loose.task_id]),
                ("With a parent or milestone", [placed.task_id, parent.task_id]),
            ],
        )

    def test_what_is_to_tidy_is_the_weekly_report_with_its_buttons(self):
        self.make_task("Stuck", status="Blocked")
        self.make_task("Export the invoice list as CSV")
        self.make_task("CSV export for the invoice list")

        data = self.get().data
        listed = self.get(list="tidy").data
        lines = [i for s in listed["sections"] for i in s["items"]]

        self.assertEqual(data["to_tidy"], 2)
        self.assertEqual(listed["tidy"]["total"], 2)
        self.assertEqual({i["fix"]["code"] for i in lines}, {"nothing_blocks", "same"})
        self.assertIsNone(data["before"])
        # What the member's last weekly report about this project counted.
        InboxItems.objects.create(
            sender=self.user,
            receiver=self.user,
            team=self.team,
            item_type=ITEM_TYPE_GENOS_REPORT,
            item_body={"tidy": {"total": 5, "project": {"id": self.pid}}},
            item_optionals={"job": "tidy_check"},
        )
        self.assertEqual(self.get().data["before"], 5)

    def test_work_logged_already_finished_counts_as_closed(self):
        self.make_task("Wrote it down afterwards", status="Closed")
        self.assertEqual(self.get().data["closed"], 1)

    def test_a_long_list_says_how_many_it_leaves_out(self):
        for n in range(95):
            self.make_task(f"Step {n}")
        res = self.get(list="new")
        items = [i for s in res.data["sections"] for i in s["items"]]
        self.assertEqual(len(res.data["sections"]), 3)
        self.assertEqual(items[-1]["kind"], "more")
        self.assertEqual(len(items), 87 + 1)
        self.assertEqual(self.get().data["new"]["total"], 95)

    def test_who_may_see_it(self):
        self.assertEqual(self.get().status_code, 200)
        self.assertEqual(self.get(list="everything").status_code, 400)
        stranger = APIClient()
        stranger.force_authenticate(self.user2)
        ProjectMaster.objects.filter(pk=self.project.pk).update(owner=self.user)
        ProjectMembers.objects.filter(project=self.project, attendee=self.user2).delete()
        self.assertEqual(stranger.get(self.url).status_code, 404)

    def test_an_archived_project_has_no_card(self):
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())
        self.assertEqual(self.get().status_code, 404)

    @override_settings(TIDY_REPORT_ENABLED=False)
    def test_behind_the_switch(self):
        self.assertEqual(self.get().status_code, 404)
        self.assertEqual(self.get(list="tidy").status_code, 404)
