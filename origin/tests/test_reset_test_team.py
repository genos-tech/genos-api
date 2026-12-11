"""`reset_test_team` empties a test team and refuses any other (MIP-2699).

Real commits, as in `test_team_purge`: the team's foreign keys are checked at COMMIT only. The
workspace is the demo seed made a real team whose people are all internal accounts.
"""

import io
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers, ProjectTags
from origin.models.skills.skill_models import Skill, SkillInstall
from origin.models.task.task_models import TaskMaster
from origin.services import team_reset
from origin.services.demo_seeder import create_demo_environment
from origin.tests.transaction_support import CheapFlushTransactionTestCase

User = get_user_model()


class ResetTestTeamTests(CheapFlushTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            username="reset_owner", email="reset_owner@example.com", password="x", is_demo=True
        )
        team_id = create_demo_environment(self.owner)["team_id"]
        TeamMaster.objects.filter(team_id=team_id).update(is_demo=False)
        self.team = TeamMaster.objects.get(team_id=team_id)
        User.objects.all().update(is_internal=True, is_demo=False)

    def _run(self, *args):
        out = io.StringIO()
        call_command(
            "reset_test_team", str(self.team.team_id), "--reason", "test run", *args, stdout=out
        )
        return out.getvalue()

    def _counts(self):
        return team_reset.survey(self.team.team_id)

    def test_a_dry_run_prints_counts_and_changes_nothing(self):
        before = self._counts()
        self.assertGreater(before["projects"], 0)

        out = self._run()

        self.assertIn(f"projects: {before['projects']}", out)
        self.assertEqual(self._counts(), before)
        self.assertFalse(
            SecurityEvent.objects.filter(action=SecurityAction.OPERATOR_TEAM_RESET).exists()
        )

    def test_apply_empties_the_team_and_keeps_it_and_its_people(self):
        members = TeamMembers.objects.filter(team=self.team).count()

        self._run("--apply")

        left = {kind: n for kind, n in self._counts().items() if n}
        self.assertEqual(left, {})
        self.assertFalse(TaskMaster.objects.filter(team=self.team).exists())
        self.assertTrue(TeamMaster.objects.filter(team_id=self.team.team_id).exists())
        self.assertEqual(TeamMembers.objects.filter(team=self.team).count(), members)
        event = SecurityEvent.objects.get(action=SecurityAction.OPERATOR_TEAM_RESET)
        self.assertEqual(str(event.team_id), str(self.team.team_id))
        self.assertGreater(event.metadata["found"]["projects"], 0)
        self._run("--apply")  # again: nothing left, no failure

    def test_project_and_tags_are_all_that_is_left(self):
        args = ("--project", "Pocketboard", "--tag", "bugfix", "--tag", "UI")

        self._run(*args)  # a dry run makes nothing
        self.assertFalse(ProjectMaster.objects.filter(project_name="Pocketboard").exists())

        self._run(*args, "--apply")

        project = ProjectMaster.objects.get(team=self.team)
        self.assertEqual(project.project_name, "Pocketboard")
        self.assertEqual(project.owner_id, self.team.owner_id)
        self.assertTrue(
            ProjectMembers.objects.filter(project=project, attendee=self.owner).exists()
        )
        self.assertEqual(
            sorted(ProjectTags.objects.filter(project=project).values_list("tag_name", flat=True)),
            ["UI", "bugfix"],
        )
        self.assertFalse(TaskMaster.objects.filter(team=self.team).exists())
        self._run(*args, "--apply")  # again: the old one goes, one comes
        self.assertEqual(ProjectMaster.objects.filter(team=self.team).count(), 1)

    def test_a_bad_project_or_tag_is_refused_before_anything_goes(self):
        before = self._counts()
        for args in (
            ("--tag", "UI"),
            ("--project", " "),
            ("--project", "P", "--tag", "UI", "--tag", "ui"),
            ("--project", "P", "--tag", ""),
        ):
            with self.assertRaises(CommandError):
                self._run(*args, "--apply")
        self.assertEqual(self._counts(), before)

    def _refused(self):
        before = TaskMaster.objects.filter(team=self.team).count()
        for args in ((), ("--apply",)):
            with self.assertRaisesMessage(CommandError, "Refused"):
                self._run(*args)
        with self.assertRaises(team_reset.ResetRefused):
            team_reset.reset(self.team.team_id)
        self.assertEqual(TaskMaster.objects.filter(team=self.team).count(), before)

    def _outsider(self, name):
        return User.objects.create_user(username=name, email=f"{name}@example.com", password="x")

    def test_refused_with_a_member_who_is_not_internal_even_one_who_left(self):
        TeamMembers.objects.create(
            team=self.team, attendee=self._outsider("left_member"), is_deleted=True
        )
        self._refused()

    def test_refused_with_a_project_guest_who_is_not_internal(self):
        project = ProjectMaster.objects.filter(team=self.team).first()
        ProjectMembers.objects.create(
            team=self.team, project=project, attendee=self._outsider("guest")
        )
        self._refused()

    def test_refused_with_a_chat_shared_with_another_team(self):
        Channel.objects.filter(
            pk=Channel.objects.filter(team=self.team, kind=ChannelKind.GM).first().pk
        ).update(is_external=True)
        self._refused()

    def test_refused_for_a_team_of_the_system(self):
        system = self._outsider("reset_system")
        User.objects.filter(pk=system.pk).update(is_system_user=True)
        TeamMaster.objects.filter(pk=self.team.pk).update(owner=system)
        self._refused()

    def test_refused_with_a_skill_that_is_public(self):
        Skill.objects.create(team=self.team, owner=self.owner, slug="s", visibility="public")
        self._refused()

    def test_refused_when_someone_outside_installed_a_skill(self):
        skill = Skill.objects.create(team=self.team, owner=self.owner, slug="s")
        SkillInstall.objects.create(user=self._outsider("installer"), skill=skill, version_no=1)
        self._refused()

    def test_refused_with_a_chat_member_who_is_not_internal(self):
        channel = Channel.objects.filter(team=self.team, kind=ChannelKind.GM).first()
        ChannelMember.objects.create(channel=channel, user=self._outsider("chatter"))
        self._refused()

    def test_no_audit_row_no_delete(self):
        before = self._counts()
        with mock.patch(
            "origin.management.commands.reset_test_team.record_security_event", return_value=None
        ):
            with self.assertRaises(CommandError):
                self._run("--apply")
        self.assertEqual(self._counts(), before)
