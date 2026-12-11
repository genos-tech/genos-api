"""A collected "previous answer" is shared only when every tool of the run is covered by its
sources, or returns nothing private (MIP-3080).

Reuses the real chunker, the search view and the in-memory index of `test_shared_answers_access`.
"""

from origin.search_engine import shared_answers
from origin.search_engine.agent import source_visibility
from origin.search_engine.agent.tools import FLAGGED_REGISTRY, REGISTRY
from origin.search_engine.models import AgentStep

from .test_shared_answers_access import AnswerAccessTestCase


class AnswerToolTests(AnswerAccessTestCase):
    def add_step(self, run, tool_name, result_json=None):
        AgentStep.objects.create(
            run=run, step_index=1, tool_name=tool_name, result_json=result_json
        )

    def assert_not_shown(self, run):
        self.assertEqual(self.found(client=self.client2), [])
        self.assertEqual(self.found(), [])
        self.assertEqual(
            shared_answers.judge_run(run, opted_out=set()).state, shared_answers.WITHHELD
        )
        self.assertFalse(
            shared_answers.still_shareable(shared_answers.completed_runs())
            .filter(pk=run.pk)
            .exists()
        )

    def test_a_run_that_also_used_another_tool_is_not_shown(self):  # reproduction
        for tool_name in (
            "list_my_unread",
            "list_my_inbox",
            "list_my_waiting_comments",
            "get_team_members",
            "update_task",
            "a_tool_added_later",
        ):
            with self.subTest(tool=tool_name):
                run = self.collect_task_answer()
                self.assertIn(str(run.run_id), self.found(client=self.client2))

                self.add_step(run, tool_name, {"items": []})

                self.assert_not_shown(run)
                run.delete()
                self.index.docs.clear()

    def test_the_tool_name_is_enough_once_the_output_is_gone(self):
        run = self.collect_task_answer()
        self.add_step(run, "list_my_unread", None)

        self.assert_not_shown(run)

    def test_listed_tools_and_text_turns_keep_the_answer(self):
        run = self.collect_task_answer()
        self.add_step(run, "search_web", {"results": []})
        self.add_step(run, "")

        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])
        self.assertTrue(
            shared_answers.still_shareable(shared_answers.completed_runs())
            .filter(pk=run.pk)
            .exists()
        )


class ToolListTests(AnswerAccessTestCase):
    def test_every_app_tool_is_in_exactly_one_list(self):
        lists = (
            source_visibility.SOURCE_COVERED_TOOLS,
            source_visibility.PUBLIC_RESULT_TOOLS,
            source_visibility.UNSHARED_TOOLS,
        )
        listed = [name for names in lists for name in names]

        self.assertEqual(len(listed), len(set(listed)), "a tool is in two lists")
        self.assertEqual(
            set(listed),
            set(REGISTRY) | set(FLAGGED_REGISTRY),
            "put a new tool in one of the three lists in source_visibility",
        )
