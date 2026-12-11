"""A collected "previous answer" is shared only when every tool of the run is covered by its
sources, or returns nothing private (MIP-3080).

Reuses the real chunker, the search view and the in-memory index of `test_shared_answers_access`.
"""

from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.project.prj_models import ProjectMembers
from origin.models.task.task_models import TaskMaster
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

    def test_a_run_with_a_read_that_added_no_source_is_not_shown(self):  # reproduction
        for tool_name, result in (
            ("list_tasks", {"tasks": []}),
            ("get_stale_tasks", {"tasks": []}),
            ("search_knowledge_base", {"matches": []}),
            ("list_projects", {"projects": []}),
            ("list_my_chats", {"chats": []}),
            ("list_today_todos", {"local_date": "2026-01-05", "items": []}),
            ("list_uncompleted_todos", {"items": []}),
        ):
            with self.subTest(tool=tool_name):
                run = self.collect_task_answer()
                self.assertIn(str(run.run_id), self.found(client=self.client2))

                self.add_step(run, tool_name, result)

                self.assertEqual(self.found(client=self.client2), [])
                self.assertEqual(self.found(), [])
                self.assertEqual(
                    shared_answers.judge_run(run, opted_out=set()).state, shared_answers.WITHHELD
                )
                run.delete()
                self.index.docs.clear()

    def test_a_read_whose_output_is_gone_with_no_record_is_not_shown(self):
        run = self.collect_task_answer()
        self.add_step(run, "list_tasks", None)

        self.assertEqual(self.found(client=self.client2), [])
        self.assertEqual(self.found(), [])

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


class AnswerResultTests(AnswerAccessTestCase):
    def assert_withheld(self, run):
        self.assertEqual(self.found(), [])
        self.assertEqual(self.found(client=self.client2), [])
        self.assertEqual(
            shared_answers.judge_run(run, opted_out=set()).state, shared_answers.WITHHELD
        )

    def test_a_run_with_a_failed_tool_call_is_not_shown(self):
        run = self.collect_task_answer()
        AgentStep.objects.create(run=run, step_index=1, tool_name="list_tasks", error="Unknown")

        self.assert_withheld(run)
        self.assertFalse(
            shared_answers.still_shareable(shared_answers.completed_runs())
            .filter(pk=run.pk)
            .exists()
        )

    def test_a_run_that_used_a_skill_is_not_shown(self):
        run = self.collect_task_answer()
        run.skill_ref = {"id": 1}
        run.save(update_fields=["skill_ref"])

        self.assert_withheld(run)
        self.assertFalse(
            shared_answers.still_shareable(shared_answers.completed_runs())
            .filter(pk=run.pk)
            .exists()
        )

    def collect_note_search(self, **match):
        note = PersonalNoteMaster.objects.create(team=self.team, owner=self.user, title="N")
        return self.collect(
            "search_knowledge_base",
            {
                "matches": [
                    {
                        "entity_type": "note",
                        "entity_id": f"note:personal:{note.note_id}",
                        "note_id": note.note_id,
                        "note_type": "personal",
                        **match,
                    }
                ]
            },
        )

    def test_a_note_match_with_a_location_path_is_not_shown(self):
        run = self.collect_note_search()
        self.assertEqual(self.found(), [str(run.run_id)])

        match = {**run.steps.get().result_json["matches"][0], "context_path": "A / B"}
        run.steps.update(result_json={"matches": [match]})

        self.assert_withheld(run)

    def test_a_note_search_whose_output_is_gone_is_not_shown(self):
        run = self.collect_note_search()
        source = run.steps.get().result_json["matches"][0]
        run.kept_sources = {"sources": [source], "every_read_sourced": True}
        run.save(update_fields=["kept_sources"])
        run.steps.update(result_json=None)

        self.assert_withheld(run)

    def test_a_task_read_in_full_is_shown_to_project_members_only(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(assignee=self.user2)
        listed = self.collect(
            "list_tasks",
            {"tasks": [{"task_id": self.task.task_id, "project_id": self.project.project_id}]},
        )
        ProjectMembers.objects.get(project=self.project, attendee=self.user2).delete()
        read = self.collect_task_answer()

        self.assertIn(str(read.run_id), self.found())
        self.assertNotIn(str(read.run_id), self.found(client=self.client2))
        self.assertIn(str(listed.run_id), self.found())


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
