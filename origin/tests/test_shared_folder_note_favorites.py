"""Notes in a folder another team shared, starred or opened from the team it is shared with.

The star and the open are filed under the team that owns the folder, and belong in the sidebar of
the team they were made in (MIP-4022).
"""

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.common.team_models import ShareStatus, TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.favorite_note_models import NoteFavoriteMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.views.utils.note_role import ROLE_OWNER
from origin.views.utils.scope_guards import shared_task_notes_q, team_note_rows

from .cross_team_fixtures import CrossTeamTestCase

STAR = "/api/v2/note/favorite/"
STARRED = "/api/v2/note/favorite/meta/"
OPEN = "/api/v2/note/recent/"
OPENED = "/api/v2/note/recent/meta/"


class SharedFolderNotesTests(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        self.grant = self.active_folder_grant()
        self.inner = self._folder("Inner", parent_folder_id=self.folder.folder_id)
        self.note = self._note("Plan", self.folder)
        self.deep = self._note("Deep", self.inner)
        # A sub-note has no folder of its own.
        self.child = self._note("Page", None, parent_note_id=self.note.note_id)
        # A team folder of the host that nobody shared.
        self.apart = self._note(
            "Apart", self._folder("Apart", visibility=PersonalNoteFolder.VISIBILITY_PUBLIC)
        )

    def _folder(self, name, **fields):
        return PersonalNoteFolder.objects.create(
            team=self.team_a,
            owner=self.a_owner,
            name=name,
            scope=PersonalNoteFolder.SCOPE_TEAM,
            **fields,
        )

    def _note(self, title, folder, **fields):
        return PersonalNoteMaster.objects.create(
            team=self.team_a,
            owner=self.a_owner,
            title=title,
            folder_id=folder and folder.folder_id,
            **fields,
        )

    def _names(self, note, user, team):
        return {
            "team_id": str(team.team_id),
            "user_id": str(user.id),
            "note_id": note.note_id,
            "note_type": 1,
        }

    def write(self, url, *notes, user=None, team=None):
        user, team = user or self.b_owner, team or self.team_b
        self.authenticate(user)
        for note in notes:
            response = self.client.post(url, self._names(note, user, team), format="json")
            self.assertIn(response.status_code, (200, 201), response.content)

    def shown(self, url, user=None, team=None):
        user, team = user or self.b_owner, team or self.team_b
        self.authenticate(user)
        response = self.client.get(url, {"team_id": str(team.team_id), "user_id": str(user.id)})
        self.assertEqual(response.status_code, 200, response.content)
        return sorted(row["title"] for row in response.json()["personalNotes"])

    def test_a_star_shows_where_it_was_made_and_goes_with_the_next_press(self):
        self.write(STAR, self.note, self.deep, self.child)
        self.assertEqual(self.shown(STARRED), ["Deep", "Page", "Plan"])
        asked = self._names(self.note, self.b_owner, self.team_b)
        self.assertTrue(self.client.get(f"{STAR}check/", asked).data["isFavorited"])
        response = self.client.delete(f"{STAR}?{'&'.join(f'{k}={v}' for k, v in asked.items())}")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.shown(STARRED), ["Deep", "Page"])

    def test_an_opened_note_shows_too(self):
        self.write(OPEN, self.note, self.deep, self.child)
        self.assertEqual(self.shown(OPENED), ["Deep", "Page", "Plan"])

    def test_the_teams_own_notes_stay(self):
        own = PersonalNoteMaster.objects.create(team=self.team_b, owner=self.b_owner, title="Own")
        NotePermissionMaster.objects.create(
            team=self.team_b,
            user=self.b_owner,
            note_id=own.note_id,
            note_type=1,
            role_id=ROLE_OWNER,
        )
        self.write(STAR, own, self.note)
        self.assertEqual(self.shown(STARRED), ["Own", "Plan"])

    def test_a_note_of_the_host_that_is_not_shared_stays_in_the_hosts_list(self):
        """For a person who is in both teams."""
        TeamMembers.objects.create(team=self.team_a, attendee=self.b_owner)
        self.write(STAR, self.apart, team=self.team_a)
        self.write(STAR, self.note)
        self.assertEqual(self.shown(STARRED), ["Plan"])
        self.assertEqual(self.shown(STARRED, team=self.team_a), ["Apart", "Plan"])

    def test_not_after_the_share_ended(self):
        self.write(STAR, self.note)
        self.write(OPEN, self.note)
        type(self.grant).objects.filter(pk=self.grant.pk).update(status=ShareStatus.REVOKED)
        self.assertEqual(self.shown(STARRED), [])
        self.assertEqual(self.shown(OPENED), [])

    def test_not_after_the_person_left_the_team_it_is_shared_with(self):
        TeamMembers.objects.create(team=self.team_a, attendee=self.b_editor)
        self.write(STAR, self.apart, user=self.b_editor, team=self.team_a)
        self.assertEqual(self.shown(STARRED, user=self.b_editor), [])

    def test_a_note_moved_out_of_the_shared_folder_leaves_the_list(self):
        """Also for a person who can still open it in the other team."""
        TeamMembers.objects.create(team=self.team_a, attendee=self.b_owner)
        self.write(STAR, self.note, self.child)
        PersonalNoteMaster.objects.filter(pk=self.note.pk).update(folder_id=self.apart.folder_id)
        self.assertEqual(self.shown(STARRED), [])
        self.assertEqual(self.shown(STARRED, team=self.team_a), ["Page", "Plan"])

    def test_somebody_with_no_such_star_pays_one_query(self):
        self.authenticate(self.b_owner)
        rows = NoteFavoriteMaster.objects.filter(user=self.b_owner)
        with CaptureQueriesContext(connection) as projects:
            shared_task_notes_q(self.b_owner.id, self.team_b.team_id)
        with self.assertNumQueries(len(projects) + 2):
            list(team_note_rows(rows, self.b_owner.id, self.team_b.team_id))
