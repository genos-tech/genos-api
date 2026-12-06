"""`GET projects/<id>/automation-rules/incoming/` (MIP-2702): moving rules of other projects whose
destination is this project, shown only for sources the reader manages."""

from django.urls import reverse
from django.utils import timezone

from origin.models.task.automation_models import AutomationRule
from origin.tests.test_automation_rules import AutomationTestBase


class IncomingRulesTests(AutomationTestBase):
    def url(self, project=None):
        return reverse("automation_rules_incoming", args=[(project or self.x).project_id])

    def get(self, project=None):
        return self.client.get(self.url(project))

    def test_editor_of_both_sees_rule_with_source_name(self):
        r = self.rule(self.a, name="Hand over")
        data = self.get().data["rules"]
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["ruleId"], r.id)
        self.assertEqual(data[0]["source"], {"projectId": self.a.project_id, "name": "Alpha"})
        self.assertEqual(data[0]["setStatus"], "Open")
        self.assertEqual(
            set(data[0]),
            {
                "ruleId",
                "name",
                "enabled",
                "disabledReason",
                "appliesTo",
                "triggerType",
                "source",
                "setStatus",
                "setCustomStatusId",
            },
        )

    def test_editor_of_destination_but_viewer_of_source_gets_empty_list(self):
        self.rule(self.a)
        from origin.models.project.prj_models import ProjectMembers

        ProjectMembers.objects.filter(project=self.x, attendee=self.user2).update(
            member_role="editor"
        )
        self.authenticate(self.user2)
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"rules": []})

    def test_not_listed(self):
        self.rule(self.a, name="no move")
        AutomationRule.objects.filter(project=self.a).update(moves_task=False)
        self.rule(self.x, name="own")  # a rule of this project itself
        archived = self.project("Arch", "AR")
        archived.archived_at = timezone.now()
        archived.save()
        self.rule(archived)
        gone = self.project("Gone", "GO")
        self.rule(gone)
        gone.is_deleted = True
        gone.save()
        self.assertEqual(self.get().data["rules"], [])

    def test_move_without_status_and_milestone_rule(self):
        self.rule(self.a, set_status="", applies_to="milestone", name="M")
        row = self.get().data["rules"][0]
        self.assertIsNone(row["setStatus"])
        self.assertEqual(row["appliesTo"], "milestone")

    def test_disabled_rule_returned_with_flag(self):
        self.rule(self.a, enabled=False)
        self.assertFalse(self.get().data["rules"][0]["enabled"])

    def test_ordered_by_source_name_then_position(self):
        b = self.project("Beta", "BB")
        self.rule(b, name="b0")
        self.rule(self.a, name="a1", position=1)
        self.rule(self.a, name="a0", position=0)
        self.assertEqual([r["name"] for r in self.get().data["rules"]], ["a0", "a1", "b0"])

    def test_reader_not_on_destination_is_404(self):
        outsider = self.person("outsider")
        self.authenticate(outsider)
        self.assertEqual(self.get().status_code, 404)

    def test_viewer_of_destination_is_403(self):
        self.authenticate(self.user2)
        self.assertEqual(self.get().status_code, 403)

    def test_query_count_flat_with_many_sources(self):
        self.rule(self.a)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as one:
            self.get()
        for i in range(4):
            p = self.project(f"P{i}", f"P{i}")
            self.rule(p)
        with CaptureQueriesContext(connection) as many:
            self.get()
        self.assertEqual(len(one), len(many))
        self.assertEqual(len(self.get().data["rules"]), 5)
