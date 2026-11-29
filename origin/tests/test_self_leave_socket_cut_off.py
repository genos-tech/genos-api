"""Leaving a chat, project or team yourself takes your open sockets out of its rooms (MIP-2706).

REST access ended with the rows, but nothing told genos-sockets, so a second tab or device (or a
modified client) stayed in the room and kept receiving new messages and task comments. Each
self-leave now sends the membership push (MIP-1371). Its scope is never "team": the leaving tab
navigates itself (to /jointeam), and the app answers a "team" notice with a hard load of
/workspace. `leaveTeamRoom` takes the sockets out of the team's room instead.
"""

import json
from unittest import mock

from django.test import override_settings

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.project.prj_models import ProjectMembers
from origin.services import realtime_push

from .test_member_removal import Base

SOCKETS = "http://sockets.internal:8889"
SECRET = "test-only-sockets-internal-secret"
PUSH_URL = f"{SOCKETS}/internal/membership/removed"
LEAVE_PROJECT = "/api/v2/project/leave/"
LEAVE_TEAM = "/api/v2/team/leave/"


@override_settings(SOCKETS_INTERNAL_URL=SOCKETS, SOCKETS_INTERNAL_SECRET=SECRET)
class SelfLeaveSocketCutOffTests(Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(realtime_push.requests, "post")
        self.post = patcher.start()
        self.post.return_value = mock.Mock(status_code=200)
        self.addCleanup(patcher.stop)
        # A project's chat is created with it (a signal), and its members mirror the project's.
        self.pm = Channel.objects.get(kind=ChannelKind.PM, project=self.project)
        self.other_pm = Channel.objects.get(kind=ChannelKind.PM, project=self.other_project)
        self.gm = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="GM", owner=self.owner
        )
        ChannelMember.objects.create(channel=self.gm, user=self.owner, role="owner")
        ChannelMember.objects.create(channel=self.gm, user=self.viewer, role="member")

    def call(self, method, url, body=None):
        self.auth(self.viewer)
        with self.captureOnCommitCallbacks(execute=True):
            return getattr(self.client, method)(url, body, format="json")

    def pushes(self):
        return [
            json.loads(c.kwargs["data"]) for c in self.post.call_args_list if c.args[0] == PUSH_URL
        ]

    def room(self, channel):
        return {"kind": int(channel.kind), "id": str(channel.id)}

    def payload(self, scope, *, projects=(), channels=(), last=False):
        return {
            "userId": str(self.viewer.id),
            "teamId": str(self.team.team_id),
            "scope": scope,
            "projectIds": list(projects),
            "channels": [self.room(c) for c in channels],
            **({"leaveTeamRoom": True} if last else {}),
        }

    def leave_chat(self, channel):
        return self.call("delete", f"/api/v3/channels/{channel.id}/members/{self.viewer.id}/")

    def leave_project(self):
        return self.call(
            "post",
            LEAVE_PROJECT,
            {
                "team_id": str(self.team.team_id),
                "project_id": self.project.project_id,
                "attendee_id": str(self.viewer.id),
            },
        )

    def leave_team(self):
        return self.call(
            "post",
            LEAVE_TEAM,
            {"team_id": str(self.team.team_id), "attendee_id": str(self.viewer.id)},
        )

    def test_leaving_a_chat(self):
        res = self.leave_chat(self.gm)
        self.assertEqual(res.status_code, 204, res.content)
        self.assertEqual(self.pushes(), [self.payload("channel", channels=[self.gm])])

    def test_leaving_a_chat_twice_pushes_once(self):
        self.leave_chat(self.gm)
        self.assertEqual(self.leave_chat(self.gm).status_code, 404)
        self.assertEqual(len(self.pushes()), 1)

    def test_leaving_a_project_names_the_project_and_its_chat(self):
        res = self.leave_project()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(
            self.pushes(),
            [self.payload("project", projects=[self.project.project_id], channels=[self.pm])],
        )

    def test_a_refused_project_leave_pushes_nothing(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.viewer).delete()
        self.post.reset_mock()
        self.assertEqual(self.leave_project().status_code, 404)
        self.assertEqual(self.pushes(), [])

    def test_leaving_a_team_names_everything_in_it_and_the_team_room(self):
        res = self.leave_team()
        self.assertEqual(res.status_code, 200, res.content)
        [sent] = self.pushes()
        # Not "team": see the module docstring.
        self.assertEqual(sent["scope"], "channel")
        self.assertEqual(sent["userId"], str(self.viewer.id))
        self.assertEqual(sent["teamId"], str(self.team.team_id))
        self.assertIs(sent["leaveTeamRoom"], True)
        self.assertCountEqual(
            sent["projectIds"], [self.project.project_id, self.other_project.project_id]
        )
        self.assertCountEqual(
            sent["channels"], [self.room(c) for c in (self.pm, self.other_pm, self.gm)]
        )

    def test_leaving_a_team_with_no_project_or_chat_still_leaves_the_team_room(self):
        ProjectMembers.objects.filter(attendee=self.viewer).delete()
        ChannelMember.objects.filter(user=self.viewer).update(is_deleted=True)
        self.post.reset_mock()
        res = self.leave_team()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(self.pushes(), [self.payload("channel", last=True)])
