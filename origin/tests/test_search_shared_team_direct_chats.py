"""Search finds a direct chat in every team its two people are both on (MIP-3735).

The chat list has it there (`channel_scope.team_direct_chat_ids`), while its index rows carry the
team it was started in. Two people, `user` and `user2`, are on `team` and `second`; the chat is
started in `team`, and `colleague` is on both teams and not in it. The index is the stand-in of
`test_search_one_chat_mip3747`: the real chunker, and the query's filters applied to its rows.
"""

from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import ChannelDirectPair, ChannelKind
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.search_engine import search as engine

from .test_base import User
from .test_search_one_chat_mip3747 import ChatSearchBase, _passes


class SharedTeamBase(ChatSearchBase):
    def setUp(self):
        super().setUp()
        self.second = TeamMaster.objects.create(
            team_name="Second", team_email="second@example.com", owner=self.user
        )
        self.join(self.second, self.user)
        self.join(self.second, self.user2)
        self.colleague = self.person("colleague", self.team, self.second)
        self.dm = self.direct_chat(self.team, self.user, self.user2)

    def join(self, team, person):
        TeamMembers.objects.create(team=team, attendee=person)

    def leave(self, team, person):
        TeamMembers.objects.filter(team=team, attendee=person).update(is_deleted=True)

    def person(self, name, *teams):
        person = User.objects.create_user(
            username=name, email=f"{name}@example.com", password="pw123456"
        )
        for team in teams:
            self.join(team, person)
        return person

    def direct_chat(self, team, a, b):
        chat = self.make_chat("", [a] if a == b else [a, b], team=team, kind=ChannelKind.DM)
        lo, hi = sorted([a.id, b.id], key=str)
        ChannelDirectPair.objects.create(channel=chat, user_lo=lo, user_hi=hi)
        return chat

    def per_message(self, person, team, query="turbopump"):
        self.authenticate(person)
        response = self.ask(query, team=team, per_message=True)
        self.assertEqual(response.status_code, 200, response.content)
        return [row["message_id"] for row in response.json()["results"]]

    def grouped(self, person, team, query="turbopump"):
        self.authenticate(person)
        response = self.ask(query, team=team, use_vector=False)
        self.assertEqual(response.status_code, 200, response.content)
        return {row["chat_id"] for row in response.json()["results"] if row.get("chat_id")}

    def filters(self, person, team, entity_types=None, **options):
        return engine._build_filter(
            str(team.team_id), str(person.id), entity_types, None, None, **options
        )

    def passes(self, doc, person, team, entity_types=None):
        return all(_passes(doc, clause) for clause in self.filters(person, team, entity_types))

    def row(self, entity_type="chat", chat=None, team=None, readers=None):
        return {
            "entity_type": entity_type,
            "chat_id": str((chat or self.dm).id),
            "team_id": str((team or self.team).team_id),
            "acl_user_ids": [str(p.id) for p in readers or (self.user, self.user2)],
        }


class SearchInTheSecondTeamTests(SharedTeamBase):
    def test_both_people_find_its_messages_in_both_teams(self):
        message = self.say("the turbopump leaks", chat=self.dm)
        for person in (self.user, self.user2):
            for team in (self.team, self.second):
                with self.subTest(person=person.username, team=team.team_name):
                    self.assertEqual(self.per_message(person, team), [str(message.id)])
                    self.assertEqual(self.grouped(person, team), {str(self.dm.id)})

    def test_somebody_else_on_both_teams_finds_nothing(self):
        self.say("the turbopump leaks", chat=self.dm)
        for team in (self.team, self.second):
            with self.subTest(team=team.team_name):
                self.assertEqual(self.per_message(self.colleague, team), [])
                self.assertEqual(self.grouped(self.colleague, team), set())
                self.assertNotIn(str(self.dm.id), str(self.filters(self.colleague, team)))

    def test_the_access_list_is_still_asked(self):
        row = self.row(readers=[self.user2])
        self.assertFalse(self.passes(row, self.user, self.second))

    def test_its_thread_summaries_are_found_too(self):
        row = self.row("thread_summary")
        self.assertTrue(self.passes(row, self.user, self.second, ["thread_summary"]))
        self.assertTrue(self.passes(row, self.user, self.second))
        self.assertFalse(self.passes(row, self.colleague, self.second))

    def test_a_note_on_it_keeps_the_team_it_was_filed_under(self):
        self.assertFalse(self.passes(self.row("note"), self.user, self.second))
        self.assertTrue(self.passes(self.row("note"), self.user, self.team))

    def test_the_team_must_hold_both_people(self):
        self.say("the turbopump leaks", chat=self.dm)
        self.leave(self.second, self.user2)
        self.assertEqual(self.per_message(self.user, self.second), [])
        self.assertFalse(self.passes(self.row(), self.user2, self.second))

    def test_a_deleted_team_takes_nothing_in(self):
        self.second.is_deleted = True
        self.second.save(update_fields=["is_deleted"])
        self.assertFalse(self.passes(self.row(), self.user, self.second))

    def test_a_team_you_are_not_on_yields_nothing(self):
        foreign = TeamMaster.objects.create(
            team_name="Foreign", team_email="foreign@example.com", owner=self.colleague
        )
        self.join(foreign, self.user2)
        self.assertFalse(self.passes(self.row(), self.user, foreign))

    def test_a_group_chat_stays_in_its_own_team(self):
        for kind in (ChannelKind.GM, ChannelKind.MDM):
            with self.subTest(kind=kind):
                chat = self.make_chat(f"two {kind}", [self.user, self.user2], kind=kind)
                self.assertFalse(self.passes(self.row(chat=chat), self.user, self.second))

    def test_a_chat_with_somebody_only_on_the_first_team_stays_there(self):
        only_here = self.person("onlyhere", self.team)
        chat = self.direct_chat(self.team, self.user, only_here)
        row = self.row(chat=chat, readers=[self.user, only_here])
        self.assertFalse(self.passes(row, self.user, self.second))
        self.assertTrue(self.passes(row, self.user, self.team))

    def test_a_chat_the_person_is_no_longer_in_is_not_named(self):
        self.dm.members.filter(user=self.user).update(is_deleted=True)
        self.assertFalse(self.passes(self.row(), self.user, self.second))

    def test_it_is_still_found_after_somebody_left_the_first_team(self):
        before = self.say("turbopump one", chat=self.dm)
        self.leave(self.team, self.user2)
        after = self.say("turbopump two", chat=self.dm, sender=self.user2)
        for person in (self.user, self.user2):
            with self.subTest(person=person.username):
                self.assertEqual(
                    self.per_message(person, self.second), [str(after.id), str(before.id)]
                )

    def test_the_first_team_search_of_somebody_who_left_it_is_refused(self):
        self.say("the turbopump leaks", chat=self.dm)
        self.leave(self.team, self.user2)
        self.authenticate(self.user2)
        response = self.ask("turbopump", team=self.team, per_message=True)
        self.assertEqual(response.status_code, 404)


class FilterCostTests(SharedTeamBase):
    def test_without_a_chat_from_another_team_the_filter_names_the_team_alone(self):
        self.assertIn(
            {"term": {"team_id": str(self.team.team_id)}}, self.filters(self.user, self.team)
        )

    def test_a_search_without_chats_reads_no_direct_chat(self):
        with CaptureQueriesContext(connection) as queries:
            filters = self.filters(self.user, self.second, ["task", "note"])
        self.assertIn({"term": {"team_id": str(self.second.team_id)}}, filters)
        self.assertNotIn("channeldirectpair", str(queries.captured_queries))

    def test_a_failed_lookup_leaves_the_team_alone(self):
        lookup = "origin.services.channel_scope.direct_chats_filed_elsewhere"
        with mock.patch(lookup, side_effect=RuntimeError):
            filters = self.filters(self.user, self.second)
        self.assertIn({"term": {"team_id": str(self.second.team_id)}}, filters)
        self.assertNotIn(str(self.dm.id), str(filters))
