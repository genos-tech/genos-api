"""Shared test base class with common fixtures and auth helpers."""

from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.services import webhook_enqueue

User = get_user_model()


class BaseAPITestCase(TestCase):
    """Base test case that creates common fixtures used across API tests.

    Fixtures created in setUp:
        - self.user: primary test user (email=test@example.com)
        - self.user2: secondary test user (email=other@example.com)
        - self.team: a team owned by self.user
        - TeamMembers rows linking both users to the team
        - self.client: an APIClient instance (unauthenticated by default)
    """

    def setUp(self):
        # No test starts inside, or leaves behind, a request. The agent "ask" views stream their
        # answer, and a test that does not read the whole stream never sees `request_finished`,
        # so this thread's request context (`webhook_enqueue._held`) stays open. The NEXT test's
        # task events are then held in that dead context and never queued, in whichever shard
        # and worker it lands: `test_milestone_move_queries` failed for it in CI.
        webhook_enqueue._held.set(None)
        self.addCleanup(webhook_enqueue._held.set, None)
        # A folder move re-indexes the moved notes, which embeds them through the real OpenAI API
        # (MIP-1776). Stub the refresh for every test of this base; a test of the refresh patches
        # it again (or its own layer) and takes precedence.
        refresh = mock.patch("origin.views.utils.personal_note_move.refresh_personal_notes")
        refresh.start()
        self.addCleanup(refresh.stop)
        self.client = APIClient()
        # The owner email for a new key/webhook/app runs on a background thread (MIP-2290); a
        # thread cannot see a test's uncommitted rows, so tests run it inline.
        spawn = mock.patch("origin.services.credential_alert._spawn", side_effect=lambda job: job())
        spawn.start()
        self.addCleanup(spawn.stop)
        # An API key, a webhook and an AI-app connection ask for the password again (MIP-2240).
        # Tests of other behaviour sign in without that extra step; `test_recent_auth` turns it on
        # (`recent_auth_gate = True`) and is where the gate itself is pinned.
        if not getattr(self, "recent_auth_gate", False):
            gate = mock.patch("origin.services.recent_auth.required_for", return_value=False)
            gate.start()
            self.addCleanup(gate.stop)

        self.user = User.objects.create_user(
            username="testuser",
            email="test@example.com",
            password="testpass123",
        )
        self.user2 = User.objects.create_user(
            username="otheruser",
            email="other@example.com",
            password="otherpass123",
        )

        self.team = TeamMaster.objects.create(
            team_name="Test Team",
            team_email="team@example.com",
            owner=self.user,
        )

        TeamMembers.objects.create(team=self.team, attendee=self.user)
        TeamMembers.objects.create(team=self.team, attendee=self.user2)

    # ------------------------------------------------------------------
    # Auth helpers
    # ------------------------------------------------------------------

    def get_access_token(self, user=None):
        """Return a JWT access token string for the given user (defaults to self.user)."""
        user = user or self.user
        refresh = RefreshToken.for_user(user)
        return str(refresh.access_token)

    def authenticate(self, user=None):
        """Set Bearer credentials on self.client for the given user."""
        token = self.get_access_token(user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def unauthenticate(self):
        """Clear any credentials from self.client."""
        self.client.credentials()

    def download_account(self, user=None, **extra):
        """The account download, with the proof of a password typed just now."""
        from origin.services import recent_auth

        proof = recent_auth.issue(user or self.user, by=recent_auth.BY_PASSWORD)
        return self.client.post(
            "/api/v2/user/account/export/", {"recent_auth_token": proof}, format="json", **extra
        )
