"""A leave runs the same search and connected-app clean-up as a removal (MIP-2847)."""

from unittest import mock

from oauth2_provider.models import Application

from origin.models.common.mcp_connection_models import McpConnection
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.task_models import TaskMaster
from origin.tests.test_member_removal import Base

LEAVE_TEAM = "/api/v2/team/leave/"


class LeaveCleanupTests(Base):
    def test_a_leave_refreshes_search_and_prunes_connected_apps(self):
        # On a task of a project they are not a member of: only the clean-up marks it.
        lonely = ProjectMaster.objects.create(
            team=self.team, project_name="Lonely", owner=self.owner, project_system_user=self.owner
        )
        TaskMaster.objects.create(
            team=self.team, project=lonely, title="held", status="Open", assignee=self.viewer
        )
        app = Application.objects.create(
            client_id="claude",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://claude.ai/cb",
            name="Claude",
        )
        connection = McpConnection.objects.create(
            user=self.viewer,
            application=app,
            default_team=self.team,
            team_ids=[str(self.team.team_id)],
            scope="read",
        )
        self.auth(self.viewer)
        with mock.patch("origin.search_engine.acl_dirty.mark_projects_dirty") as dirty:
            res = self.client.post(
                LEAVE_TEAM,
                {"team_id": str(self.team.team_id), "attendee_id": str(self.viewer.id)},
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.content)
        marked = {pid for call in dirty.call_args_list for pid in call.args[0]}
        self.assertIn(lonely.project_id, marked)
        connection.refresh_from_db()
        self.assertEqual(connection.team_ids, [])
        self.assertIsNotNone(connection.revoked_at)  # no team left: ended (MIP-3094)
        # Their open work stays in their name: leaving asks nothing about it.
        self.assertTrue(TaskMaster.objects.filter(assignee=self.viewer).exists())
