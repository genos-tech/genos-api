"""Closing a team also removes its guests' project seats (MIP-3697).

A guest holds a `ProjectMembers` row and is not on the team. One test per way a team can close,
and one per kind of seat that stays.
"""

from unittest import mock

from django.contrib.auth import get_user_model

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services.account_deletion import delete_account
from origin.services.member_roles import GUEST
from origin.services.team_membership import remove_team_member
from origin.services.team_purge import close_team_if_empty
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()
PUSH = "origin.services.team_purge.push_memberships_removed"
CALLS = "origin.services.huddles.after_access_lost"


class _Base(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = self._project(self.team, "Client Work")
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="before", reporter=self.user
        )
        self.guest = self._user("guest")
        self._seat(self.guest, self.project)

    def _user(self, name):
        return User.objects.create_user(username=name, email=f"{name}@example.com", password="pw")

    def _project(self, team, name):
        return ProjectMaster.objects.create(
            team=team, project_name=name, owner=self.user, project_system_user=self.user
        )

    def _seat(self, user, project, role=GUEST):
        return ProjectMembers.objects.create(
            team=project.team, project=project, attendee=user, member_role=role
        )

    def _seated(self, user, project=None) -> bool:
        return ProjectMembers.objects.filter(
            project=project or self.project, attendee=user
        ).exists()

    def _closed(self, team=None) -> bool:
        return TeamMaster.objects.get(pk=(team or self.team).pk).is_deleted

    def _remove_everyone(self):
        remove_team_member(self.team.team_id, self.user2.id)
        remove_team_member(self.team.team_id, self.user.id)

    def _guest_renames_task(self):
        self.authenticate(self.guest)
        response = self.client.put(
            "/api/v2/task/", {"task_id": self.task.task_id, "title": "after"}, format="json"
        )
        self.task.refresh_from_db()
        return response


class ClosingTeamRemovesGuestSeatsTests(_Base):
    def test_the_guest_of_a_live_team_can_change_the_task(self):
        response = self._guest_renames_task()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.task.title, "after")

    def test_last_member_removed_removes_the_guest_seat(self):
        self._remove_everyone()

        self.assertTrue(self._closed())
        self.assertFalse(self._seated(self.guest))
        response = self._guest_renames_task()
        self.assertIn(response.status_code, (403, 404))
        self.assertEqual(self.task.title, "before")

    def test_account_deletion_of_the_owner_removes_the_guest_seat(self):
        remove_team_member(self.team.team_id, self.user2.id)

        delete_account(self.user)

        self.assertTrue(self._closed())
        self.assertFalse(self._seated(self.guest))

    def test_account_deletion_of_the_last_member_removes_the_guest_seat(self):
        """The team's owner is no longer on it, so this close is not the owner's path."""
        TeamMaster.objects.filter(pk=self.team.pk).update(owner=None)
        remove_team_member(self.team.team_id, self.user.id)

        delete_account(self.user2)

        self.assertTrue(self._closed())
        self.assertFalse(self._seated(self.guest))

    def test_a_team_that_still_has_a_member_keeps_the_guest_seat(self):
        remove_team_member(self.team.team_id, self.user2.id)

        self.assertFalse(self._closed())
        self.assertTrue(self._seated(self.guest))
        self.assertEqual(self._guest_renames_task().status_code, 200)

    def test_a_second_close_changes_nothing(self):
        self._remove_everyone()

        with mock.patch(PUSH) as push:
            self.assertFalse(close_team_if_empty(self.team.team_id))
        push.assert_not_called()
        self.assertTrue(self._closed())
        self.assertFalse(self._seated(self.guest))

    def test_a_person_who_left_and_came_back_as_a_guest_is_a_guest(self):
        returned = self._user("returned")
        TeamMembers.objects.create(team=self.team, attendee=returned, is_deleted=True)
        self._seat(returned, self.project)

        self._remove_everyone()

        self.assertFalse(self._seated(returned))

    def test_the_owner_keeps_their_seat(self):
        """An owner is on the team with or without a membership row."""
        self._seat(self.user, self.project, role="editor")
        TeamMembers.objects.filter(team=self.team, attendee=self.user).delete()

        remove_team_member(self.team.team_id, self.user2.id)

        self.assertTrue(self._closed())
        self.assertTrue(self._seated(self.user))
        self.assertFalse(self._seated(self.guest))

    def test_seats_in_other_teams_stay(self):
        other = TeamMaster.objects.create(
            team_name="Other Team", team_email="other-team@example.com", owner=self.user
        )
        TeamMembers.objects.create(team=other, attendee=self.user)
        elsewhere = self._project(other, "Elsewhere")
        self._seat(self.guest, elsewhere)

        self._remove_everyone()

        self.assertFalse(self._seated(self.guest))
        self.assertTrue(self._seated(self.guest, elsewhere))

    def test_the_guest_leaves_the_project_chat_its_rooms_and_its_calls(self):
        chat = Channel.objects.get(project=self.project, kind=ChannelKind.PM)
        membership = ChannelMember.objects.filter(channel=chat, user=self.guest, is_deleted=False)
        self.assertTrue(membership.exists())

        with mock.patch(PUSH) as push, mock.patch(CALLS) as calls:
            self._remove_everyone()

        self.assertFalse(membership.exists())
        self.assertIn(mock.call([self.guest.id]), calls.call_args_list)
        push.assert_called_once_with(
            [
                {
                    "user_id": self.guest.id,
                    "team_id": self.team.team_id,
                    "scope": "project",
                    "project_ids": [self.project.project_id],
                    "channels": [(int(ChannelKind.PM), str(chat.id))],
                }
            ]
        )
