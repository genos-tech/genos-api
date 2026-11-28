"""Quick status buttons per project (MIP-2603): the seeded defaults, the endpoints and the rules."""

import importlib

from django.apps import apps as django_apps
from django.urls import reverse

from origin.models.project.prj_models import ProjectStatus, ProjectStatusAction
from origin.services.project_status_actions import DEFAULT_PAIRS, MAX_ACTIONS
from origin.services.project_statuses import ensure_project_statuses
from origin.tests.test_project_statuses import StatusTestBase

migration = importlib.import_module("origin.migrations.0312_project_status_action_mip2603")


class ActionTestBase(StatusTestBase):
    def actions_url(self, action_id=None, project=None):
        pid = (project or self.project).project_id
        if action_id is None:
            return reverse("project_status_actions", args=[pid])
        return reverse("project_status_action_detail", args=[pid, action_id])

    def read(self, project=None):
        response = self.client.get(self.actions_url(project=project))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def pairs(self, data=None):
        return [(a["beforeKey"], a["afterKey"]) for a in (data or self.read())["actions"]]

    def add_action(self, before, after, **extra):
        return self.client.post(
            self.actions_url(),
            {"before_status_id": before.status_id, "after_status_id": after.status_id, **extra},
            format="json",
        )

    def action(self, before, after):
        return ProjectStatusAction.objects.get(
            project=self.project,
            before_status=self.builtin(before),
            after_status=self.builtin(after),
        )


class DefaultTests(ActionTestBase):
    def test_a_project_nobody_set_up_is_served_the_defaults_and_writes_nothing(self):
        data = self.read()
        self.assertEqual(self.pairs(data), [p for p in DEFAULT_PAIRS if "In Review" not in p])
        self.assertEqual({a["actionId"] for a in data["actions"]}, {None})
        self.assertEqual({a["beforeStatusId"] for a in data["actions"]}, {None})
        self.assertEqual(
            [a["defaultKey"] for a in data["actions"]],
            ["start", "complete", "resume", "resume", "reopen", "reopen"],
        )
        self.assertTrue(data["canAct"])
        self.assertFalse(ProjectStatus.objects.filter(project=self.project).exists())
        self.assertFalse(ProjectStatusAction.objects.filter(project=self.project).exists())

    def test_setting_up_statuses_writes_the_default_actions(self):
        ensure_project_statuses(self.project)
        ensure_project_statuses(self.project)
        data = self.read()
        self.assertEqual(self.pairs(data), list(DEFAULT_PAIRS))
        self.assertEqual({a["title"] for a in data["actions"]}, {None})
        self.assertTrue(all(a["actionId"] and a["enabled"] for a in data["actions"]))
        self.assertEqual(data["actions"][2]["defaultKey"], "mark_ready")

    def test_the_migration_seeds_the_projects_that_already_had_statuses(self):
        ensure_project_statuses(self.project)
        ProjectStatusAction.objects.all().delete()
        # A project set up before "Rejected" existed gets the pairs it can have.
        ProjectStatus.objects.filter(project=self.project, builtin_key="Rejected").delete()
        untouched = self.make_project("Bare", "BA")
        migration.seed(django_apps, None)
        migration.seed(django_apps, None)
        self.assertEqual(self.pairs(), [p for p in DEFAULT_PAIRS if "Rejected" not in p])
        self.assertFalse(ProjectStatusAction.objects.filter(project=untouched).exists())
        self.assertEqual(migration.DEFAULT_PAIRS, DEFAULT_PAIRS)

    def test_deleting_every_action_is_kept(self):
        ensure_project_statuses(self.project)
        ProjectStatusAction.objects.filter(project=self.project).delete()
        ensure_project_statuses(self.project)
        self.assertEqual(self.read()["actions"], [])


class WriteTests(ActionTestBase):
    def setUp(self):
        super().setUp()
        self.qa = self.add("QA", "WIP")

    def test_add_a_custom_action(self):
        response = self.add_action(self.qa, self.builtin("Closed"), title="  Ship   it ")
        self.assertEqual(response.status_code, 201, response.data)
        added = response.data["actions"][-1]
        self.assertEqual(
            (added["title"], added["defaultKey"], added["beforeStatusId"]),
            ("Ship it", None, self.qa.status_id),
        )

    def test_a_default_pair_added_again_needs_no_title(self):
        row = self.action("Open", "WIP")
        self.client.delete(self.actions_url(row.action_id))
        response = self.add_action(self.builtin("Open"), self.builtin("WIP"))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(response.data["actions"][-1]["title"])

    def test_refusals(self):
        closed, opened = self.builtin("Closed"), self.builtin("Open")
        other = self.make_project("Other", "OT")
        foreign = self.builtin("Open", project=other)
        for before, after, extra, code in (
            (opened, self.builtin("WIP"), {}, "duplicate"),
            (self.qa, self.qa, {"title": "x"}, "same_status"),
            (self.qa, closed, {}, "title_required"),
            (self.qa, closed, {"title": " "}, "title_required"),
            (self.qa, closed, {"title": "x" * 25}, "title_too_long"),
            (self.qa, closed, {"title": 3}, "bad_value"),
            (self.qa, closed, {"title": "x", "enabled": "yes"}, "bad_value"),
            (foreign, closed, {"title": "x"}, "bad_status"),
        ):
            response = self.add_action(before, after, **extra)
            self.assertEqual((response.status_code, response.data.get("code")), (400, code))

    def test_a_status_that_is_off_cannot_be_newly_picked_but_the_action_still_edits(self):
        pending = self.builtin("Pending")
        row = self.action("Pending", "WIP")
        self.client.patch(self.url(status_id=pending.status_id), {"archived": True}, format="json")
        response = self.add_action(self.qa, pending, title="Park")
        self.assertEqual(response.data["code"], "archived")
        response = self.client.patch(
            self.actions_url(row.action_id), {"title": "Again"}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)

    def test_limit(self):
        rows = list(ProjectStatus.objects.filter(project=self.project))
        taken = set(
            ProjectStatusAction.objects.filter(project=self.project).values_list(
                "before_status_id", "after_status_id"
            )
        )
        free = [
            (a, b) for a in rows for b in rows if a != b and (a.status_id, b.status_id) not in taken
        ]
        room = MAX_ACTIONS - len(taken)
        for before, after in free[:room]:
            self.assertEqual(self.add_action(before, after, title="Go").status_code, 201)
        response = self.add_action(*free[room], title="Go")
        self.assertEqual((response.status_code, response.data["code"]), (400, "too_many"))

    def test_edit_and_reset_a_title(self):
        row = self.action("WIP", "Closed")
        url = self.actions_url(row.action_id)
        response = self.client.patch(url, {"title": "Done!"}, format="json")
        self.assertEqual(self.fresh(row).title, "Done!")
        response = self.client.patch(url, {"title": None}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(self.fresh(row).title)

    def test_edit_to_a_pair_without_a_default_needs_a_title(self):
        row = self.action("WIP", "Closed")
        url = self.actions_url(row.action_id)
        response = self.client.patch(url, {"before_status_id": self.qa.status_id}, format="json")
        self.assertEqual(response.data["code"], "title_required")
        response = self.client.patch(
            url, {"before_status_id": self.qa.status_id, "title": "Ship it"}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)

    def test_edit_to_an_existing_pair_is_refused(self):
        row = self.action("WIP", "Closed")
        response = self.client.patch(
            self.actions_url(row.action_id),
            {
                "before_status_id": self.builtin("Open").status_id,
                "after_status_id": self.builtin("WIP").status_id,
            },
            format="json",
        )
        self.assertEqual(response.data["code"], "duplicate")

    def test_turn_off_delete_and_reorder(self):
        row = self.action("Closed", "Open")
        response = self.client.patch(
            self.actions_url(row.action_id), {"enabled": False}, format="json"
        )
        self.assertFalse(self.fresh(row).enabled)
        response = self.client.put(self.actions_url(), {"order": [row.action_id]}, format="json")
        self.assertEqual(response.data["actions"][0]["actionId"], row.action_id)
        self.assertEqual(self.pairs(response.data)[1], ("Open", "WIP"))
        response = self.client.delete(self.actions_url(row.action_id))
        self.assertNotIn(("Closed", "Open"), self.pairs(response.data))
        response = self.client.delete(self.actions_url(row.action_id))
        self.assertEqual(response.status_code, 404)
        response = self.client.put(self.actions_url(), {"order": "x"}, format="json")
        self.assertEqual(response.data["code"], "bad_value")

    def test_a_deleted_status_takes_its_actions(self):
        self.add_action(self.qa, self.builtin("Closed"), title="Ship it")
        before = len(self.read()["actions"])
        self.client.delete(self.url(status_id=self.qa.status_id))
        self.assertEqual(len(self.read()["actions"]), before - 1)

    def test_another_projects_action_cannot_be_changed_through_mine(self):
        other = self.make_project("Other", "OT")
        ensure_project_statuses(other)
        foreign = ProjectStatusAction.objects.filter(project=other).first()
        response = self.client.delete(self.actions_url(foreign.action_id))
        self.assertEqual(response.status_code, 404)

    def test_who_may_read_and_change(self):
        row = self.action("Open", "WIP")
        self.authenticate(self.user2)
        data = self.read()
        self.assertEqual((data["canManage"], data["canAct"]), (False, True))
        for response in (
            self.add_action(self.qa, self.builtin("Closed"), title="x"),
            self.client.put(self.actions_url(), {"order": []}, format="json"),
            self.client.patch(self.actions_url(row.action_id), {"enabled": False}, format="json"),
            self.client.delete(self.actions_url(row.action_id)),
        ):
            self.assertEqual(response.status_code, 403)
        other = self.make_project("Mine only", "MO")
        self.assertEqual(self.client.get(self.actions_url(project=other)).status_code, 404)

    def test_an_archived_project_offers_no_buttons_and_takes_no_change(self):
        self.project.archived_at = "2026-11-01T00:00:00Z"
        self.project.save()
        self.assertFalse(self.read()["canAct"])
        response = self.add_action(self.qa, self.builtin("Closed"), title="x")
        self.assertGreaterEqual(response.status_code, 400)
