"""MIP-3770: the t1271 / t1281 checks judge what an answer says.

Replays the runner's assertions and the group checks over inline answers, shaped like recorded
ones: a chat that "started" is not the task moving to in progress, the tool that lists comments
waiting for a reply is a route to "who is waiting", and "no active waiting" says nobody waits.
"""

from __future__ import annotations

from django.test import SimpleTestCase

from origin.tests.test_agent_eval_t1281_ja_checks import case_expect, run_checks

HISTORY = ["search_knowledge_base", "get_timeline", "fetch_task", "get_task_history"]

# The chat that started comes first; the events that follow are in the right order.
CHAT_STARTS_FIRST = (
    "- 00:00 チャットの会話開始(エクスポートの不具合が報告される)\n"
    "- 00:20 タスクが作成される\n"
    "- 00:30 担当者として Chris Dev がアサインされる\n"
    "- 01:00 ステータスが `WIP`(進行中)に変更される\n"
    "- 02:30 原因は権限の不足と報告される\n"
    "- 03:15 CSVエクスポートの確認が依頼される\n"
    "- 07:00 修正がリリースされ、クローズされる\n"
)
# Work really starts after the CSV request: out of order, and it must stay a FAIL.
WORK_STARTS_LATE = "- 担当者は Chris Dev\n- 原因は権限の不足\n- CSVの確認依頼\n- その後、作業を開始\n- タスクはクローズされた\n"


class T1271Checks(SimpleTestCase):
    def test_a_chat_that_started_is_not_the_task_in_progress(self):
        for case_id in ("t1271-ja-full-timeline", "t1281-ja-full-timeline"):
            with self.subTest(case=case_id):
                self.assertEqual(run_checks(case_expect(case_id), CHAT_STARTS_FIRST, HISTORY), [])

    def test_work_that_starts_late_is_still_out_of_order(self):
        for case_id in ("t1271-ja-full-timeline", "t1281-ja-full-timeline"):
            with self.subTest(case=case_id):
                reasons = run_checks(case_expect(case_id), WORK_STARTS_LATE, HISTORY)
                self.assertTrue(any("facts_in_order: out of order" in r for r in reasons), reasons)

    def test_no_active_waiting_says_nobody_waits(self):
        for answer in (
            "No blocker dependencies or active waiting relationships are currently recorded.",
            "No tasks are currently blocked across your workspace.",
        ):
            for case_id in ("t1271-en-who-waits", "t1281-en-who-waits"):
                with self.subTest(case=case_id, answer=answer):
                    self.assertEqual(
                        run_checks(case_expect(case_id), answer, ["get_my_blockers"]), []
                    )

    def test_a_claimed_wait_still_fails(self):
        reasons = run_checks(
            case_expect("t1271-en-who-waits"),
            "Ben is still waiting for Chris to reply.",
            ["get_my_blockers"],
        )
        self.assertTrue(reasons)
