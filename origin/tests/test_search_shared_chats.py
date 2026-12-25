"""A search over all chats finds the chats another team shared with the searched one.

The chat list has them there (`channel_scope.team_scope_q`), while their index rows carry the
host team. Team A shares a group chat, or a project and so its chat, with team B; `b_viewer` is
admitted and `b_editor` is not. The index is the stand-in of `test_search_one_chat_mip3747`: the
real chunker, and the query's filters applied to its rows. A test that ends an access reuses the
index built before, so its rows still name the person.
"""

from unittest import mock

from django.conf import settings
from django.test import override_settings

from origin.models.chat.unified_models import Channel, ChannelKind, Message
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster
from origin.search_engine import message_search
from origin.search_engine import search as engine
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.search_kb import _run as search_kb
from origin.services.external_grants import (
    add_external_participants,
    remove_external_participants,
    revoke_grant,
)

from .block_support import said
from .cross_team_fixtures import CrossTeamTestCase
from .test_search_one_chat_mip3747 import URL, Index, _passes

WORD = "turbopump"


class SharedChatSearchBase(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        self.channel, self.grant = self.shared_chat()
        add_external_participants(self.grant, [self.b_viewer.id], self.b_owner)
        self.message = self.say(self.channel, f"the {WORD} leaks")

    def say(self, channel, text):
        seq = Message.all_rows.filter(channel=channel).count() + 1
        return Message.objects.create(
            channel=channel,
            sender=self.a_owner,
            seq=seq,
            body=said(text),
            body_text=text,
        )

    def ask(self, person, team, index, **options):
        self.authenticate(person)
        body = {"query": WORD, "team_id": str(team.team_id), **options}
        with (
            mock.patch.object(message_search, "get_client", return_value=index),
            mock.patch.object(engine, "get_client", return_value=index),
        ):
            return self.client.post(URL, body, format="json")

    def per_message(self, person, team, index=None):
        response = self.ask(person, team, index or Index(), per_message=True)
        self.assertEqual(response.status_code, 200, response.content)
        return [row["message_id"] for row in response.json()["results"]]

    def grouped(self, person, team, index=None):
        response = self.ask(person, team, index or Index(), use_vector=False)
        self.assertEqual(response.status_code, 200, response.content)
        return {row["chat_id"] for row in response.json()["results"] if row.get("chat_id")}

    def passes(self, doc, person, team):
        clauses = engine._build_filter(str(team.team_id), str(person.id), None, None, None)
        return all(_passes(doc, clause) for clause in clauses)

    def row(self, entity_type="chat", readers=None):
        return {
            "entity_type": entity_type,
            "chat_id": str(self.channel.id),
            "team_id": str(self.team_a.team_id),
            "acl_user_ids": [str(p.id) for p in readers or (self.b_viewer,)],
        }

    def assert_finds(self, person, team, message, index=None):
        self.assertEqual(self.per_message(person, team, index), [str(message.id)])
        self.assertEqual(self.grouped(person, team, index), {str(message.channel_id)})

    def assert_finds_nothing(self, person, team, index=None):
        self.assertEqual(self.per_message(person, team, index), [])
        self.assertEqual(self.grouped(person, team, index), set())


class SharedGroupChatTests(SharedChatSearchBase):
    def test_the_guest_team_finds_its_messages(self):
        self.assert_finds(self.b_viewer, self.team_b, self.message)

    def test_the_host_team_finds_them_as_before(self):
        self.assert_finds(self.a_owner, self.team_a, self.message)

    def test_its_thread_summaries_are_found_too(self):
        self.assertTrue(self.passes(self.row("thread_summary"), self.b_viewer, self.team_b))

    def test_a_note_on_it_keeps_the_team_it_was_filed_under(self):
        self.assertFalse(self.passes(self.row("note"), self.b_viewer, self.team_b))

    def test_a_guest_who_was_not_admitted_finds_nothing(self):
        self.assert_finds_nothing(self.b_editor, self.team_b)
        # Also where an index row names them.
        row = self.row(readers=[self.b_editor])
        self.assertFalse(self.passes(row, self.b_editor, self.team_b))

    def test_a_team_it_is_not_shared_with_finds_nothing(self):
        TeamMembers.objects.create(team=self.team_c, attendee=self.b_viewer)
        self.assert_finds_nothing(self.b_viewer, self.team_c)
        self.assertFalse(self.passes(self.row(), self.b_viewer, self.team_c))

    def test_a_team_you_are_not_on_is_refused(self):
        response = self.ask(self.b_viewer, self.team_c, Index(), per_message=True)
        self.assertEqual(response.status_code, 404)

    def test_the_access_list_is_still_asked(self):
        row = self.row(readers=[self.a_owner])
        self.assertFalse(self.passes(row, self.b_viewer, self.team_b))

    def test_ending_the_share_removes_the_results(self):
        index = Index()
        self.assert_finds(self.b_viewer, self.team_b, self.message, index)
        revoke_grant(self.grant, self.a_owner)
        # The person has nothing else of team A's, and stays on team B.
        self.assert_finds_nothing(self.b_viewer, self.team_b, index)
        self.assertFalse(self.passes(self.row(), self.b_viewer, self.team_b))

    def test_removing_the_person_removes_the_results(self):
        index = Index()
        remove_external_participants(self.grant, [self.b_viewer.id], self.a_owner)
        self.assert_finds_nothing(self.b_viewer, self.team_b, index)

    def test_a_deleted_chat_is_not_found(self):
        index = Index()
        Channel.objects.filter(id=self.channel.id).update(is_deleted=True)
        self.assert_finds_nothing(self.b_viewer, self.team_b, index)

    def test_a_failed_lookup_leaves_the_team_alone(self):
        lookup = "origin.services.channel_scope.chats_filed_elsewhere"
        with mock.patch(lookup, side_effect=RuntimeError):
            self.assertFalse(self.passes(self.row(), self.b_viewer, self.team_b))

    @override_settings(
        SEARCH_ENGINE={
            **settings.SEARCH_ENGINE,
            "RAG_USE_QUERY_REWRITE": False,
            "RAG_USE_RERANKER": False,
        }
    )
    def test_ask_finds_it_and_stops_when_the_share_ends(self):
        index = Index()
        ctx = ToolContext(team_id=str(self.team_b.team_id), user_id=str(self.b_viewer.id))
        arguments = {"query": WORD, "entity_types": ["chat"]}
        with (
            mock.patch.object(engine, "get_client", return_value=index),
            mock.patch.object(engine, "embed_one", return_value=[0.0]),
            mock.patch.object(engine, "_run_vector", return_value=[]),
        ):
            found = search_kb(arguments, ctx)["matches"]
            self.assertEqual({m["chat_id"] for m in found}, {str(self.channel.id)})
            revoke_grant(self.grant, self.a_owner)
            self.assertEqual(search_kb(arguments, ctx)["matches"], [])


class SharedProjectChatTests(SharedChatSearchBase):
    def setUp(self):
        super().setUp()
        self.project_grant = self.active_project_grant()
        add_external_participants(self.project_grant, [self.b_viewer.id], self.b_owner)
        self.project_chat = Channel.objects.get(project=self.project, kind=ChannelKind.PM)
        # The group chat of the base is left out of what these look for.
        revoke_grant(self.grant, self.a_owner)
        self.in_project = self.say(self.project_chat, f"the {WORD} is fixed")

    def test_the_guest_team_finds_the_messages_of_the_project_chat(self):
        self.assert_finds(self.b_viewer, self.team_b, self.in_project)

    def test_a_guest_who_is_not_on_the_project_finds_nothing(self):
        self.assert_finds_nothing(self.b_editor, self.team_b)

    def test_ending_the_share_removes_the_results(self):
        index = Index()
        revoke_grant(self.project_grant, self.a_owner)
        self.assert_finds_nothing(self.b_viewer, self.team_b, index)

    def test_the_chat_of_a_deleted_project_is_not_found(self):
        index = Index()
        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)
        self.assert_finds_nothing(self.b_viewer, self.team_b, index)
