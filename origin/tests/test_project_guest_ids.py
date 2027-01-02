"""`GET /project/profile/` names the project's guests beside its roster (MIP-4315).

A guest holds a `ProjectMembers` row and no team row, so the roster, which is the team's own
people, leaves them out. The web app read "not in the roster" as "not in this project".
"""

from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMembers
from origin.services.external_grants import add_external_participants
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
