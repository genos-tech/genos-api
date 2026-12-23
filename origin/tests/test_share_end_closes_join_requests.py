"""Losing shared access closes the person's matching pending requests (MIP-3460).

A participant removed from a share, a share or a connection ended, and a departure from the guest
team each take away places in the host team. A request the person had pending there for what they
lose closes with them; one for a place they keep stays.
"""

from __future__ import annotations

from unittest import mock

from origin.models.chat.unified_models import Channel, ChannelKind
from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import ExternalGrant, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import external_grants, team_purge
from origin.services.member_roles import EDITOR
from origin.services.team_membership import remove_team_member

from .cross_team_fixtures import CrossTeamTestCase

TEAM_JOIN, PROJECT_JOIN, GROUP_JOIN = 1, 2, 3


class _Base(CrossTeamTestCase):
    def pending(self, item_type, sender, **optionals):
        return InboxItems.objects.create(
            team=self.team_a,
            sender=sender,
            receiver=self.a_owner,
            item_type=item_type,
            item_body={"title": "t", "text": "x"},
            item_optionals=optionals,
        )

    def project_request(self, project=None, sender=None):
        return self.pending(
            PROJECT_JOIN,
            sender or self.b_viewer,
            project_id=(project or self.project).project_id,
        )

    def group_request(self, channel_id, sender=None):
        return self.pending(GROUP_JOIN, sender or self.b_viewer, gm_id=str(channel_id))

    def elsewhere(self):
        """A request for a project the person was never on."""
        return self.project_request(self.make_project("Elsewhere"))

    def make_project(self, name):
        return ProjectMaster.objects.create(
            team=self.team_a,
            project_name=name,
            owner=self.a_owner,
            project_system_user=self.a_owner,
        )

    def project_share(self, *people, project=None):
        self.connect_a_and_b()
        project = project or self.project
        grant = self._active_grant(ExternalGrant.ObjectType.PROJECT, project.project_id, EDITOR)
        external_grants.add_external_participants(grant, [p.id for p in people], self.b_owner)
        return grant

    def chat_share(self, *people):
        channel, grant = self.shared_chat()
        external_grants.add_external_participants(grant, [p.id for p in people], self.b_owner)
        return channel, grant

    def call(self, actor, method, url, body):
        self.authenticate(actor)
        res = getattr(self.client, method)(url, body, format="json")
        self.assertLess(res.status_code, 300, res.content)
        return res

    def remove(self, grant, *people, actor=None):
        return self.call(
            actor or self.a_owner,
            "delete",
            "/api/v2/team/share/participants/",
            {"grant_id": str(grant.id), "user_ids": [str(p.id) for p in people]},
        )

    def assert_status(self, expected, *items):
        for item in items:
            item.refresh_from_db()
        self.assertEqual([item.request_status for item in items], [expected] * len(items))


class RemoveParticipantTests(_Base):
    def test_losing_the_only_project_closes_every_request_into_the_host_team(self):
        grant = self.project_share(self.b_viewer)
        asked = [
            self.project_request(),
            self.elsewhere(),
            self.pending(TEAM_JOIN, self.b_viewer),
        ]
        others = self.project_request(sender=self.b_editor)

        self.remove(grant, self.b_viewer)

        self.assert_status("rejected", *asked)
        self.assert_status("pending", others)

    def test_with_another_project_left_only_that_projects_request_closes(self):
        other = self.make_project("Second")
        grant = self.project_share(self.b_viewer)
        self.project_share(self.b_viewer, project=other)
        lost = self.project_request()
        kept = self.elsewhere()

        self.remove(grant, self.b_viewer)

        self.assert_status("rejected", lost)
        self.assert_status("pending", kept)

    def test_the_request_is_closed_before_the_row_goes(self):
        grant = self.project_share(self.b_viewer)
        asked = self.project_request()
        real = external_grants._remove_participant
        seen = []

        def record(*args):
            asked.refresh_from_db()
            seen.append(asked.request_status)
            return real(*args)

        with mock.patch.object(external_grants, "_remove_participant", record):
            self.remove(grant, self.b_viewer)

        self.assertEqual(seen, ["rejected"])

    def test_leaving_a_shared_chat_closes_that_chats_request_only(self):
        channel, grant = self.chat_share(self.b_viewer)
        other = Channel.objects.create(
            team=self.team_a, kind=ChannelKind.GM, title="Other", owner=self.a_owner
        )
        here = self.group_request(channel.id)
        kept = [self.group_request(other.id), self.project_request()]

        self.remove(grant, self.b_viewer)

        self.assert_status("rejected", here)
        self.assert_status("pending", *kept)

    def test_somebody_who_loses_nothing_keeps_their_requests(self):
        grant = self.project_share(self.b_editor)
        asked = self.project_request()

        self.remove(grant, self.b_viewer)

        self.assert_status("pending", asked)

    def test_a_host_team_members_own_place_and_requests_stay(self):
        grant = self.project_share()
        TeamMembers.objects.create(team=self.team_a, attendee=self.b_viewer)
        ProjectMembers.objects.create(
            team=self.team_a, project=self.project, attendee=self.b_viewer, member_role=EDITOR
        )
        asked = self.project_request()

        self.remove(grant, self.b_viewer)

        self.assert_status("pending", asked)


class RevokeTests(_Base):
    def test_ending_a_share_closes_each_participants_requests(self):
        grant = self.project_share(self.b_viewer, self.b_editor)
        asked = [self.project_request(), self.project_request(sender=self.b_editor)]
        stranger = self.project_request(sender=self.c_owner)

        self.call(self.a_owner, "post", "/api/v2/team/share/revoke/", {"grant_id": str(grant.id)})

        self.assert_status("rejected", *asked)
        self.assert_status("pending", stranger)

    def test_ending_the_connection_counts_every_project_it_takes(self):
        other = self.make_project("Second")
        self.project_share(self.b_viewer)
        self.project_share(self.b_viewer, project=other)
        asked = [self.project_request(), self.project_request(other), self.elsewhere()]
        real = external_grants._remove_participant
        seen = []

        def record(*args):
            for item in asked:
                item.refresh_from_db()
            seen.append({item.request_status for item in asked})
            return real(*args)

        connection = self.connect_a_and_b()
        with mock.patch.object(external_grants, "_remove_participant", record):
            self.call(
                self.a_owner,
                "post",
                "/api/v2/team/connection/revoke/",
                {"connection_id": str(connection.id)},
            )

        self.assert_status("rejected", *asked)
        # All closed before the first row went.
        self.assertEqual(seen[0], {"rejected"})

    def test_closing_the_guest_team_closes_them_too(self):
        self.project_share(self.b_viewer)
        asked = self.project_request()

        team_purge._clear_cross_team_links(self.team_b.team_id)

        self.assert_status("rejected", asked)


class DepartureTests(_Base):
    def test_leaving_the_guest_team_closes_requests_for_what_the_shares_gave(self):
        other = self.make_project("Second")
        self.project_share(self.b_viewer)
        self.project_share(self.b_viewer, project=other)
        channel, _grant = self.chat_share(self.b_viewer)
        asked = [
            self.project_request(),
            self.project_request(other),
            self.group_request(channel.id),
            self.elsewhere(),
        ]

        remove_team_member(self.team_b.team_id, self.b_viewer.id)

        self.assert_status("rejected", *asked)

    def test_a_chat_only_guest_loses_that_chats_request_only(self):
        channel, _grant = self.chat_share(self.b_viewer)
        here = self.group_request(channel.id)
        kept = self.project_request()

        remove_team_member(self.team_b.team_id, self.b_viewer.id)

        self.assert_status("rejected", here)
        self.assert_status("pending", kept)

    def test_a_place_held_through_their_own_membership_keeps_its_request(self):
        TeamMembers.objects.create(team=self.team_a, attendee=self.b_viewer)
        self.project_share()
        asked = [self.project_request(), self.elsewhere()]

        remove_team_member(self.team_b.team_id, self.b_viewer.id)

        self.assert_status("pending", *asked)

    def test_a_colleague_leaving_changes_nothing(self):
        self.project_share(self.b_viewer)
        asked = self.project_request()

        remove_team_member(self.team_b.team_id, self.b_editor.id)

        self.assert_status("pending", asked)
