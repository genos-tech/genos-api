"""A run is shared only when its step record is complete (MIP-3084).

The shared-answer rule reads a run's saved steps, so a run that went on after a step
could not be saved is kept out. Runs the real view and loop on the harness of
`test_agent_resume_system_extra`; the model, the tools and the failed insert are faked.
"""

from unittest import mock

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine import shared_answers
from origin.search_engine.agent.tools import REGISTRY
from origin.search_engine.llm.types import FunctionCall
from origin.search_engine.models import AgentRun, AgentStep
from origin.tests.test_agent_resume_system_extra import ASK_URL, PROPOSAL, ResumeBase


class FakeRead:
    requires_approval = False

    def __init__(self, name, result):
        real = REGISTRY[name]
        self.name = name
        self.description = real.description
        self.parameters_schema = real.parameters_schema
        self.result = result

    def run(self, args, ctx):
        return {"__summary__": "read", **self.result}


class ReadingModel:
    """Each call plays the next entry of `script`: a tool name to call, else the answer."""

    def __init__(self, script):
        self.script = script

    def generate_step(self, messages, tools, system_instruction, **kwargs):
        step = self.script.pop(0) if self.script else "answer"
        if step == "answer":
            yield ("All done.", None)
        else:
            args = dict(PROPOSAL) if step == "create_task" else {}
            yield (None, FunctionCall(name=step, args=args))


class StepRecordTests(ResumeBase):
    def setUp(self):
        super().setUp()
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Launch", owner=self.user, project_system_user=self.user
        )
        ProjectMembers.objects.create(project=project, attendee=self.user)
        projects = [{"project_id": project.project_id, "project_name": "Launch"}]
        patcher = mock.patch.dict(
            REGISTRY,
            {
                "list_projects": FakeRead("list_projects", {"projects": projects}),
                "list_my_unread": FakeRead("list_my_unread", {"items": []}),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model.generate_step = ReadingModel(self.model.script).generate_step

    def fail_tool_steps(self, tool_name):
        create = AgentStep.objects.create

        def failing(**fields):
            if fields.get("tool_name") == tool_name:
                raise RuntimeError("insert failed")
            return create(**fields)

        return mock.patch.object(AgentStep.objects, "create", side_effect=failing)

    def answer(self):
        payload = {"query": "do the thing", "team_id": str(self.team.team_id)}
        return self.read(self.client.post(ASK_URL, payload, format="json"))

    def assert_kept_out(self, run):
        self.assertEqual(
            shared_answers.judge_run(run, opted_out=set()).state, shared_answers.WITHHELD
        )
        self.assertFalse(
            shared_answers.still_shareable(shared_answers.completed_runs())
            .filter(pk=run.pk)
            .exists()
        )

    def test_a_run_with_an_unsaved_step_is_not_shared(self):  # reproduction
        self.model.script[:] = ["list_projects", "list_my_unread", "answer"]
        with self.fail_tool_steps("list_my_unread"):
            events = self.answer()

        # The person's own answer is not affected.
        self.assertIn("done", [e["type"] for e in events], events)
        self.assertNotIn("error", [e["type"] for e in events], events)
        run = AgentRun.objects.get()
        self.assertEqual(run.status, "done")
        self.assertFalse(run.steps.filter(tool_name="list_my_unread").exists())
        self.assert_kept_out(run)

    def test_a_run_with_every_step_saved_is_not_marked(self):
        self.model.script[:] = ["list_projects", "answer"]
        self.answer()
        run = AgentRun.objects.get()
        self.assertFalse(run.withheld_from_team_answers)
        self.assertEqual(
            shared_answers.judge_run(run, opted_out=set()).state, shared_answers.COLLECT
        )

    def test_the_mark_is_kept_through_a_pause_and_resume(self):
        self.model.script[:] = ["list_projects", "list_my_unread", "create_task", "answer"]
        with self.fail_tool_steps("list_my_unread"):
            run_id, token = self.ask()
        self.assertTrue(self.row(run_id).withheld_from_team_answers)

        self.decide_to_the_end(run_id, token)
        run = self.row(run_id)
        self.assertEqual(run.status, "done")
        self.assertTrue(run.withheld_from_team_answers)
