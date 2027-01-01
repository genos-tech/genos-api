"""Deleting an account that is alone in a team with a project (MIP-4169).

A project gets a system account, which joins the team as a member. Nobody can sign
in to it, so it must not count as a person who still needs the team.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster
from origin.services.account_deletion import blocking_owned_teams, delete_account
from origin.services.project_manage import create_project
from origin.services.team_purge import pending_purge_team_ids, purge_team
from origin.tests.test_reviewer_account_deletion import _reviewer

User = get_user_model()

ACCOUNT = "/api/v2/user/account/"
PASSWORD = "pw-not-used-123"


def _person(name):
    return User.objects.create_user(email=f"{name}@example.com", username=name, password=PASSWORD)


def _team(owner):
    team = TeamMaster.objects.create(team_name="Solo", owner=owner)
    TeamMembers.objects.create(team=team, attendee=owner)
    return team


class SystemAccountDeletionTests(TestCase):
    def setUp(self):
        self.user = _person("alone")
        self.team = _team(self.user)
        self.project = create_project(team=self.team, owner=self.user, name="Launch plan")
        self.system_user_id = self.project.project_system_user_id
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _delete(self):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.delete(
                ACCOUNT, {"confirm": "DELETE", "password": PASSWORD}, format="json"
            )

    def test_the_project_has_its_system_account_in_the_team(self):
        self.assertTrue(
            TeamMembers.objects.filter(
                team=self.team, attendee_id=self.system_user_id, is_deleted=False
            ).exists()
        )

    def test_the_status_names_no_team_to_hand_over(self):
        res = self.client.get(ACCOUNT)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["can_delete"])
        self.assertEqual(res.data["blocking_teams"], [])

    def test_the_account_and_the_team_are_deleted(self):
        self.assertEqual(self._delete().status_code, 200)

        self.user.refresh_from_db()
        self.assertTrue(self.user.is_deleted)
        self.assertFalse(self.user.is_active)
        self.team.refresh_from_db()
        self.assertTrue(self.team.is_deleted)

        self.assertIn(self.team.team_id, pending_purge_team_ids())
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(purge_team(self.team.team_id).purged)
        self.assertFalse(TeamMaster.objects.filter(team_id=self.team.team_id).exists())
        self.assertFalse(ProjectMaster.objects.filter(project_id=self.project.project_id).exists())
        self.assertFalse(User.objects.filter(id=self.system_user_id).exists())

    def test_another_person_still_blocks(self):
        TeamMembers.objects.create(team=self.team, attendee=_person("colleague"))

        self.assertEqual(blocking_owned_teams(self.user), [self.team])
        self.assertEqual(self._delete().status_code, 409)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_deleted)


class ReviewerWithAProjectTests(TestCase):
    def test_the_reviewer_account_can_be_deleted_after_making_a_project(self):
        user, team = _reviewer()
        project = create_project(team=team, owner=user, name="Review project")
        system_user_id = project.project_system_user_id
        self.assertEqual(blocking_owned_teams(user), [])

        client = APIClient()
        client.force_authenticate(user)
        self.assertEqual(client.get(ACCOUNT).data["blocking_teams"], [])
        with self.captureOnCommitCallbacks(execute=True):
            delete_account(user)

        user.refresh_from_db()
        self.assertTrue(user.is_deleted)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(purge_team(team.team_id).purged)
        self.assertFalse(User.objects.filter(id=system_user_id).exists())
