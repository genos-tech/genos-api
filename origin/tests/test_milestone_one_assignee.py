"""MIP-4385: a milestone holds one assignee; more people are Collaborators.

A caller that still sends several (an older app, an AI app) is not refused: the first is the
assignee, the others become Collaborators, whoever may not be one is left off and named, and
the reply says so. Nobody is both. The database allows one row per milestone.
"""

import importlib

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.urls import reverse

from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneAssignees
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.manage_milestone import MANAGE_MILESTONE
from origin.search_engine.agent.tools.update_task import UPDATE_TASK
from origin.services.milestone_service import sync_milestone_assignees
from origin.services.task_milestone_conversion import convert_task_to_milestone
from origin.tests.test_milestone_people import MilestonePeopleBase
from origin.views.utils.scope_guards import can_access_task

User = get_user_model()


class OneAssigneeBase(MilestonePeopleBase):
    def setUp(self):
        super().setUp()
        # On the team and on the project; `teammate` is on the team only, `guest` on the
        # project only, `outsider` on neither.
        self.member = self.person("member", project=True)
        self.elsewhere_on_team = self.person("mate2", project=False)
        self.ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))

    def person(self, name, *, project):
        user = User.objects.create_user(username=name, email=f"{name}@x.com", password="pw123456")
        TeamMembers.objects.create(team=self.team, attendee=user)
        if project:
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=user)
        return user

    def tool(self, **args):
        return MANAGE_MILESTONE.run(args, self.ctx)

    def row(self, milestone):
        milestone.refresh_from_db()
        milestone.task.refresh_from_db()
        return milestone.task

    def holds(self, milestone, assignee, *collaborators):
        self.assertEqual(self.assignees(milestone), {assignee.id} if assignee else set())
        self.assertEqual(self.collaborators(milestone), {u.id for u in collaborators})
        if assignee:
            self.assertEqual(self.row(milestone).assignee_id, assignee.id)


class RestTests(OneAssigneeBase):
    def test_a_create_with_several_takes_the_first_and_names_who_was_left_off(self):
        res = self.create(
            assignee_ids=[
                self.teammate.id,
                self.member.id,
                self.elsewhere_on_team.id,
                self.outsider.id,
                self.guest.id,
            ]
        )
        self.assertEqual(res.status_code, 201, res.data)
        milestone = self.made(res)
        self.holds(milestone, self.teammate, self.member, self.guest)
        note = res.data["assigneeNote"]
        self.assertEqual(note["assigneeId"], str(self.teammate.id))
        self.assertEqual(note["asCollaboratorIds"], [str(self.member.id), str(self.guest.id)])
        self.assertEqual(
            note["leftOffIds"], [str(self.elsewhere_on_team.id), str(self.outsider.id)]
        )
        # Named by what the caller may see: a teammate by name, a stranger only by id.
        self.assertIn("mate2", note["message"])
        self.assertIn(str(self.outsider.id), note["message"])
        self.assertNotIn("outsider", note["message"].replace("Left off", ""))
        # The lists keep their shape, and nobody gained a way in.
        self.assertEqual(len(res.data["milestone"]["assignees"]), 1)
        for left in (self.elsewhere_on_team, self.outsider):
            self.assertFalse(can_access_task(milestone.task_id, str(left.id)))

    def test_one_person_sent_says_nothing_more(self):
        res = self.create(assignee_ids=[self.member.id])
        self.assertNotIn("assigneeNote", res.data)

    def test_a_create_keeps_both_the_forms_collaborators_and_the_extras(self):
        res = self.create(
            assignee_ids=[self.member.id, self.guest.id], collaborators=[self.user.id]
        )
        self.holds(self.made(res), self.member, self.user, self.guest)

    def test_the_assignee_in_the_collaborator_list_is_kept_off_it(self):
        res = self.create(assignee_ids=[self.member.id], collaborators=[self.member.id])
        self.holds(self.made(res), self.member)
        milestone = self.made(res)
        self.assertEqual(
            self.patch(milestone, collaborators=[self.member.id, self.guest.id]).status_code, 200
        )
        self.holds(milestone, self.member, self.guest)

    def test_a_save_can_swap_the_assignee_and_make_the_old_one_a_collaborator(self):
        milestone = self.made(self.create(assignee_ids=[self.member.id]))
        res = self.patch(milestone, assignee_ids=[self.guest.id], collaborators=[self.member.id])
        self.assertEqual(res.status_code, 200, res.data)
        self.holds(milestone, self.guest, self.member)

    def test_an_older_app_adding_a_second_person_keeps_the_first_as_assignee(self):
        milestone = self.made(self.create(assignee_ids=[self.member.id]))
        res = self.patch(milestone, assignee_ids=[self.member.id, self.guest.id])
        self.holds(milestone, self.member, self.guest)
        self.assertEqual(res.data["assigneeNote"]["asCollaboratorIds"], [str(self.guest.id)])

    def test_the_new_assignee_leaves_the_collaborators(self):
        milestone = self.made(self.create(collaborators=[self.guest.id]))
        self.patch(milestone, assignee_ids=[self.guest.id])
        self.holds(milestone, self.guest)

    def test_the_assignee_endpoint_replaces(self):
        milestone = self.made(
            self.create(assignee_ids=[self.member.id], collaborators=[self.guest.id])
        )
        res = self.client.post(
            reverse("milestone_assignees_add", args=[milestone.milestone_id]),
            {"user_id": str(self.guest.id)},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.holds(milestone, self.guest)
        self.assertEqual(len(res.data["milestone"]["assignees"]), 1)

    def test_a_save_of_the_milestones_own_row_keeps_the_assignee_off_the_list(self):
        milestone = self.made(self.create(assignee_ids=[self.member.id]))
        res = self.client.put(
            reverse("task_create"),
            {
                "task_id": milestone.task_id,
                "assignee": str(self.guest.id),
                "collaborators": [str(self.guest.id), str(self.member.id)],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.holds(milestone, self.guest, self.member)

    def test_a_task_that_becomes_a_milestone_keeps_its_assignee_off_the_list(self):
        from origin.models.task.task_models import TaskMaster

        task = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            title="Plan",
            reporter=self.user,
            assignee=self.member,
        )
        task.collaborators.set([self.member, self.guest])
        milestone = convert_task_to_milestone(task.task_id)
        self.holds(milestone, self.member, self.guest)

    def made(self, res):
        from origin.models.task.milestone_models import MilestoneMaster

        return MilestoneMaster.objects.get(milestone_id=res.data["milestone"]["milestoneId"])


class AiToolTests(OneAssigneeBase):
    def create_by_tool(self, *people, **extra):
        out = self.tool(
            action="create",
            project_id=self.project.project_id,
            title="Launch",
            assignee_ids=[str(p.id) for p in people],
            **extra,
        )
        from origin.models.task.milestone_models import MilestoneMaster

        return out, MilestoneMaster.objects.get(milestone_id=out["milestone_id"])

    def test_create_with_several_says_what_became_of_them(self):
        out, milestone = self.create_by_tool(self.member, self.guest, self.elsewhere_on_team)
        self.holds(milestone, self.member, self.guest)
        self.assertEqual(out["assignee_ids"], [str(self.member.id)])
        self.assertEqual(out["as_collaborator_ids"], [str(self.guest.id)])
        self.assertEqual(out["left_off_ids"], [str(self.elsewhere_on_team.id)])
        self.assertIn("one assignee", out["assignee_note"])
        self.assertIn("mate2", out["assignee_note"])
        self.assertIn(out["assignee_note"], out["__summary__"])

    def test_an_id_that_is_no_person_is_left_off_not_refused(self):
        out = self.tool(
            action="create",
            project_id=self.project.project_id,
            title="Launch",
            assignee_ids=[str(self.member.id), "bob"],
        )
        self.assertEqual(out["left_off_ids"], ["bob"])

    def test_update_reports_only_what_changed(self):
        _, milestone = self.create_by_tool(self.member)
        update = lambda *people: self.tool(  # noqa: E731
            action="update",
            milestone_id=milestone.milestone_id,
            assignee_ids=[str(p.id) for p in people],
        )
        out = update(self.member, self.guest)
        self.assertEqual(out["changed_fields"], ["collaborators"])
        self.holds(milestone, self.member, self.guest)
        # Nothing to do, and the reply still says who was left off.
        out = update(self.member, self.elsewhere_on_team)
        self.assertEqual(out["changed_fields"], [])
        self.assertEqual(out["left_off_ids"], [str(self.elsewhere_on_team.id)])
        out = update(self.guest, self.member)
        self.assertEqual(out["changed_fields"], ["assignees", "collaborators"])
        self.holds(milestone, self.guest, self.member)

    def test_an_ai_app_sets_the_collaborators_on_the_milestones_own_task(self):
        _, milestone = self.create_by_tool(self.member)
        out = UPDATE_TASK.run(
            {
                "task_id": milestone.task_id,
                "collaborators": [str(self.guest.id), str(self.member.id)],
            },
            self.ctx,
        )
        self.holds(milestone, self.member, self.guest)
        self.assertEqual(out["changed_fields"], ["collaborators"])
        (said,) = [s for s in out["suggestions"] if s["kind"] == "collaborators"]
        self.assertEqual(said["user_ids"], [str(self.member.id)])


# The AI tool moves a milestone only with this on (it ships on; the suite's settings keep it off).
@override_settings(SEARCH_ENGINE={**settings.SEARCH_ENGINE, "AGENT_PARITY_TOOLS": True})
class MoveTests(OneAssigneeBase):
    def test_a_move_judges_a_collaborator_against_the_destination(self):
        there = ProjectMaster.objects.create(
            team=self.team,
            project_name="There",
            code="THR",
            owner=self.user,
            project_system_user=self.user,
        )
        for person in (self.user, self.member):
            ProjectMembers.objects.create(team=self.team, project=there, attendee=person)
        sent = [str(self.member.id), str(self.guest.id)]
        for label, move in (
            ("app", lambda m: self.patch(m, project_id=there.project_id, assignee_ids=sent).data),
            (
                "ai",
                lambda m: self.tool(
                    action="update",
                    milestone_id=m.milestone_id,
                    project_id=there.project_id,
                    assignee_ids=sent,
                ),
            ),
        ):
            with self.subTest(label=label):
                milestone = self.make()
                sync_milestone_assignees(milestone, [str(self.member.id), str(self.guest.id)])
                self.assertEqual(self.collaborators(milestone), {self.guest.id})
                out = move(milestone)
                left = out["assigneeNote"]["leftOffIds"] if label == "app" else out["left_off_ids"]
                self.assertEqual(left, [str(self.guest.id)])
                self.holds(milestone, self.member)


class DatabaseTests(OneAssigneeBase):
    def test_a_second_row_cannot_be_written(self):
        milestone = self.make()
        sync_milestone_assignees(milestone, [str(self.member.id)])
        with self.assertRaises(IntegrityError), transaction.atomic():
            MilestoneAssignees.objects.create(
                milestone=milestone, team=milestone.team, user=self.guest
            )

    def test_the_migration_moves_extra_people_to_the_collaborators(self):
        """The data step, run on rows an older release could have left: the constraint is
        dropped for the test, and the transaction puts it back."""
        from django.apps import apps

        milestone = self.make()
        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER TABLE origin_milestoneassignees DROP CONSTRAINT one_assignee_per_milestone"
            )
        for person in (self.member, self.guest, self.elsewhere_on_team):
            MilestoneAssignees.objects.create(milestone=milestone, team=milestone.team, user=person)
        migration = importlib.import_module("origin.migrations.0370_one_milestone_assignee_data")

        migration.keep_one_assignee(apps, None)

        self.holds_rows(milestone, self.member)
        self.assertEqual(self.collaborators(milestone), {self.guest.id})

    def holds_rows(self, milestone, person):
        self.assertEqual(self.assignees(milestone), {person.id})
