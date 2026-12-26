"""`answer_has_no_internals`: an answer that shows an internal id or a tool name fails (no model)."""

from __future__ import annotations

from django.test import SimpleTestCase

from origin.search_engine.agent.evals.group import content_checks, harness

U = "c54505c5-d24a-4f1a-bf23-ddd135645b88"


class AnswerInternalsTests(SimpleTestCase):
    def found(self, answer):
        return content_checks.answer_internals(answer)

    def test_what_a_person_may_read_passes(self):
        for answer in (
            "",
            "Ben closed it on Friday.",
            f"[@Ben](user:{U}) asked for a CSV export.",
            "See [the launch task](task:12) and [the plan](note:personal:88).",
            f"[Bob's thread](chat:pm:{U}:thread:{U}) says so [task:12].",
            f"Two tasks moved [task:8, task:6]; the review is [calendar_event:{U}:abc_1].",
            f"Open https://genosai.dev/workspace/todo/2026-12-25/item/3 or [here](/workspace/chat/{U}).",
            "Your tasks are listed above; MIP-3835 is one.",
            "ユーザーは2026-12-25に対応しました。",
        ):
            with self.subTest(answer=answer):
                self.assertEqual(self.found(answer), [])

    def test_an_internal_id_or_a_tool_name_is_found(self):
        for answer in (
            "[@Ben](user:p3) asked.",
            "[user:p3] asked.",
            "user:p3 asked.",
            f"The assignee is {U}.",
            f"[{U}](user:{U}) asked.",
            "Its assignee_id is empty.",
            "The user ID: 42 closed it.",
            "Task id 6192 is closed.",
            "I used get_timeline to check.",
            "`search_knowledge_base` found nothing.",
            "get_task_historyで確認しました。",
        ):
            with self.subTest(answer=answer):
                self.assertNotEqual(self.found(answer), [])

    def test_the_expect_key_fails_the_case(self):
        self.assertIn("answer_has_no_internals", harness.GROUP_EXPECT_KEYS)
        for answer, ok in (("Ben closed it.", True), ("I called get_timeline.", False)):
            (check,) = harness.group_checks(
                {"answer_has_no_internals": True}, answer=answer, tools=[], calls=1, tool_text=""
            )
            self.assertEqual((check["name"], check["ok"]), ("answer_has_no_internals", ok))

    def test_the_task_history_cases_use_it(self):
        cases = harness.select_cases(
            harness.load_cases(include_legacy=False), tags=["t1271", "t1281"]
        )
        self.assertTrue(cases)
        missing = [
            c.id
            for c in cases
            if c.raw.get("kind", "behaviour") == "behaviour"
            and not (c.raw.get("expect") or {}).get("answer_has_no_internals")
        ]
        self.assertEqual(missing, [])
