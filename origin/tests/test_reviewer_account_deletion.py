"""Deleting an account that owns a demo workspace (MIP-4162).

App stores require that the account handed to their reviewers can be deleted
inside the app. That account (`create_reviewer_account`) owns a demo team with
four seeded sample teammates, which nobody can sign in to: they must not count
as people who still need the team. Anybody else still does.
"""

from __future__ import annotations

from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from rest_framework.test import APIClient

from origin.models.chat.unified_models import Message
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.task.task_models import TaskMaster
from origin.services.account_deletion import (
    OwnershipTransferRequired,
    blocking_owned_teams,
    delete_account,
)
from origin.services.demo_seeder import create_demo_environment
from origin.services.team_purge import pending_purge_team_ids, purge_team

User = get_user_model()

EMAIL = "reviewer@example.com"
ACCOUNT = "/api/v2/user/account/"


def _reviewer():
    call_command(
        "create_reviewer_account",
        "--email",
        EMAIL,
        "--apply",
        "--yes",
        stdout=StringIO(),
        stderr=StringIO(),
    )
    user = User.objects.with_email(EMAIL).get()
    return user, TeamMaster.objects.get(owner=user)


def _person(name, **extra):
    return User.objects.create_user(
        email=f"{name}@example.com", username=name, password="pw-not-used-123", **extra
    )


def _sample_ids(team):
    return list(
        TeamMembers.objects.filter(team=team, attendee__is_demo=True).values_list(
            "attendee_id", flat=True
        )
    )


class ReviewerAccountDeletionTests(TestCase):
    def test_the_reviewer_account_can_be_deleted(self):
        user, team = _reviewer()
        self.assertEqual(len(_sample_ids(team)), 4)
        self.assertEqual(blocking_owned_teams(user), [])

        with self.captureOnCommitCallbacks(execute=True):
            delete_account(user)

        user.refresh_from_db()
        self.assertTrue(user.is_deleted)

    def test_its_demo_team_and_sample_teammates_go_with_it(self):
        user, team = _reviewer()
        sample_ids = _sample_ids(team)

        with self.captureOnCommitCallbacks(execute=True):
            delete_account(user)

        team.refresh_from_db()
        self.assertTrue(team.is_deleted)
        # Handed to the closed-team purge, which skips demo teams.
        self.assertIn(team.team_id, pending_purge_team_ids())
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(purge_team(team.team_id).purged)
        self.assertFalse(TeamMaster.objects.filter(team_id=team.team_id).exists())
        self.assertFalse(TaskMaster.objects.filter(team=team.team_id).exists())
        self.assertFalse(Message.objects.filter(sender_id__in=sample_ids).exists())
        self.assertFalse(User.objects.filter(id__in=sample_ids).exists())
        # The reviewer's own row stays anonymised, as every deleted account does.
        self.assertTrue(User.objects.filter(id=user.id, is_deleted=True).exists())

    def test_a_demo_team_with_a_real_member_is_refused(self):
        user, team = _reviewer()
        TeamMembers.objects.create(team=team, attendee=_person("colleague"))

        self.assertEqual([t.team_id for t in blocking_owned_teams(user)], [team.team_id])
        with self.assertRaises(OwnershipTransferRequired):
            delete_account(user)
        team.refresh_from_db()
        self.assertTrue(team.is_demo)
        self.assertFalse(team.is_deleted)
        self.assertEqual(TeamMembers.objects.filter(team=team, is_deleted=False).count(), 6)

    def test_a_demo_visitor_who_joined_is_not_a_sample_teammate(self):
        """A visitor is `is_demo` too, but owns a workspace and signs in."""
        user, team = _reviewer()
        visitor = _person("visitor", is_demo=True)
        create_demo_environment(visitor)
        TeamMembers.objects.create(team=team, attendee=visitor)

        with self.assertRaises(OwnershipTransferRequired):
            delete_account(user)

    def test_a_demo_account_in_an_ordinary_team_still_counts(self):
        owner = _person("owner")
        team = TeamMaster.objects.create(
            team_name="ordinary", team_email="t@example.com", owner=owner
        )
        TeamMembers.objects.create(team=team, attendee=owner)
        TeamMembers.objects.create(team=team, attendee=_person("sample", is_demo=True))

        with self.assertRaises(OwnershipTransferRequired):
            delete_account(owner)

    def test_the_delete_account_screen_works_for_the_reviewer(self):
        user, _ = _reviewer()
        user.set_password("review-pw-4162")
        user.save(update_fields=["password"])
        client = APIClient()
        client.force_authenticate(user)

        self.assertTrue(client.get(ACCOUNT).data["can_delete"])
        with self.captureOnCommitCallbacks(execute=True):
            response = client.delete(
                ACCOUNT, {"confirm": "DELETE", "password": "review-pw-4162"}, format="json"
            )
        self.assertEqual(response.status_code, 200, response.data)
