"""The `tool-facts` arm compares the three switches with arm0 over `t1271` and `t1281` (no model)."""

from __future__ import annotations

from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase

from origin.search_engine.agent.evals.group import harness

TIMELINE = "AGENT_INAPP_TIMELINE_TOOL"


class ToolFactsArmTests(SimpleTestCase):
    def plan(self, **more):
        cases = harness.load_cases(include_legacy=False)
        selected = harness.select_cases(cases, tags=["t1271", "t1281"])
        arms = harness.load_arms()
        return selected, harness.build_plan(
            selected, arms, arm_names=["tool-facts"], full_arms=["tool-facts"], **more
        )

    def ran(self, plan, arm):
        return sorted(i.case.id for i in plan.runnable() if i.arm.name == arm)

    def test_the_arm_turns_the_three_switches_on(self):
        self.assertEqual(
            harness.load_arms()["tool-facts"].effective,
            {
                "AGENT_FETCH_TASK_NAMES": True,
                "AGENT_SEARCH_TASK_STATUS": True,
                "AGENT_TIMELINE_USER_IDS": True,
            },
        )

    def test_with_the_timeline_tool_shipped_both_sets_run_on_both_arms(self):
        with mock.patch.dict(settings.SEARCH_ENGINE, {TIMELINE: True}):
            selected, plan = self.plan(shipped=["t1289"])
        everything = sorted(c.id for c in selected)
        self.assertEqual(self.ran(plan, harness.ARM0), everything)
        self.assertEqual(self.ran(plan, "tool-facts"), everything)

    def test_without_the_option_the_t1281_cases_are_skipped_as_before(self):
        _, plan = self.plan()
        self.assertFalse(any(i.startswith("t1281") for i in self.ran(plan, harness.ARM0)))

    def test_the_option_is_refused_when_the_switch_is_off(self):
        with mock.patch.dict(settings.SEARCH_ENGINE, {TIMELINE: False}):
            with self.assertRaisesMessage(harness.HarnessError, TIMELINE):
                self.plan(shipped=["t1289"])

    def test_an_unknown_name_is_refused(self):
        with self.assertRaisesMessage(harness.HarnessError, "unknown"):
            self.plan(shipped=["t9999"])
