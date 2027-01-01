"""MIP-4285: who in a team's room may be sent a person's online card.

A team room holds more than the team, so `user/presence/teams/` names the receivers for each
room: the people who are shown the sender there.
"""

from origin.models.note.common_note_models import NoteFolderPermission
from origin.models.project.prj_models import ProjectMembers
from origin.tests.cross_team_fixtures import CrossTeamTestCase
from origin.views.utils.note_folder_role import ROLE_OWNER

PRESENCE_TEAMS = "/api/v2/user/presence/teams/"
TEAM_MEMBERS = "/api/v2/team/getTeamMembers/"


class _Audience(CrossTeamTestCase):
    def _receivers(self, sender, team):
        self.authenticate(sender)
        res = self.client.get(PRESENCE_TEAMS)
        self.assertEqual(res.status_code, 200, res.data)
        # One list for every room, never a room without one.
        self.assertEqual(set(res.data["receivers"]), set(res.data["teamIds"]))
        return set(res.data["receivers"][str(team.team_id)])

    def ids(self, *users):
        return {str(user.id) for user in users}


class ASharedProjectTests(_Audience):
    """Team A's project, shared with team B: a_owner and b_owner are on it."""

    def setUp(self):
        super().setUp()
        self.active_project_grant()
        ProjectMembers.objects.create(project=self.project, attendee=self.a_owner, team=self.team_a)

    def test_a_guests_card_reaches_only_the_hosts_people_on_the_project(self):
        # Not a_editor or a_viewer: members of team A, on nothing with the guest.
        self.assertEqual(
            self._receivers(self.b_owner, self.team_a), self.ids(self.a_owner, self.b_owner)
        )

    def test_a_hosts_card_reaches_only_the_guests_on_the_project(self):
        # Not b_editor or b_viewer.
        self.assertEqual(
            self._receivers(self.a_owner, self.team_b), self.ids(self.a_owner, self.b_owner)
        )

    def test_the_project_stays_on_for_its_own_team(self):
        # Everybody in team A, and the guest on the project with them.
        self.assertEqual(
            self._receivers(self.a_owner, self.team_a),
            self.ids(self.a_owner, self.a_editor, self.a_viewer, self.b_owner),
        )

    def test_a_guest_in_the_room_does_not_hear_a_colleague_they_share_nothing_with(self):
        receivers = self._receivers(self.a_editor, self.team_a)
        self.assertEqual(receivers, self.ids(self.a_owner, self.a_editor, self.a_viewer))

    def test_their_own_team_hears_a_guest_as_before(self):
        self.assertEqual(
            self._receivers(self.b_owner, self.team_b),
            # a_owner is not in team B's room.
            self.ids(self.b_owner, self.b_editor, self.b_viewer),
        )

    def test_an_owner_without_a_member_row_still_hears_the_guest(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.a_owner).delete()
        self.assertIn(str(self.a_owner.id), self._receivers(self.b_owner, self.team_a))


class ASharedChatTests(_Audience):
    def setUp(self):
        super().setUp()
        self.shared_chat()

    def test_both_sides_of_the_chat_hear_each_other_and_nobody_else_does(self):
        self.assertEqual(
            self._receivers(self.b_owner, self.team_a), self.ids(self.a_owner, self.b_owner)
        )
        self.assertEqual(
            self._receivers(self.a_owner, self.team_b), self.ids(self.a_owner, self.b_owner)
        )


class AGuestInvitedToAProjectTests(_Audience):
    """No share between teams: one person invited to one project."""

    def setUp(self):
        super().setUp()
        ProjectMembers.objects.create(
            project=self.project, attendee=self.c_owner, team=self.team_a, member_role="guest"
        )
        ProjectMembers.objects.create(
            project=self.project, attendee=self.a_editor, team=self.team_a
        )

    def test_the_guest_hears_the_people_on_the_project(self):
        self.assertIn(str(self.c_owner.id), self._receivers(self.a_editor, self.team_a))

    def test_the_guest_does_not_hear_the_rest_of_the_team(self):
        self.assertNotIn(str(self.c_owner.id), self._receivers(self.a_viewer, self.team_a))


class TheCardFollowsTheRosterTests(_Audience):
    """For every sender, room and reader: sent to exactly those whose roster shows the sender.

    Team A's project is shared with team B; team C's owner is invited to it directly.
    """

    def setUp(self):
        super().setUp()
        self.active_project_grant()
        for user, role in ((self.a_owner, "editor"), (self.c_owner, "guest")):
            ProjectMembers.objects.create(
                project=self.project, attendee=user, team=self.team_a, member_role=role
            )

    def _shown(self, reader, team):
        """Who the roster of `team` lists for `reader`; nobody when they cannot read it."""
        self.authenticate(reader)
        res = self.client.get(
            TEAM_MEMBERS,
            {
                "team_id": str(team.team_id),
                "team_name": team.team_name,
                "user_id": str(reader.id),
            },
        )
        if res.status_code != 200:
            return None
        return {str(m["userId"]) for m in res.data["data"]["members"]}

    def test_every_sender_room_and_reader(self):
        people = [
            self.a_owner,
            self.a_editor,
            self.a_viewer,
            self.b_owner,
            self.b_editor,
            self.c_owner,
        ]
        for team in (self.team_a, self.team_b):
            shown = {reader: self._shown(reader, team) for reader in people}
            for sender in people:
                self.authenticate(sender)
                res = self.client.get(PRESENCE_TEAMS)
                named = res.data["receivers"].get(str(team.team_id))
                if named is None:
                    continue
                for reader, roster in shown.items():
                    if roster is None or reader == sender:
                        continue
                    with self.subTest(
                        team=team.team_name, sender=sender.username, reader=reader.username
                    ):
                        self.assertEqual(str(reader.id) in named, str(sender.id) in roster)


class ASharedFolderTests(_Audience):
    def test_the_folder_shares_people_hear_each_other_and_nobody_else_does(self):
        # The owner's own row, as `note_folder_manage` writes it.
        NoteFolderPermission.objects.create(
            team=self.team_a, folder=self.folder, user=self.a_owner, role_id=ROLE_OWNER
        )
        self.active_folder_grant()
        self.assertNotIn(str(self.a_viewer.id), self._receivers(self.b_owner, self.team_a))
        self.assertIn(str(self.a_owner.id), self._receivers(self.b_owner, self.team_a))
        self.assertNotIn(str(self.b_viewer.id), self._receivers(self.a_owner, self.team_b))
        self.assertIn(str(self.b_owner.id), self._receivers(self.a_owner, self.team_b))
