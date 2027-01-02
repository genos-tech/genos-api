"""`GET /project/profile/` names the project's guests beside its roster (MIP-4315) and lists
them for the project panel (MIP-4320).

A guest holds a `ProjectMembers` row and no team row, so the roster, which is the team's own
people, leaves them out. The web app read "not in the roster" as "not in this project".
"""

from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMembers
from origin.services.external_grants import add_external_participants, participant_ids
from origin.services.member_roles import EDITOR, GUEST, VIEWER
from origin.tests.cross_team_fixtures import CrossTeamTestCase


class ProjectGuestIdsTests(CrossTeamTestCase):
    def _profile(self, team, user):
        self.authenticate(user)
        res = self.client.get(
            f"/api/v2/project/profile/?team_id={team.team_id}&project_id={self.project.project_id}"
        )
        self.assertEqual(res.status_code, 200)
        guests = {str(user_id) for user_id in res.data["projectGuestIds"]}
        return guests, {str(m["userId"]) for m in res.data["projectMembers"]}

    def _admit(self, *users):
        grant = self.active_project_grant()
        add_external_participants(grant, [u.id for u in users], self.b_editor)
        return grant

    def test_an_admitted_person_is_named_to_both_teams(self):
        self._admit(self.b_viewer)
        for team, reader in ((self.team_a, self.a_owner), (self.team_b, self.b_viewer)):
            with self.subTest(team=team.team_name):
                guests, roster = self._profile(team, reader)
                # Accepting the share lets the accepting manager in too, so others may be named.
                self.assertIn(str(self.b_viewer.id), guests)
                self.assertNotIn(str(self.b_viewer.id), roster)

    def test_somebody_who_was_not_admitted_is_named_nowhere(self):
        self._admit(self.b_viewer)
        guests, roster = self._profile(self.team_a, self.a_owner)
        self.assertNotIn(str(self.b_editor.id), guests | roster)

    def test_a_row_left_behind_by_a_former_member_is_not_a_guest(self):
        ProjectMembers.objects.get_or_create(
            team=self.team_a, project=self.project, attendee=self.a_viewer
        )
        TeamMembers.objects.filter(team=self.team_a, attendee=self.a_viewer).update(is_deleted=True)
        guests, roster = self._profile(self.team_a, self.a_owner)
        self.assertNotIn(str(self.a_viewer.id), guests | roster)

    def test_the_panel_rows_carry_the_person_and_the_guest_role(self):
        self.b_viewer.about_me = "Only for my own team"
        self.b_viewer.save()
        self._admit(self.b_viewer)
        ProjectMembers.objects.get_or_create(
            team=self.team_a, project=self.project, attendee=self.a_owner
        )
        self.authenticate(self.a_owner)
        res = self.client.get(
            f"/api/v2/project/profile/?team_id={self.team_a.team_id}"
            f"&project_id={self.project.project_id}"
        )
        rows = {str(row["userId"]): row for row in res.data["projectGuests"]}
        self.assertEqual({str(i) for i in res.data["projectGuestIds"]}, set(rows))
        row = rows[str(self.b_viewer.id)]
        self.assertEqual(row["memberRole"], GUEST)
        self.assertEqual(row["userName"], self.b_viewer.username)
        self.assertEqual(row["userEmail"], self.b_viewer.email)
        self.assertEqual(set(row), set(res.data["projectMembers"][0]))
        self.assertEqual(row["aboutMe"], "")

    def _set_role(self, user, role):
        self.authenticate(self.a_owner)
        return self.client.put(
            "/api/v2/project/member-role/",
            {"project_id": self.project.project_id, "user_id": str(user.id), "member_role": role},
            format="json",
        )

    def _role(self, user):
        return ProjectMembers.objects.get(project=self.project, attendee=user).member_role

    def test_a_guest_stays_guest(self):
        self._admit(self.b_viewer)
        for role in (EDITOR, VIEWER):
            with self.subTest(role=role):
                res = self._set_role(self.b_viewer, role)
                self.assertEqual(res.status_code, 400)
                self.assertEqual(self._role(self.b_viewer), GUEST)

    def test_a_guest_who_joined_the_team_can_be_given_a_role(self):
        self._admit(self.b_viewer)
        TeamMembers.objects.create(team=self.team_a, attendee=self.b_viewer)
        self.assertEqual(self._set_role(self.b_viewer, EDITOR).status_code, 200)
        self.assertEqual(self._role(self.b_viewer), EDITOR)

    def test_removing_an_admitted_person_from_the_project_ends_their_part_in_the_share(self):
        grant = self._admit(self.b_viewer)
        self.authenticate(self.a_owner)
        res = self.client.post(
            "/api/v2/project/member/remove/",
            {"project_id": self.project.project_id, "user_id": str(self.b_viewer.id)},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertNotIn(str(self.b_viewer.id), participant_ids(grant))
        guests, _ = self._profile(self.team_a, self.a_owner)
        self.assertNotIn(str(self.b_viewer.id), guests)
