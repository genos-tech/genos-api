"""A project owner who leaves the team stops owning its projects (MIP-2829).

Before: removal kept `ProjectMaster.owner`, which the project guards honour with no membership row,
so a removed owner could invite themselves back as the project's guest (reproduced: invite 200,
accept 200, a `ProjectMembers` row again). Now:

* the invite route's guest branch requires the inviter to be a member of the team;
* on removal or leave, the person's projects of that team pass to the team owner, who gets a seat;
* `hand_over_departed_owners` applies the same rules to owners who left before.
"""

from __future__ import annotations

from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command

from origin.models.common.invite_models import TeamInvite
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import departed_owners
from origin.services.member_roles import EDITOR, OWNER, resolve_project_role
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.scope_guards import is_project_member

User = get_user_model()

INVITE_URL = "/api/v2/team/invite/"
REMOVE_TEAM = "/api/v2/team/member/remove/"
LEAVE_TEAM = "/api/v2/team/leave/"


class Base(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        # user2 (a plain member) owns a project of the team; self.user owns the team.
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="B's project", owner=self.user2
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)

    def _invite_self_as_guest(self, user, project=None):
        self.authenticate(user)
        return self.client.post(
            INVITE_URL,
            {
                "team_id": str(self.team.team_id),
                "emails": [user.email],
                "project_id": (project or self.project).project_id,
            },
            format="json",
        )

    def _remove(self, user):
        self.authenticate(self.user)
        return self.client.post(
            REMOVE_TEAM,
            {"team_id": str(self.team.team_id), "user_id": str(user.id)},
            format="json",
        )

    def _leave_row_only(self, user):
        """A departure written before this fix: the rows go (as `drop_in_team_access` deletes
        them), the owner FKs stay."""
        from origin.models.chat.unified_models import ChannelMember
        from origin.models.note.common_note_models import NoteFolderPermission

        TeamMembers.objects.filter(team=self.team, attendee=user).update(is_deleted=True)
        ProjectMembers.objects.filter(project__team=self.team, attendee=user).delete()
        ChannelMember.objects.filter(channel__team=self.team, user=user).update(is_deleted=True)
        NoteFolderPermission.objects.filter(team=self.team, user=user).delete()


class InviteGuardTests(Base):
    def test_a_departed_owner_cannot_invite_themselves_back_as_guest(self):
        self._leave_row_only(self.user2)

        res = self._invite_self_as_guest(self.user2)

        self.assertEqual(res.status_code, 404, res.data)
        self.assertFalse(TeamInvite.objects.filter(team=self.team).exists())

    def test_a_current_member_who_owns_the_project_can_still_invite_a_guest(self):
        self.authenticate(self.user2)
        res = self.client.post(
            INVITE_URL,
            {
                "team_id": str(self.team.team_id),
                "emails": ["contractor@agency.example"],
                "project_id": self.project.project_id,
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(TeamInvite.objects.filter(team=self.team).count(), 1)

    def test_a_current_project_editor_can_still_invite_a_guest(self):
        editor = User.objects.create_user(username="ed", email="ed@example.com", password="pw")
        TeamMembers.objects.create(team=self.team, attendee=editor)
        ProjectMembers.objects.create(
            team=self.team, project=self.project, attendee=editor, member_role=EDITOR
        )
        self.authenticate(editor)
        res = self.client.post(
            INVITE_URL,
            {
                "team_id": str(self.team.team_id),
                "emails": ["contractor@agency.example"],
                "project_id": self.project.project_id,
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)

    def test_a_guest_still_cannot_invite(self):
        guest = User.objects.create_user(username="g", email="g@agency.example", password="pw")
        ProjectMembers.objects.create(
            team=self.team, project=self.project, attendee=guest, member_role="guest"
        )
        res = self._invite_self_as_guest(guest)
        self.assertEqual(res.status_code, 403, res.data)


class OwnerFkAloneTests(Base):
    """An owner who left before the hand-over shipped (FK kept) is refused by the guards
    themselves, without the backfill."""

    def test_a_departed_owner_is_not_a_project_member_and_not_its_owner(self):
        self._leave_row_only(self.user2)
        self.assertFalse(is_project_member(self.project.project_id, self.user2.id))
        self.assertNotEqual(resolve_project_role(self.project, self.user2.id), OWNER)

    def test_a_current_owner_without_a_seat_is_still_the_owner(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.user2).delete()
        self.assertTrue(is_project_member(self.project.project_id, self.user2.id))
        self.assertEqual(resolve_project_role(self.project, self.user2.id), OWNER)

    def test_a_guest_the_project_was_handed_to_keeps_it(self):
        guest = User.objects.create_user(username="g", email="g@agency.example", password="pw")
        ProjectMembers.objects.create(
            team=self.team, project=self.project, attendee=guest, member_role="guest"
        )
        self.project.owner = guest
        self.project.save(update_fields=["owner"])
        self.assertTrue(is_project_member(self.project.project_id, guest.id))
        self.assertEqual(resolve_project_role(self.project, guest.id), OWNER)
        self.assertEqual(departed_owners.pending().projects, 0)

    def test_a_departed_group_owner_does_not_act_as_owner(self):
        from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
        from origin.services.deleted_account_channel_owners import acts_as_owner

        gm = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="G", owner=self.user2
        )
        ChannelMember.objects.create(channel=gm, user=self.user2, role="owner")
        self.assertTrue(acts_as_owner(gm, self.user2.id))
        self._leave_row_only(self.user2)
        ChannelMember.objects.filter(user=self.user2).update(is_deleted=True)
        self.assertFalse(acts_as_owner(gm, self.user2.id))


class HandOverOnDepartureTests(Base):
    def _assert_handed_to_team_owner(self, project):
        project.refresh_from_db()
        self.assertEqual(project.owner_id, self.user.id)
        self.assertTrue(ProjectMembers.objects.filter(project=project, attendee=self.user).exists())
        self.assertFalse(is_project_member(project.project_id, self.user2.id))
        self.assertNotEqual(resolve_project_role(project, self.user2.id), OWNER)
        self.assertEqual(resolve_project_role(project, self.user.id), OWNER)

    def test_removal_hands_the_project_to_the_team_owner(self):
        res = self._remove(self.user2)
        self.assertEqual(res.status_code, 200, res.data)

        self._assert_handed_to_team_owner(self.project)
        event = SecurityEvent.objects.get(
            action=SecurityAction.OWNER_TRANSFERRED, target_id=str(self.project.project_id)
        )
        self.assertEqual(event.metadata["from_user_id"], str(self.user2.id))
        self.assertEqual(event.metadata["to_user_id"], str(self.user.id))

    def test_the_reproduction_is_closed_end_to_end(self):
        self._remove(self.user2)
        res = self._invite_self_as_guest(self.user2)
        self.assertEqual(res.status_code, 404, res.data)
        self.assertFalse(
            ProjectMembers.objects.filter(project=self.project, attendee=self.user2).exists()
        )

    def test_leaving_hands_the_project_over_too(self):
        self.authenticate(self.user2)
        res = self.client.post(
            LEAVE_TEAM,
            {"team_id": str(self.team.team_id), "attendee_id": str(self.user2.id)},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self._assert_handed_to_team_owner(self.project)

    def test_a_team_owner_already_on_the_project_gets_no_second_seat(self):
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self._remove(self.user2)
        self.assertEqual(
            ProjectMembers.objects.filter(project=self.project, attendee=self.user).count(), 1
        )

    def test_a_soft_deleted_project_is_handed_over_too(self):
        self.project.is_deleted = True
        self.project.save(update_fields=["is_deleted"])
        self._remove(self.user2)
        self.project.refresh_from_db()
        self.assertEqual(self.project.owner_id, self.user.id)

    def test_projects_of_another_team_are_untouched(self):
        other_team = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.user2
        )
        TeamMembers.objects.create(team=other_team, attendee=self.user2)
        elsewhere = ProjectMaster.objects.create(
            team=other_team, project_name="Elsewhere", owner=self.user2
        )
        self._remove(self.user2)
        elsewhere.refresh_from_db()
        self.assertEqual(elsewhere.owner_id, self.user2.id)

    def test_other_members_projects_are_untouched(self):
        third = User.objects.create_user(username="c", email="c@example.com", password="pw")
        TeamMembers.objects.create(team=self.team, attendee=third)
        theirs = ProjectMaster.objects.create(team=self.team, project_name="C", owner=third)
        self._remove(self.user2)
        theirs.refresh_from_db()
        self.assertEqual(theirs.owner_id, third.id)

    def test_no_live_team_owner_leaves_the_project_as_is(self):
        self.user.is_deleted = True
        self.user.save(update_fields=["is_deleted"])
        counts = departed_owners.hand_over_owned_projects(self.team.team_id, self.user2.id)
        self.assertEqual((counts.projects, counts.transferred, counts.left), (1, 0, 1))
        self.project.refresh_from_db()
        self.assertEqual(self.project.owner_id, self.user2.id)


class BackfillTests(Base):
    def test_dry_run_counts_and_writes_nothing(self):
        self._leave_row_only(self.user2)
        # A current member's project and the team owner's own project are not counted.
        ProjectMaster.objects.create(team=self.team, project_name="Mine", owner=self.user)
        out = StringIO()
        call_command("hand_over_departed_owners", stdout=out)
        self.assertIn(
            "would hand over 1 project(s) held by 1 departed owner(s), 0 Team Notes folder(s) and 0 group chat(s)",
            out.getvalue(),
        )
        self.project.refresh_from_db()
        self.assertEqual(self.project.owner_id, self.user2.id)

    def test_apply_hands_them_over(self):
        self._leave_row_only(self.user2)
        out = StringIO()
        call_command("hand_over_departed_owners", "--apply", stdout=out)
        self.assertIn("handed 1 project(s) to the team owner", out.getvalue())
        self.project.refresh_from_db()
        self.assertEqual(self.project.owner_id, self.user.id)
        # Idempotent.
        self.assertEqual(departed_owners.pending(), departed_owners.BackfillCounts())

    def test_a_team_owner_without_a_member_row_is_not_departed(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user).delete()
        ProjectMaster.objects.create(team=self.team, project_name="Mine", owner=self.user)
        self.assertEqual(departed_owners.pending().projects, 0)


# ── the same hole through other owner FKs (audit for MIP-2829) ─────────────────────────────


class _NotesAndChats(Base):
    def setUp(self):
        super().setUp()
        from origin.models.note.common_note_models import NoteFolderPermission
        from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
        from origin.views.utils.note_role import ROLE_OWNER

        self.mate = User.objects.create_user(username="mate", email="m@example.com", password="pw")
        TeamMembers.objects.create(team=self.team, attendee=self.mate)
        # user2 created a PRIVATE team folder; a teammate filed a note in it.
        self.folder = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.user2,
            name="B's folder",
            scope=PersonalNoteFolder.SCOPE_TEAM,
            visibility=PersonalNoteFolder.VISIBILITY_PRIVATE,
        )
        NoteFolderPermission.objects.create(
            team=self.team, folder=self.folder, user=self.user2, role_id=ROLE_OWNER
        )
        self.mates_note = PersonalNoteMaster.objects.create(
            team=self.team,
            owner=self.mate,
            title="Mate's",
            body=[],
            folder_id=self.folder.folder_id,
        )
        self.b_note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user2, title="B's", body=[], folder_id=self.folder.folder_id
        )


class FolderCreatorTests(_NotesAndChats):
    def test_a_departed_creator_has_no_role_on_the_folder_or_its_notes(self):
        from origin.views.utils.note_folder_role import get_folder_role
        from origin.views.utils.note_role import get_effective_role

        self._leave_row_only(self.user2)
        from origin.models.note.common_note_models import NoteFolderPermission

        NoteFolderPermission.objects.filter(user=self.user2).delete()  # what departure deletes

        self.assertIsNone(get_folder_role(self.user2.id, self.folder.folder_id, self.team.team_id))
        self.assertIsNone(get_effective_role(self.user2.id, 1, self.mates_note.note_id))

    def test_a_member_creator_without_a_grant_row_keeps_owner(self):
        from origin.models.note.common_note_models import NoteFolderPermission
        from origin.views.utils.note_folder_role import get_folder_role
        from origin.views.utils.note_role import ROLE_OWNER

        NoteFolderPermission.objects.filter(user=self.user2).delete()
        self.assertEqual(
            get_folder_role(self.user2.id, self.folder.folder_id, self.team.team_id), ROLE_OWNER
        )

    def test_removal_hands_the_folder_to_the_team_owner(self):
        from origin.models.note.personal_note_models import PersonalNoteFolder
        from origin.views.utils.note_folder_role import get_folder_role
        from origin.views.utils.note_role import ROLE_OWNER

        self._remove(self.user2)
        self.assertEqual(PersonalNoteFolder.objects.get(pk=self.folder.pk).owner_id, self.user.id)
        self.assertEqual(
            get_folder_role(self.user.id, self.folder.folder_id, self.team.team_id), ROLE_OWNER
        )
        self.assertIsNone(get_folder_role(self.user2.id, self.folder.folder_id, self.team.team_id))
        event = SecurityEvent.objects.get(
            action=SecurityAction.OWNER_TRANSFERRED, target_id=str(self.folder.folder_id)
        )
        self.assertEqual(event.metadata["via"], "member_left_team")

    def test_a_guest_creator_with_an_owner_grant_is_not_departed(self):
        from origin.models.note.common_note_models import NoteFolderPermission
        from origin.models.note.personal_note_models import PersonalNoteFolder
        from origin.views.utils.note_role import ROLE_OWNER

        guest = User.objects.create_user(username="g", email="g@agency.example", password="pw")
        sub = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=guest,
            name="Guest's",
            scope=PersonalNoteFolder.SCOPE_TEAM,
            parent_folder_id=self.folder.folder_id,
        )
        NoteFolderPermission.objects.create(
            team=self.team, folder=sub, user=guest, role_id=ROLE_OWNER
        )
        self.assertEqual(departed_owners.pending().folders, 0)

    def test_a_departed_creator_leaves_the_search_acl(self):
        from origin.views.utils.note_folder_role import (
            folder_ancestor_grant_user_ids,
            load_team_folder_index,
        )

        self._leave_row_only(self.user2)
        from origin.models.note.common_note_models import NoteFolderPermission

        NoteFolderPermission.objects.filter(user=self.user2).delete()
        ids = folder_ancestor_grant_user_ids(
            self.folder.folder_id, load_team_folder_index(self.team.team_id)
        )
        self.assertNotIn(str(self.user2.id), ids)

    def test_backfill_hands_over_a_departed_creators_folder(self):
        from origin.models.note.personal_note_models import PersonalNoteFolder

        self._leave_row_only(self.user2)
        self.assertEqual(departed_owners.pending().folders, 1)
        departed_owners.prune(apply=True)
        self.assertEqual(PersonalNoteFolder.objects.get(pk=self.folder.pk).owner_id, self.user.id)


class NoteAuthorTests(_NotesAndChats):
    def test_a_departed_author_no_longer_receives_or_approves_note_access(self):
        from origin.models.note.common_note_models import NotePermissionMaster
        from origin.views.common.inbox_views import _note_and_owner

        NotePermissionMaster.objects.filter(note_id=self.b_note.note_id, note_type=1).delete()
        _, owner = _note_and_owner(1, self.b_note.note_id)
        self.assertEqual(owner, self.user2.id)  # a member: the author answers
        self._leave_row_only(self.user2)
        _, owner = _note_and_owner(1, self.b_note.note_id)
        self.assertIsNone(owner)

    def test_a_departed_author_cannot_pull_their_note_out_of_the_team_space(self):
        from origin.views.utils.personal_note_move import (
            NoteMoveRefused,
            authorize_personal_note_move,
        )

        self._leave_row_only(self.user2)
        with self.assertRaises(NoteMoveRefused):
            authorize_personal_note_move(
                user_id=self.user2.id,
                team_id=self.team.team_id,
                note=self.b_note,
                target_folder_id=None,
            )

    def test_a_member_author_can_still_move_their_note_out(self):
        from origin.views.utils.personal_note_move import authorize_personal_note_move

        plan = authorize_personal_note_move(
            user_id=self.user2.id,
            team_id=self.team.team_id,
            note=self.b_note,
            target_folder_id=None,
        )
        self.assertTrue(plan.leaves_team_space)


class GroupOwnerTests(Base):
    def setUp(self):
        super().setUp()
        from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember

        self.mate = User.objects.create_user(username="mate", email="m@example.com", password="pw")
        TeamMembers.objects.create(team=self.team, attendee=self.mate)
        self.gm = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Crew", is_private=True, owner=self.user2
        )
        ChannelMember.objects.create(channel=self.gm, user=self.user2, role="owner")
        ChannelMember.objects.create(channel=self.gm, user=self.mate, role="member")
        self.requester = User.objects.create_user(
            username="req", email="req@example.com", password="pw"
        )
        TeamMembers.objects.create(team=self.team, attendee=self.requester)

    def _approve_as(self, user):
        from origin.models.common.inbox_models import InboxItems

        item = InboxItems.objects.create(
            team=self.team,
            sender=self.requester,
            receiver=self.user2,
            item_type=3,
            item_optionals={"gm_id": str(self.gm.id), "gm_name": self.gm.title},
            request_status="pending",
        )
        self.authenticate(user)
        return self.client.post(
            "/api/v2/gm/join/fromInbox/", {"item_id": item.item_id}, format="json"
        )

    def test_removal_hands_the_group_to_a_remaining_member(self):
        from origin.models.chat.unified_models import Channel

        self._remove(self.user2)
        self.assertEqual(Channel.objects.get(pk=self.gm.pk).owner_id, self.mate.id)

    def test_a_departed_owner_cannot_approve_a_join_request(self):
        from origin.models.chat.unified_models import ChannelMember

        self._leave_row_only(self.user2)
        ChannelMember.objects.filter(user=self.user2).update(is_deleted=True)
        res = self._approve_as(self.user2)
        self.assertEqual(res.status_code, 404, res.data)
        self.assertFalse(
            ChannelMember.objects.filter(channel=self.gm, user=self.requester).exists()
        )

    def test_backfill_hands_over_a_departed_owners_group(self):
        from origin.models.chat.unified_models import Channel

        self._leave_row_only(self.user2)
        self.assertEqual(departed_owners.pending().groups, 1)
        departed_owners.prune(apply=True)
        self.assertEqual(Channel.objects.get(pk=self.gm.pk).owner_id, self.mate.id)
