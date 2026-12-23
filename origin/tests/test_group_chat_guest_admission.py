"""Who can be put in a group chat of a host team (MIP-3472).

A person whose only footing in the host team is a cross-team project share is put in one only when
that chat is shared with their team. A guest the team let in itself keeps the access they had.
"""

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.inbox_models import InboxItems
from origin.models.common.invite_models import TeamInvite
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import external_grants, team_connection
from origin.services.member_roles import EDITOR, GUEST
from origin.views.chat import channel_views

User = get_user_model()

CHANNELS = "/api/v3/channels/"
ASK = "/api/v2/inbox/joinGMRequest/"
APPROVE = "/api/v2/gm/join/fromInbox/"


class Base(TestCase):
    def setUp(self):
        self.host = self._user("host")
        self.team = self._team("Host", self.host)
        self.partner_owner = self._user("partner_owner")
        self.partner = self._team("Partner", self.partner_owner)
        self.partner_person = self._user("partner_person")
        TeamMembers.objects.create(team=self.partner, attendee=self.partner_person)

        self.project = self._project("Shared Project")
        link = team_connection.request_connection(
            self.team.team_id, self.partner.team_id, self.host
        )
        team_connection.respond_to_connection(link, self.partner_owner, accept=True)
        self.project_share = self._share("project", self.project.project_id)
        external_grants.add_external_participants(
            self.project_share, [self.partner_person.id], self.partner_owner
        )

    def _user(self, name):
        return User.objects.create_user(
            username=name, email=f"{name}@example.com", password="pass12345"
        )

    def _team(self, name, owner):
        team = TeamMaster.objects.create(
            team_name=name, team_email=f"{name.lower()}@example.com", owner=owner
        )
        TeamMembers.objects.create(team=team, attendee=owner)
        return team

    def _project(self, name):
        return ProjectMaster.objects.create(
            team=self.team, project_name=name, owner=self.host, project_system_user=self.host
        )

    def _share(self, object_type, object_id):
        grant = external_grants.offer_grant(
            owner_team_id=self.team.team_id,
            guest_team_id=self.partner.team_id,
            object_type=object_type,
            object_id=object_id,
            role_ceiling=EDITOR,
            actor=self.host,
        )
        return external_grants.respond_to_grant(grant, self.partner_owner, accept=True)

    def _chat(self, kind=ChannelKind.GM, external=False):
        chat = Channel.objects.create(
            team=self.team,
            kind=kind,
            title="Room",
            owner=self.host,
            is_private=external,
            is_external=external,
        )
        ChannelMember.objects.create(channel=chat, user=self.host, role="owner")
        return chat

    def _seat(self, user, project, role=GUEST):
        ProjectMembers.objects.create(
            team=self.team, project=project, attendee=user, member_role=role
        )

    def _invited(self, user, project, state="accepted"):
        TeamInvite.objects.create(
            team=self.team,
            invited_email=user.email,
            invited_by=self.host,
            member_role=GUEST,
            project=project,
            token_hash=f"hash-{user.username}-{project.project_id}",
            status=state,
            accepted_by=user,
            expires_at=timezone.now() + timedelta(days=7),
        )

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _in(self, chat, user):
        return ChannelMember.objects.filter(channel=chat, user=user, is_deleted=False).exists()

    def _add(self, chat, user, actor=None):
        return self._client(actor or self.host).post(
            f"{CHANNELS}{chat.id}/members/", {"user_ids": [str(user.id)]}, format="json"
        )

    def _create(self, kind, user):
        return self._client(self.host).post(
            CHANNELS,
            {
                "kind": kind,
                "team_id": str(self.team.team_id),
                "title": "Made",
                "member_user_ids": [str(user.id)],
            },
            format="json",
        )

    def _ask(self, chat, user):
        return self._client(user).post(
            ASK,
            {
                "team_id": str(self.team.team_id),
                "item_body": [{"type": "paragraph", "content": []}],
                "item_optionals": {"gm_id": str(chat.id)},
            },
            format="json",
        )

    def _pending(self, chat, user):
        """A request on file, however it got there."""
        return InboxItems.objects.create(
            team=self.team,
            sender=user,
            receiver=self.host,
            item_type=3,
            item_body=[],
            item_optionals={"gm_id": str(chat.id), "gm_name": chat.title},
        )

    def _approve(self, item):
        return self._client(self.host).post(APPROVE, {"item_id": item.item_id}, format="json")


class SharedProjectOnlyTests(Base):
    def test_a_new_group_chat_is_not_made_with_them(self):
        for kind in (ChannelKind.GM, ChannelKind.MDM):
            with self.subTest(kind=kind):
                response = self._create(kind, self.partner_person)

                self.assertEqual(response.status_code, 404, response.content)
                self.assertFalse(Channel.objects.filter(title="Made").exists())

    def test_they_are_not_added_to_a_group_chat(self):
        for kind in (ChannelKind.GM, ChannelKind.MDM):
            with self.subTest(kind=kind):
                chat = self._chat(kind)

                response = self._add(chat, self.partner_person)

                self.assertEqual(response.status_code, 404, response.content)
                self.assertFalse(self._in(chat, self.partner_person))

    def test_they_are_not_added_to_a_cross_team_chat_their_team_does_not_hold(self):
        chat = self._chat(external=True)

        response = self._add(chat, self.partner_person)

        self.assertEqual(response.status_code, 404, response.content)
        self.assertFalse(self._in(chat, self.partner_person))

    def test_their_team_adds_them_to_a_chat_it_does_hold(self):
        chat = self._chat(external=True)
        self._share("channel", chat.id)

        response = self._add(chat, self.partner_person, actor=self.partner_owner)

        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(self._in(chat, self.partner_person))

    def test_a_chat_share_ending_during_an_add_leaves_no_row(self):
        chat = self._chat(external=True)
        grant = self._share("channel", chat.id)
        resolve = channel_views._users_in_team

        def resolve_then_revoke(*args):
            users = resolve(*args)
            external_grants.revoke_grant(grant, self.host)
            return users

        with mock.patch.object(channel_views, "_users_in_team", resolve_then_revoke):
            response = self._add(chat, self.partner_person)

        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(self._in(chat, self.partner_person))

    def test_a_project_share_ending_during_the_check_admits_nobody(self):
        ended = []

        def end_the_share_first(execute, sql, params, many, context):
            if not ended and 'FROM "origin_externalgrant"' in sql and "SELECT" in sql:
                ended.append(True)
                external_grants.revoke_grant(self.project_share, self.host)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(end_the_share_first):
            admitted = external_grants.belongs_without_a_share(
                self.team.team_id, self.partner_person.id
            )

        self.assertTrue(ended)
        self.assertFalse(admitted)

    def test_their_request_to_join_is_not_filed(self):
        chat = self._chat()

        response = self._ask(chat, self.partner_person)

        self.assertEqual(response.status_code, 404, response.content)
        self.assertFalse(InboxItems.objects.filter(item_type=3).exists())

    def test_a_request_already_on_file_admits_nobody_and_closes(self):
        chat = self._chat()
        item = self._pending(chat, self.partner_person)

        response = self._approve(item)

        self.assertEqual(response.status_code, 409, response.content)
        self.assertFalse(self._in(chat, self.partner_person))
        item.refresh_from_db()
        self.assertEqual(item.request_status, "rejected")

    def test_a_request_for_a_chat_their_team_holds_is_filed_and_approved(self):
        chat = self._chat(external=True)
        self._share("channel", chat.id)

        asked = self._ask(chat, self.partner_person)
        self.assertEqual(asked.status_code, 201, asked.content)
        response = self._approve(InboxItems.objects.get(item_type=3))

        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(self._in(chat, self.partner_person))

    def test_an_invitation_to_a_project_they_are_no_longer_on_does_not_count(self):
        former = self._project("Former")
        self._invited(self.partner_person, former)
        chat = self._chat()

        response = self._add(chat, self.partner_person)

        self.assertEqual(response.status_code, 404, response.content)

    def test_an_invitation_they_never_accepted_does_not_count(self):
        self._invited(self.partner_person, self.project, state="revoked")

        response = self._add(self._chat(), self.partner_person)

        self.assertEqual(response.status_code, 404, response.content)


class GuestTheTeamLetInTests(Base):
    """Each of these already held: they pin that nothing was taken away."""

    def _assert_every_way_in(self, guest):
        chat = self._chat()
        self.assertEqual(self._add(chat, guest).status_code, 201)
        self.assertEqual(self._create(ChannelKind.GM, guest).status_code, 201)

        other = self._chat()
        self.assertEqual(self._ask(other, guest).status_code, 201)
        response = self._approve(InboxItems.objects.get(item_type=3))
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(self._in(other, guest))

    def test_an_invited_guest(self):
        guest = self._user("invited")
        project = self._project("Own")
        self._seat(guest, project)
        self._invited(guest, project)

        self._assert_every_way_in(guest)

    def test_a_guest_with_an_invitation_and_a_shared_project(self):
        own = self._project("Own")
        self._seat(self.partner_person, own)
        self._invited(self.partner_person, own)

        self._assert_every_way_in(self.partner_person)

    def test_a_guest_invited_to_the_very_project_that_is_shared(self):
        self._invited(self.partner_person, self.project)

        self._assert_every_way_in(self.partner_person)

    def test_a_person_the_team_put_on_another_project(self):
        self._seat(self.partner_person, self._project("Added by hand"), role="viewer")

        self._assert_every_way_in(self.partner_person)
