"""Rows that grant or describe access do not outlive their purpose (MIP-3094)."""

from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.utils import timezone
from oauth2_provider.models import Application, RefreshToken
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from origin.models.common.api_key_models import ApiKey
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.services.mcp_connections import prune_left_teams
from origin.services.team_membership import revoke_team_api_keys
from origin.tests.test_base import BaseAPITestCase


class OutstandingTokenPruneTests(BaseAPITestCase):
    def token(self, jti, days_since_expiry, blacklisted=False):
        row = OutstandingToken.objects.create(
            user=self.user,
            jti=jti,
            token=f"t-{jti}",
            expires_at=timezone.now() - timedelta(days=days_since_expiry),
        )
        if blacklisted:
            BlacklistedToken.objects.create(token=row)
        return row

    def run_cmd(self, *args):
        out = StringIO()
        call_command("prune_housekeeping", "--only", "jwt_outstanding", *args, stdout=out)
        return out.getvalue()

    def test_only_rows_long_expired_go_with_their_blacklist_rows(self):
        self.token("old", 31)
        self.token("old-listed", 90, blacklisted=True)
        self.token("recent", 29)
        self.token("live", -3)
        self.token("live-listed", -3, blacklisted=True)

        self.assertIn("jwt_outstanding: would delete 2", self.run_cmd())
        self.assertEqual(OutstandingToken.objects.count(), 5)

        self.run_cmd("--apply")
        self.assertEqual(
            set(OutstandingToken.objects.values_list("jti", flat=True)),
            {"recent", "live", "live-listed"},
        )
        self.assertEqual(
            list(BlacklistedToken.objects.values_list("token__jti", flat=True)), ["live-listed"]
        )
        self.assertIn("jwt_outstanding: would delete 0", self.run_cmd())


class ConnectionWithNoTeamLeftTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        app = Application.objects.create(
            client_id="c1",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/cb",
            name="c1",
        )
        self.other = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.user2
        )
        self.membership = TeamMembers.objects.create(team=self.other, attendee=self.user)
        self.connection = McpConnection.objects.create(
            user=self.user,
            application=app,
            default_team=self.other,
            team_ids=[str(self.other.team_id)],
            scope="write",
        )
        RefreshToken.objects.create(user=self.user, application=app, token="r-1")

    def leave(self):
        TeamMembers.objects.filter(pk=self.membership.pk).update(is_deleted=True)

    def test_it_is_revoked_with_its_tokens(self):
        self.leave()
        self.assertTrue(prune_left_teams(self.connection))
        self.connection.refresh_from_db()
        self.assertIsNotNone(self.connection.revoked_at)
        self.assertEqual(self.connection.team_ids, [])
        self.assertFalse(RefreshToken.objects.filter(token="r-1", revoked__isnull=True).exists())
        event = SecurityEvent.objects.get(action=SecurityAction.MCP_DISCONNECTED)
        self.assertEqual(event.metadata["reason"], "left_team")

    def test_a_member_still_keeps_it(self):
        self.assertFalse(prune_left_teams(self.connection))
        self.connection.refresh_from_db()
        self.assertIsNone(self.connection.revoked_at)


class TeamKeyRevokeRecordTests(BaseAPITestCase):
    def key(self, n, team):
        return ApiKey.objects.create(
            user=self.user, team=team, name=f"k{n}", key_hash=str(n) * 64, prefix=f"gnos_{n}"
        )

    def test_each_team_key_gets_its_own_event_and_personal_keys_stay(self):
        first, second = self.key(1, self.team), self.key(2, self.team)
        personal = self.key(3, None)

        self.assertEqual(revoke_team_api_keys(self.team.team_id, self.user.pk), 2)

        events = SecurityEvent.objects.filter(action=SecurityAction.API_KEY_REVOKED)
        self.assertEqual(
            sorted(e.target_id for e in events), sorted([str(first.id), str(second.id)])
        )
        self.assertEqual({e.metadata["by"] for e in events}, {"left_team"})
        self.assertEqual({str(e.team_id) for e in events}, {str(self.team.team_id)})
        personal.refresh_from_db()
        self.assertIsNone(personal.revoked_at)

        self.assertEqual(revoke_team_api_keys(self.team.team_id, self.user.pk), 0)
        self.assertEqual(events.count(), 2)
