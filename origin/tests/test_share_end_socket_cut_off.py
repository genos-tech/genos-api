"""Ending a cross-team share takes the guest's open sockets out of its rooms (MIP-2684).

REST access ended with the participation rows, but nothing told genos-sockets, so a guest
with the app open kept receiving every new chat message and task comment until the socket
reconnected. Each way a guest loses access now sends the membership push (MIP-1371) for the
HOST's chat or project. Its scope is never "team": that would take the person out of a team
room, and the team they were removed from is not the one that owns the shared object.
"""

import json
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import override_settings

from origin.models.chat.unified_models import Channel, ChannelKind
from origin.models.common.team_models import ExternalGrant, ShareStatus
from origin.services import realtime_push
from origin.services.external_grants import (
    add_external_participants,
    remove_external_participants,
    revoke_grant,
)

from .cross_team_fixtures import CrossTeamTestCase

User = get_user_model()
SOCKETS = "http://sockets.internal:8889"
SECRET = "test-only-sockets-internal-secret"
PUSH_URL = f"{SOCKETS}/internal/membership/removed"


@override_settings(SOCKETS_INTERNAL_URL=SOCKETS, SOCKETS_INTERNAL_SECRET=SECRET)
class ShareEndSocketCutOffTests(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(realtime_push.requests, "post")
        self.post = patcher.start()
        self.post.return_value = mock.Mock(status_code=200)
        self.addCleanup(patcher.stop)

    # ── helpers ─────────────────────────────────────────────────────────

    def chat_share(self, *guests):
        channel, grant = self.shared_chat()
        add_external_participants(grant, [u.id for u in guests], self.b_owner)
        # Sharing is not what is under test: only what follows is.
        self.post.reset_mock()
        return channel, grant

    def project_share(self, *guests):
        grant = self.active_project_grant()
        add_external_participants(grant, [u.id for u in guests], self.b_owner)
        self.post.reset_mock()
        pm = Channel.objects.get(kind=ChannelKind.PM, project=self.project)
        return pm, grant

    def call(self, actor, method, url, body):
        self.authenticate(actor)
        with self.captureOnCommitCallbacks(execute=True):
            res = getattr(self.client, method)(url, body, format="json")
        self.assertLess(res.status_code, 300, res.content)
        return res

    def pushes(self):
        """{userId: [payload, ...]} of the membership pushes."""
        found: dict = {}
        for sent in self.post.call_args_list:
            if sent.args[0] != PUSH_URL:
                continue
            payload = json.loads(sent.kwargs["data"])
            found.setdefault(payload["userId"], []).append(payload)
        return found

    def chat_payload(self, user, channel, *, last=True):
        # `last`: they have nothing else in team A, so they also leave its team room.
        return {
            **({"leaveTeamRoom": True} if last else {}),
            "userId": str(user.id),
            "teamId": str(self.team_a.team_id),
            "scope": "channel",
            "projectIds": [],
            "channels": [{"kind": int(channel.kind), "id": str(channel.id)}],
        }

    def project_payload(self, user, pm):
        return {
            "leaveTeamRoom": True,
            "userId": str(user.id),
            "teamId": str(self.team_a.team_id),
            "scope": "project",
            "projectIds": [self.project.project_id],
            "channels": [{"kind": int(ChannelKind.PM), "id": str(pm.id)}],
        }

    def assert_guest_told(self, user, payload):
        """The guest got exactly this push, once, and nothing else."""
        self.assertEqual(self.pushes().get(str(user.id)), [payload])

    # ── one test per path ───────────────────────────────────────────────

    def test_stop_sharing_a_chat(self):
        channel, grant = self.chat_share(self.b_viewer, self.b_editor)
        self.call(self.a_owner, "post", "/api/v2/team/share/revoke/", {"grant_id": str(grant.id)})
        self.assert_guest_told(self.b_viewer, self.chat_payload(self.b_viewer, channel))
        self.assert_guest_told(self.b_editor, self.chat_payload(self.b_editor, channel))
        # The host's own people keep their rooms.
        self.assertNotIn(str(self.a_owner.id), self.pushes())

    def test_removing_one_guest(self):
        channel, grant = self.chat_share(self.b_viewer, self.b_editor)
        self.call(
            self.a_owner,
            "delete",
            "/api/v2/team/share/participants/",
            {"grant_id": str(grant.id), "user_ids": [str(self.b_viewer.id)]},
        )
        self.assert_guest_told(self.b_viewer, self.chat_payload(self.b_viewer, channel))
        self.assertEqual(set(self.pushes()), {str(self.b_viewer.id)})

    def test_the_guest_teams_manager_removes_their_own_person_from_the_chat(self):
        channel, _grant = self.chat_share(self.b_owner, self.b_viewer)
        self.call(
            self.b_owner,
            "delete",
            f"/api/v3/channels/{channel.id}/members/{self.b_viewer.id}/",
            None,
        )
        self.assert_guest_told(self.b_viewer, self.chat_payload(self.b_viewer, channel))

    def test_ending_the_connection(self):
        channel, grant = self.chat_share(self.b_viewer)
        project_grant = self.active_project_grant()
        add_external_participants(project_grant, [self.b_viewer.id], self.b_owner)
        pm = Channel.objects.get(kind=ChannelKind.PM, project=self.project)
        self.post.reset_mock()
        self.call(
            self.a_owner,
            "post",
            "/api/v2/team/connection/revoke/",
            {"connection_id": str(grant.connection_id)},
        )
        # One push per person and host team, however many shares the connection carried.
        sent = self.pushes()[str(self.b_viewer.id)]
        self.assertEqual(
            [(p["teamId"], p["scope"], p["projectIds"]) for p in sent],
            [(str(self.team_a.team_id), "project", [self.project.project_id])],
        )
        self.assertCountEqual(
            sent[0]["channels"],
            [
                {"kind": int(channel.kind), "id": str(channel.id)},
                {"kind": int(ChannelKind.PM), "id": str(pm.id)},
            ],
        )
        self.assertIs(sent[0]["leaveTeamRoom"], True)

    def test_the_guest_team_removes_the_person(self):
        channel, _grant = self.chat_share(self.b_viewer, self.b_editor)
        project_grant = self.active_project_grant()
        add_external_participants(project_grant, [self.b_viewer.id], self.b_owner)
        pm = Channel.objects.get(kind=ChannelKind.PM, project=self.project)
        self.post.reset_mock()
        self.call(
            self.b_owner,
            "post",
            "/api/v2/team/member/remove/",
            {"team_id": str(self.team_b.team_id), "user_id": str(self.b_viewer.id)},
        )
        sent = self.pushes()[str(self.b_viewer.id)]
        own = [p for p in sent if p["teamId"] == str(self.team_b.team_id)]
        hosts = [p for p in sent if p["teamId"] == str(self.team_a.team_id)]
        # Their own team's push, as before, takes them out of team B's room only.
        self.assertEqual([p["scope"] for p in own], ["team"])
        # And one for what they held in team A, never with scope "team".
        self.assertEqual(
            [(p["scope"], p["projectIds"]) for p in hosts],
            [("project", [self.project.project_id])],
        )
        self.assertCountEqual(
            hosts[0]["channels"],
            [
                {"kind": int(channel.kind), "id": str(channel.id)},
                {"kind": int(ChannelKind.PM), "id": str(pm.id)},
            ],
        )
        self.assertEqual(set(self.pushes()), {str(self.b_viewer.id)})

    def test_leaving_the_guest_team(self):
        channel, _grant = self.chat_share(self.b_viewer)
        self.call(
            self.b_viewer,
            "post",
            "/api/v2/team/leave/",
            {"team_id": str(self.team_b.team_id), "attendee_id": str(self.b_viewer.id)},
        )
        sent = self.pushes()[str(self.b_viewer.id)]
        # The host team's push for the shared chat, beside the one for the team they left
        # (MIP-2706).
        self.assertEqual(
            [p for p in sent if p["teamId"] == str(self.team_a.team_id)],
            [self.chat_payload(self.b_viewer, channel)],
        )
        self.assertEqual(
            [p["teamId"] for p in sent if p["teamId"] != str(self.team_a.team_id)],
            [str(self.team_b.team_id)],
        )

    def test_stop_sharing_a_project_names_it_and_its_chat(self):
        pm, grant = self.project_share(self.b_viewer)
        self.call(self.a_owner, "post", "/api/v2/team/share/revoke/", {"grant_id": str(grant.id)})
        self.assert_guest_told(self.b_viewer, self.project_payload(self.b_viewer, pm))

    def test_removing_one_guest_from_a_project(self):
        pm, grant = self.project_share(self.b_viewer, self.b_editor)
        self.call(
            self.b_owner,
            "delete",
            "/api/v2/team/share/participants/",
            {"grant_id": str(grant.id), "user_ids": [str(self.b_viewer.id)]},
        )
        self.assert_guest_told(self.b_viewer, self.project_payload(self.b_viewer, pm))
        self.assertNotIn(str(self.b_editor.id), self.pushes())

    # ── what must NOT be sent, and how it is sent ───────────────────────

    def test_no_push_for_a_person_who_was_not_on_the_object(self):
        _channel, grant = self.chat_share(self.b_viewer)
        with self.captureOnCommitCallbacks(execute=True):
            remove_external_participants(grant, [self.b_editor.id], self.b_owner)
        self.assertEqual(self.pushes(), {})

    def test_a_folder_share_takes_them_out_of_the_host_team_room_only(self):
        # No sockets room carries a folder (collab re-checks access itself), but a person who
        # had only this in team A was in team A's room, hearing its members' presence.
        grant = self.active_folder_grant()
        add_external_participants(grant, [self.b_viewer.id], self.b_owner)
        self.post.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            revoke_grant(grant)
        self.assert_guest_told(
            self.b_viewer,
            {
                "userId": str(self.b_viewer.id),
                "teamId": str(self.team_a.team_id),
                "scope": "channel",
                "projectIds": [],
                "channels": [],
                "leaveTeamRoom": True,
            },
        )

    def test_a_person_who_keeps_another_share_stays_in_the_host_team_room(self):
        channel, grant = self.chat_share(self.b_viewer)
        project_grant = self.active_project_grant()
        add_external_participants(project_grant, [self.b_viewer.id], self.b_owner)
        self.post.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            revoke_grant(grant)
        self.assert_guest_told(self.b_viewer, self.chat_payload(self.b_viewer, channel, last=False))

    def test_the_cached_team_list_no_longer_offers_the_host_team_room(self):
        # genos-sockets joins a team room from `getMyTeams`, which is cached for 60 seconds.
        _channel, grant = self.chat_share(self.b_viewer)

        def teams():
            self.authenticate(self.b_viewer)
            res = self.client.get("/api/v2/team/getMyTeams/")
            return {str(t["teamId"]) for t in res.json()}

        self.assertIn(str(self.team_a.team_id), teams())
        with self.captureOnCommitCallbacks(execute=True):
            revoke_grant(grant)
        self.assertNotIn(str(self.team_a.team_id), teams())

    def test_the_room_id_is_the_stored_one_not_the_grants_spelling(self):
        # `object_id` is text kept as the client sent it, and a room name is case sensitive.
        channel, grant = self.chat_share(self.b_viewer)
        ExternalGrant.objects.filter(id=grant.id).update(object_id=str(channel.id).upper())
        grant.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            revoke_grant(grant)
        self.assert_guest_told(self.b_viewer, self.chat_payload(self.b_viewer, channel))

    def test_the_user_room_is_found_whatever_case_the_request_used(self):
        # The row is deleted for any spelling of the id; the socket room has only one.
        channel, grant = self.chat_share(self.b_viewer)
        self.call(
            self.b_owner,
            "delete",
            "/api/v2/team/share/participants/",
            {"grant_id": str(grant.id), "user_ids": [str(self.b_viewer.id).upper()]},
        )
        self.assert_guest_told(self.b_viewer, self.chat_payload(self.b_viewer, channel))

    def test_a_rolled_back_revoke_pushes_nothing(self):
        _channel, grant = self.chat_share(self.b_viewer)
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError), transaction.atomic():
                revoke_grant(grant)
                raise RuntimeError("rolled back")
        self.assertEqual(self.pushes(), {})
        grant.refresh_from_db()
        self.assertEqual(grant.status, ShareStatus.ACTIVE)

    def test_one_failed_push_does_not_keep_the_next_guest_connected(self):
        _channel, grant = self.chat_share(self.b_viewer, self.b_editor)
        # Accepting a share admits the approver too, so there are three guests.
        self.post.side_effect = [
            requests.ConnectionError("down"),
            mock.Mock(status_code=200),
            mock.Mock(status_code=200),
        ]
        with self.assertLogs("origin.services.realtime_push", level="WARNING"):
            with self.captureOnCommitCallbacks(execute=True):
                revoke_grant(grant)
        self.assertEqual(self.post.call_count, 3)

    def test_a_sockets_outage_costs_a_few_timeouts_not_one_per_guest(self):
        _channel, grant = self.chat_share(
            self.b_viewer, self.b_editor, self._member(self.team_b, "b_four", "viewer")
        )
        self.post.side_effect = requests.ConnectionError("down")
        with self.assertLogs("origin.services.realtime_push", level="WARNING") as logs:
            with self.captureOnCommitCallbacks(execute=True):
                revoke_grant(grant)
        self.assertEqual(self.post.call_count, realtime_push.GIVE_UP_AFTER_FAILURES)
        # The line says who may still be connected, so an operator can disconnect them.
        gave_up = [line for line in logs.output if "gave up" in line]
        self.assertEqual(len(gave_up), 1)
        told = {json.loads(c.kwargs["data"])["userId"] for c in self.post.call_args_list}
        everyone = {str(self.b_owner.id), str(self.b_viewer.id), str(self.b_editor.id)}
        everyone.add(str(User.objects.get(username="b_four").id))
        for user_id in everyone - told:
            self.assertIn(user_id, gave_up[0])
