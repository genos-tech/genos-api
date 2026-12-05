"""Deleting a project tells each member's open app, as a removal does (MIP-2710)."""

from unittest import mock

from django.test import override_settings

from origin.models.chat.unified_models import Channel, ChannelKind
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services.project_delete import delete_project

from .test_base import BaseAPITestCase


@override_settings(SOCKETS_INTERNAL_URL="http://sockets.test", SOCKETS_INTERNAL_SECRET="s")
class ProjectDeleteNoticeTests(BaseAPITestCase):
    def test_every_member_and_the_owner_are_told_once_after_the_commit(self):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Gone",
            code="GON",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user2)
        project_id = project.project_id
        chat_id = str(Channel.objects.get(project=project, kind=ChannelKind.PM).id)

        with mock.patch("origin.services.realtime_push._post", return_value=True) as post:
            with self.captureOnCommitCallbacks(execute=True):
                delete_project(project)
                self.assertFalse(post.called)

        sent = [c.args[0] for c in post.call_args_list if c.args[2] == "membership"]
        self.assertEqual(
            sorted(p["userId"] for p in sent), sorted([str(self.user.id), str(self.user2.id)])
        )
        for payload in sent:
            self.assertEqual(payload["scope"], "project")
            self.assertEqual(payload["teamId"], str(self.team.team_id))
            self.assertEqual(payload["projectIds"], [project_id])
            self.assertEqual([c["id"] for c in payload["channels"]], [chat_id])
