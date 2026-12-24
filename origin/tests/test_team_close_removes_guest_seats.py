"""Closing a team also removes its guests' project seats and group chat memberships (MIP-3697).

A guest holds a `ProjectMembers` row and is not on the team. One test per way a team can close,
and one per kind of seat or membership that stays.
"""

from unittest import mock

from django.contrib.auth import get_user_model
from django.utils import timezone

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services.account_deletion import delete_account
from origin.services.chat_note_access import NOTE_TYPE_CHAT
from origin.services.member_roles import GUEST
from origin.services.team_membership import remove_team_member
from origin.services.team_purge import close_team_if_empty, remove_guest_chats
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.note_role import get_effective_role

User = get_user_model()
PUSH = "origin.services.team_purge.push_memberships_removed"
CALLS = "origin.services.huddles.after_access_lost"
BODY = [{"type": "paragraph", "content": [{"type": "text", "text": "hi"}]}]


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


class ClosingTeamEndsGuestChatMembershipsTests(_Base):
    def setUp(self):
        super().setUp()
        self.group = self._chat(self.team, ChannelKind.GM, self.user, self.guest)

    def _chat(self, team, kind, owner, *others):
        chat = Channel.objects.create(team=team, kind=kind, title="Room", owner=owner)
        ChannelMember.objects.create(channel=chat, user=owner, role="owner")
        for user in others:
            ChannelMember.objects.create(channel=chat, user=user)
        return chat

    def _in(self, chat, user=None) -> bool:
        return ChannelMember.objects.filter(
            channel=chat, user=user or self.guest, is_deleted=False
        ).exists()

    def _read(self, chat):
        self.authenticate(self.guest)
        return self.client.get(f"/api/v3/channels/{chat.id}/messages/")

    def _post(self, chat):
        self.authenticate(self.guest)
        return self.client.post(
            f"/api/v3/channels/{chat.id}/messages/",
            {"body": BODY, "body_text": "hi"},
            format="json",
        )

    def test_the_guest_of_a_live_team_can_read_and_post_in_the_group_chat(self):
        remove_team_member(self.team.team_id, self.user2.id)

        self.assertFalse(self._closed())
        self.assertTrue(self._in(self.group))
        self.assertEqual(self._read(self.group).status_code, 200)
        self.assertEqual(self._post(self.group).status_code, 201)

    def test_last_member_removed_ends_the_group_chat_membership(self):
        self._remove_everyone()

        self.assertFalse(self._in(self.group))
        self.assertEqual(self._read(self.group).status_code, 404)
        self.assertEqual(self._post(self.group).status_code, 404)
        self.assertFalse(Message.objects.filter(channel=self.group).exists())

    def test_account_deletion_of_the_last_member_ends_the_group_chat_membership(self):
        remove_team_member(self.team.team_id, self.user2.id)

        delete_account(self.user)

        self.assertTrue(self._closed())
        self.assertFalse(self._in(self.group))
        self.assertEqual(self._read(self.group).status_code, 404)

    def test_account_deletion_of_a_member_who_does_not_own_the_team_ends_it_too(self):
        TeamMaster.objects.filter(pk=self.team.pk).update(owner=None)
        remove_team_member(self.team.team_id, self.user.id)

        delete_account(self.user2)

        self.assertTrue(self._closed())
        self.assertFalse(self._in(self.group))

    def test_a_multi_person_dm_membership_ends_too(self):
        chat = self._chat(self.team, ChannelKind.MDM, self.user, self.user2, self.guest)

        self._remove_everyone()

        self.assertFalse(self._in(chat))
        self.assertEqual(self._read(chat).status_code, 404)

    def test_a_guest_with_no_project_seat_left_is_still_a_guest(self):
        ProjectMembers.objects.filter(attendee=self.guest).delete()

        self._remove_everyone()

        self.assertFalse(self._in(self.group))

    def test_archived_and_deleted_group_chats_are_covered(self):
        archived = self._chat(self.team, ChannelKind.GM, self.user, self.guest)
        Channel.objects.filter(pk=archived.pk).update(archived_at=timezone.now())
        deleted = self._chat(self.team, ChannelKind.GM, self.user, self.guest)
        Channel.objects.filter(pk=deleted.pk).update(is_deleted=True)

        self._remove_everyone()

        self.assertFalse(self._in(archived))
        self.assertFalse(self._in(deleted))

    def test_chats_of_other_teams_stay(self):
        other = TeamMaster.objects.create(
            team_name="Other Team", team_email="other-team@example.com", owner=self.user
        )
        TeamMembers.objects.create(team=other, attendee=self.user)
        elsewhere = self._chat(other, ChannelKind.GM, self.user, self.guest)

        self._remove_everyone()

        self.assertTrue(self._in(elsewhere))
        self.assertEqual(self._read(elsewhere).status_code, 200)

    def test_the_owner_and_system_users_keep_their_membership(self):
        """An owner is on the team with or without a membership row."""
        system = self._user("system")
        User.objects.filter(pk=system.pk).update(is_system_user=True)
        ChannelMember.objects.create(channel=self.group, user=system)
        TeamMembers.objects.filter(team=self.team, attendee=self.user).delete()

        remove_team_member(self.team.team_id, self.user2.id)

        self.assertTrue(self._closed())
        self.assertTrue(self._in(self.group, self.user))
        self.assertTrue(self._in(self.group, system))
        self.assertFalse(self._in(self.group))

    def test_a_group_chat_the_guest_owned_has_no_owner_afterwards(self):
        chat = self._chat(self.team, ChannelKind.GM, self.guest, self.user)

        self._remove_everyone()

        self.assertIsNone(Channel.objects.get(pk=chat.pk).owner_id)
        self.assertEqual(ChannelMember.objects.get(channel=chat, user=self.guest).role, "member")

    def test_a_chat_the_guest_owned_has_no_owner_after_an_account_deletion_closes_the_team(self):
        chat = self._chat(self.team, ChannelKind.MDM, self.guest, self.user)
        remove_team_member(self.team.team_id, self.user2.id)

        delete_account(self.user)

        self.assertTrue(self._closed())
        self.assertIsNone(Channel.objects.get(pk=chat.pk).owner_id)

    def test_the_guests_roles_on_the_chats_notes_end(self):
        note = ChatNoteMaster.objects.create(
            team=self.team,
            owner=self.user,
            chat_type=ChannelKind.GM,
            channel=self.group,
            is_thread=False,
        )
        NotePermissionMaster.objects.create(
            note_type=NOTE_TYPE_CHAT, note_id=note.note_id, user=self.guest, role_id=2
        )

        self._remove_everyone()

        self.assertIsNone(get_effective_role(self.guest.id, NOTE_TYPE_CHAT, note.note_id))

    def test_the_guest_leaves_the_chat_rooms_and_calls(self):
        ProjectMembers.objects.filter(attendee=self.guest).delete()

        with mock.patch(PUSH) as push, mock.patch(CALLS) as calls:
            self._remove_everyone()

        self.assertIn(mock.call([self.guest.id]), calls.call_args_list)
        push.assert_called_once_with(
            [
                {
                    "user_id": self.guest.id,
                    "team_id": self.team.team_id,
                    "scope": "channel",
                    "channels": [(int(ChannelKind.GM), str(self.group.id))],
                }
            ]
        )

    def test_a_second_close_changes_nothing(self):
        self._remove_everyone()
        before = ChannelMember.objects.get(channel=self.group, user=self.guest).ts_updated_at

        with mock.patch(PUSH) as push:
            self.assertFalse(close_team_if_empty(self.team.team_id))
            self.assertEqual(remove_guest_chats(self.team.team_id), 0)

        push.assert_not_called()
        row = ChannelMember.objects.get(channel=self.group, user=self.guest)
        self.assertTrue(row.is_deleted)
        self.assertEqual(row.ts_updated_at, before)
