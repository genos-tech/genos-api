"""A note on a direct chat, filed under a team that is not the one the chat was started in
(MIP-3735).

Both teams list the chat (`channel_scope.team_direct_chat_ids`), so each team lists the notes filed
under it, for both people. A note stays with its own team.
"""

from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster

from .test_search_shared_team_direct_chats import SharedTeamBase

ALL = "/api/v2/note/chat/all/"
META = "/api/v2/note/chat/meta/"


class ChatNoteListTests(SharedTeamBase):
    def note(self, team, author, chat=None, title="plan"):
        self.authenticate(author)
        response = self.client.post(
            "/api/v2/note/chat/",
            {
                "team_id": str(team.team_id),
                "user_id": str(author.id),
                "chat_type": 1,
                "chat_id": str((chat or self.dm).id),
                "title": title,
                "body": [{"type": "paragraph", "content": []}],
                "is_thread": False,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()["noteId"]

    def listed(self, url, person, team):
        self.authenticate(person)
        response = self.client.get(url, {"team_id": str(team.team_id), "user_id": str(person.id)})
        self.assertEqual(response.status_code, 200, response.content)
        return {row["noteId"] for row in response.json()}

    def without_a_role(self, note_id, person):
        NotePermissionMaster.objects.filter(note_id=note_id, note_type=3, user=person).delete()

    def test_both_people_have_it_in_the_lists_of_the_team_it_is_filed_under(self):
        note_id = self.note(self.second, self.user)
        for url in (ALL, META):
            for person in (self.user, self.user2):
                with self.subTest(url=url, person=person.username):
                    self.assertIn(note_id, self.listed(url, person, self.second))
                    self.assertNotIn(note_id, self.listed(url, person, self.team))

    def test_the_chat_alone_is_enough_to_list_it(self):
        note_id = self.note(self.second, self.user)
        self.without_a_role(note_id, self.user2)
        for url in (ALL, META):
            with self.subTest(url=url):
                self.assertIn(note_id, self.listed(url, self.user2, self.second))

    def test_a_note_of_the_first_team_stays_there(self):
        note_id = self.note(self.team, self.user)
        self.without_a_role(note_id, self.user2)
        self.assertIn(note_id, self.listed(ALL, self.user2, self.team))
        self.assertNotIn(note_id, self.listed(ALL, self.user2, self.second))

    def test_somebody_else_on_both_teams_gets_nothing(self):
        note_id = self.note(self.second, self.user)
        for url in (ALL, META):
            for team in (self.team, self.second):
                with self.subTest(url=url, team=team.team_name):
                    self.assertNotIn(note_id, self.listed(url, self.colleague, team))

    def test_the_chat_alone_lists_nothing_once_the_team_does_not_hold_both(self):
        note_id = self.note(self.second, self.user)
        self.without_a_role(note_id, self.user)
        self.leave(self.second, self.user2)
        self.assertNotIn(note_id, self.listed(ALL, self.user, self.second))
        self.assertEqual(ChatNoteMaster.objects.filter(note_id=note_id).count(), 1)
