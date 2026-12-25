"""Tests for auto-registration of GitHub repo webhooks
(`services/github_webhooks.py`).

We mock the GitHub HTTP API to avoid real network calls. The
`get_valid_access_token` helper is mocked too so we don't need to set
up real Fernet-encrypted tokens in the test ConnectedAccount.
"""

from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings

from origin.models.common.user_models import (
    ConnectedAccount,
    GithubWebhookRegistration,
)
from origin.services.github_webhooks import (
    _events_synced_cache_key,
    ensure_repo_webhook,
    ensure_webhooks_for_links,
    parse_pr_url,
    parse_pr_url_full,
)

User = get_user_model()

# A registration already re-keyed (MIP-618), so the events-sync tests see
# only the events PATCH. The re-key itself is in test_github_webhook_secrets.
OWN_SECRET = {"secret": "own-secret", "accepts_shared_secret": False}


@override_settings(
    GITHUB_WEBHOOK_SECRET="test-secret",
    BACKEND_BASE_URL="https://api.example.com",
)
class TestEnsureRepoWebhook(TestCase):
    def setUp(self):
        # `_sync_existing_hook_events_if_needed` caches a "synced" flag
        # in Redis per (owner, repo, version). Clear between tests so a
        # prior test's cache hit doesn't suppress the sync path we're
        # asserting against.
        cache.clear()
        self.user = User.objects.create_user(
            username="hook-test",
            email="hook@test.com",
            password="testpass123",
            is_email_verified=True,
        )
        # ConnectedAccount with a placeholder encrypted token. We mock
        # the decrypt path so the value here is never actually used.
        self.account = ConnectedAccount.objects.create(
            user=self.user,
            provider="github",
            provider_user_id="123",
            scopes=["repo", "read:user", "user:email"],
            access_token_encrypted="placeholder",
        )

    def _mock_post(self, status_code=201, json_body=None):
        resp = MagicMock(spec=requests.Response)
        resp.status_code = status_code
        resp.ok = 200 <= status_code < 300
        resp.json.return_value = json_body or {}
        resp.text = ""
        return resp

    @patch("origin.services.github_webhooks.requests.post")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_a_link_no_repo_can_have_sends_nothing(self, _token, mock_post):
        mock_post.return_value = self._mock_post(201, {"id": 4242})
        links = [{"url": f"https://github.com/acme/{r}/pull/1"} for r in ("rocket#", "rocket?a=b")]
        ensure_webhooks_for_links(self.user, links, team_id=None)
        mock_post.assert_not_called()
        self.assertEqual(GithubWebhookRegistration.objects.count(), 0)

    # ── Happy path ────────────────────────────────────────────────

    @patch("origin.services.github_webhooks.requests.post")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_creates_registration_on_201(self, _token, mock_post):
        mock_post.return_value = self._mock_post(201, {"id": 4242})
        result = ensure_repo_webhook(self.user, "acme", "rocket")
        self.assertIsNotNone(result)
        self.assertEqual(result.hook_id, 4242)
        self.assertEqual(result.owner, "acme")
        self.assertEqual(result.repo, "rocket")
        self.assertEqual(result.registered_by, self.user)
        # POST hit the right URL with the right body shape.
        call = mock_post.call_args
        self.assertIn("/repos/acme/rocket/hooks", call.args[0])
        body = call.kwargs["json"]
        # All three event types must be requested — `pull_request` for
        # merges/state, the two comment events for PR-comment activity.
        # If you add an event type to the dispatcher, add it here too.
        self.assertEqual(
            sorted(body["events"]),
            sorted(["pull_request", "issue_comment", "pull_request_review_comment"]),
        )
        self.assertEqual(body["config"]["url"], "https://api.example.com/api/v2/github/webhook/")
        # The hook's own secret, not the shared one (MIP-618).
        self.assertEqual(body["config"]["secret"], result.secret)
        self.assertNotEqual(result.secret, "test-secret")
        self.assertFalse(result.accepts_shared_secret)

    @patch("origin.services.github_webhooks.requests.patch")
    @patch("origin.services.github_webhooks.requests.post")
    def test_short_circuits_when_already_registered(self, mock_post, mock_patch):
        existing = GithubWebhookRegistration.objects.create(
            owner="acme", repo="rocket", hook_id=999, registered_by=self.user, **OWN_SECRET
        )
        result = ensure_repo_webhook(self.user, "acme", "rocket")
        self.assertEqual(result.pk, existing.pk)
        # No POST — we don't need to register again.
        mock_post.assert_not_called()
        # The sync helper may issue a PATCH, but only when we can get a
        # valid token. In this test `get_valid_access_token` is not
        # mocked and the placeholder token decryption will fail, so the
        # helper bails before reaching PATCH. The assertion below is the
        # important contract: no second create-attempt.

    @patch("origin.services.github_webhooks.requests.patch")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_existing_registration_syncs_events_list(self, _token, mock_patch):
        # Setup: an old registration row exists from when our events list
        # was just ["pull_request"]. We need to PATCH GitHub to also
        # subscribe to issue_comment / pull_request_review_comment so
        # comment activity can flow.
        GithubWebhookRegistration.objects.create(
            owner="acme", repo="rocket", hook_id=999, registered_by=self.user, **OWN_SECRET
        )
        resp = MagicMock(spec=requests.Response)
        resp.ok = True
        resp.status_code = 200
        mock_patch.return_value = resp

        ensure_repo_webhook(self.user, "acme", "rocket")

        # PATCH hit the hook's specific URL with the full events list.
        mock_patch.assert_called_once()
        call = mock_patch.call_args
        self.assertIn("/repos/acme/rocket/hooks/999", call.args[0])
        self.assertEqual(
            sorted(call.kwargs["json"]["events"]),
            sorted(["pull_request", "issue_comment", "pull_request_review_comment"]),
        )

    @patch("origin.services.github_webhooks.requests.patch")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_events_sync_is_cached_after_success(self, _token, mock_patch):
        # Once a sync succeeds, repeated calls within the cache TTL must
        # not re-PATCH — webhook activity is best-effort and we don't
        # want it to be a per-task-save cost.
        GithubWebhookRegistration.objects.create(
            owner="acme", repo="rocket", hook_id=999, registered_by=self.user, **OWN_SECRET
        )
        resp = MagicMock(spec=requests.Response)
        resp.ok = True
        resp.status_code = 200
        mock_patch.return_value = resp

        ensure_repo_webhook(self.user, "acme", "rocket")
        self.assertEqual(mock_patch.call_count, 1)
        mock_patch.reset_mock()
        ensure_repo_webhook(self.user, "acme", "rocket")
        self.assertEqual(mock_patch.call_count, 0)  # cached, no second PATCH

    @patch("origin.services.github_webhooks.requests.patch")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_events_sync_not_cached_on_failure(self, _token, mock_patch):
        # If GitHub rejects the PATCH (403, etc.), don't cache the "synced"
        # flag — let the next call try again in case admin perms were
        # subsequently granted.
        GithubWebhookRegistration.objects.create(
            owner="acme", repo="rocket", hook_id=999, registered_by=self.user, **OWN_SECRET
        )
        bad = MagicMock(spec=requests.Response)
        bad.ok = False
        bad.status_code = 403
        bad.text = ""
        mock_patch.return_value = bad

        ensure_repo_webhook(self.user, "acme", "rocket")
        ensure_repo_webhook(self.user, "acme", "rocket")
        # Two calls — failure didn't poison the retry path.
        self.assertEqual(mock_patch.call_count, 2)

    # ── Failure paths (all should return None silently) ───────────

    @patch("origin.services.github_webhooks.requests.post")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_returns_none_on_403_no_admin(self, _token, mock_post):
        mock_post.return_value = self._mock_post(403)
        result = ensure_repo_webhook(self.user, "acme", "rocket")
        self.assertIsNone(result)
        self.assertEqual(GithubWebhookRegistration.objects.count(), 0)

    @patch("origin.services.github_webhooks.requests.post")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_returns_none_on_404_no_access(self, _token, mock_post):
        mock_post.return_value = self._mock_post(404)
        result = ensure_repo_webhook(self.user, "acme", "private")
        self.assertIsNone(result)

    @patch("origin.services.github_webhooks.requests.post")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_returns_none_on_401_bad_token(self, _token, mock_post):
        mock_post.return_value = self._mock_post(401)
        result = ensure_repo_webhook(self.user, "acme", "rocket")
        self.assertIsNone(result)

    @patch("origin.services.github_webhooks.requests.post")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_returns_none_on_network_error(self, _token, mock_post):
        mock_post.side_effect = requests.ConnectionError("timeout")
        result = ensure_repo_webhook(self.user, "acme", "rocket")
        self.assertIsNone(result)

    @override_settings(FIELD_ENCRYPTION_KEYS=[])
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_returns_none_without_an_encryption_key(self, _token):
        # The hook's secret is stored encrypted: without a key, a hook
        # created on GitHub could never be verified (MIP-618). The token
        # is patched so the check under test, not its decrypt, stops it.
        with patch("origin.services.github_webhooks.requests.post") as mock_post:
            result = ensure_repo_webhook(self.user, "acme", "rocket")
            self.assertIsNone(result)
            mock_post.assert_not_called()

    def test_returns_none_when_user_has_no_github_account(self):
        other = User.objects.create_user(
            username="no-github",
            email="no-github@test.com",
            password="x",
            is_email_verified=True,
        )
        with patch("origin.services.github_webhooks.requests.post") as mock_post:
            result = ensure_repo_webhook(other, "acme", "rocket")
            self.assertIsNone(result)
            mock_post.assert_not_called()

    # ── 422 / adopt-existing-hook path ────────────────────────────

    @patch("origin.services.github_webhooks.requests.patch")
    @patch("origin.services.github_webhooks.requests.get")
    @patch("origin.services.github_webhooks.requests.post")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_422_adopts_existing_hook_pointing_at_us(self, _token, mock_post, mock_get, mock_patch):
        # GitHub says "you already have a hook on this repo" — we list
        # the hooks, find ours by URL, and store its id.
        mock_post.return_value = self._mock_post(422)
        mock_patch.return_value = self._mock_post(200)
        list_resp = MagicMock(spec=requests.Response)
        list_resp.ok = True
        list_resp.json.return_value = [
            {"id": 111, "config": {"url": "https://something-else.com/hook"}},
            {
                "id": 222,
                "config": {"url": "https://api.example.com/api/v2/github/webhook/"},
            },
        ]
        mock_get.return_value = list_resp
        result = ensure_repo_webhook(self.user, "acme", "rocket")
        self.assertIsNotNone(result)
        self.assertEqual(result.hook_id, 222)

    @patch("origin.services.github_webhooks.requests.get")
    @patch("origin.services.github_webhooks.requests.post")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_422_returns_none_if_no_matching_hook(self, _token, mock_post, mock_get):
        mock_post.return_value = self._mock_post(422)
        list_resp = MagicMock(spec=requests.Response)
        list_resp.ok = True
        list_resp.json.return_value = [
            {"id": 111, "config": {"url": "https://something-else.com/hook"}},
        ]
        mock_get.return_value = list_resp
        result = ensure_repo_webhook(self.user, "acme", "rocket")
        self.assertIsNone(result)

    def _adopt(self, events, mock_post, mock_get):
        mock_post.return_value = self._mock_post(422)
        mock_get.return_value = self._mock_post(
            200,
            [
                {
                    "id": 333,
                    "events": events,
                    "config": {"url": "https://api.example.com/api/v2/github/webhook/"},
                }
            ],
        )
        return ensure_repo_webhook(self.user, "acme", "rocket")

    @patch("origin.services.github_webhooks.requests.patch")
    @patch("origin.services.github_webhooks.requests.get")
    @patch("origin.services.github_webhooks.requests.post")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_adopted_hand_made_hook_has_its_events_fixed(
        self, _token, mock_post, mock_get, mock_patch
    ):
        """MIP-709: a hook added in GitHub's settings page drifted —
        `push` it doesn't need, no `issue_comment`. Adopting it brings its
        events in line at once, even past a stale "synced" flag left by an
        earlier registration of the same repo."""
        cache.set(_events_synced_cache_key("acme", "rocket"), "1")
        mock_patch.return_value = self._mock_post(200)
        result = self._adopt(["push", "pull_request"], mock_post, mock_get)
        self.assertEqual(result.hook_id, 333)
        # The events fix, then the re-key (test_github_webhook_secrets).
        self.assertEqual(mock_patch.call_count, 2)
        events = mock_patch.call_args_list[0]
        self.assertIn("/repos/acme/rocket/hooks/333", events.args[0])
        self.assertEqual(
            sorted(events.kwargs["json"]["events"]),
            ["issue_comment", "pull_request", "pull_request_review_comment"],
        )

    @patch("origin.services.github_webhooks.requests.patch")
    @patch("origin.services.github_webhooks.requests.get")
    @patch("origin.services.github_webhooks.requests.post")
    @patch("origin.services.github_webhooks.get_valid_access_token", return_value="ghp_xx")
    def test_adopted_hook_already_in_line_is_not_patched(
        self, _token, mock_post, mock_get, mock_patch
    ):
        mock_patch.return_value = self._mock_post(200)
        result = self._adopt(
            ["pull_request_review_comment", "pull_request", "issue_comment"], mock_post, mock_get
        )
        self.assertEqual(result.hook_id, 333)
        # Only the re-key: its events are left alone.
        self.assertEqual([c.args[0].endswith("/config") for c in mock_patch.call_args_list], [True])


@override_settings(
    GITHUB_WEBHOOK_SECRET="test-secret",
    BACKEND_BASE_URL="https://api.example.com",
)
class TestEnsureWebhooksForLinks(TestCase):
    """The fan-out helper that drives the integration from the task POST/PUT
    handler: walks a task's `links`, dedupes by (owner, repo), calls
    `ensure_repo_webhook` once per unique repo."""

    def setUp(self):
        self.user = User.objects.create_user(
            username="fan-out",
            email="fan@test.com",
            password="x",
            is_email_verified=True,
        )

    @patch("origin.services.github_webhooks.ensure_repo_webhook")
    def test_skips_non_pr_links(self, mock_ensure):
        links = [
            {"id": "1", "url": "https://example.com/blog", "title": "blog", "isGitHub": False},
            {
                "id": "2",
                "url": "https://github.com/acme/rocket",
                "title": "repo",
                "isGitHub": True,
            },
            {
                "id": "3",
                "url": "https://github.com/acme/rocket/issues/5",
                "title": "issue",
                "isGitHub": True,
            },
        ]
        ensure_webhooks_for_links(self.user, links, team_id=None)
        mock_ensure.assert_not_called()

    @patch("origin.services.github_webhooks.ensure_repo_webhook")
    def test_dedupes_by_owner_repo(self, mock_ensure):
        links = [
            {
                "id": "1",
                "url": "https://github.com/acme/rocket/pull/1",
                "title": "x",
                "isGitHub": True,
            },
            {
                "id": "2",
                "url": "https://github.com/acme/rocket/pull/2",
                "title": "y",
                "isGitHub": True,
            },
            {
                "id": "3",
                "url": "https://github.com/acme/other/pull/9",
                "title": "z",
                "isGitHub": True,
            },
        ]
        ensure_webhooks_for_links(self.user, links, team_id=None)
        self.assertEqual(mock_ensure.call_count, 2)
        called_with = {call.args[1:] for call in mock_ensure.call_args_list}
        self.assertEqual(called_with, {("acme", "rocket"), ("acme", "other")})

    @patch(
        "origin.services.github_webhooks.ensure_repo_webhook",
        side_effect=RuntimeError("boom"),
    )
    def test_swallows_exceptions_per_repo(self, mock_ensure):
        # Even if one repo's call raises, the others still get tried.
        links = [
            {"id": "1", "url": "https://github.com/a/b/pull/1", "title": "x", "isGitHub": True},
            {"id": "2", "url": "https://github.com/c/d/pull/2", "title": "y", "isGitHub": True},
        ]
        # Should not raise.
        ensure_webhooks_for_links(self.user, links, team_id=None)
        self.assertEqual(mock_ensure.call_count, 2)

    def test_handles_non_list_input(self):
        # Defensive: task.links can be None or some garbage shape.
        ensure_webhooks_for_links(self.user, None, team_id=None)
        ensure_webhooks_for_links(self.user, "not a list", team_id=None)
        ensure_webhooks_for_links(self.user, {"some": "dict"}, team_id=None)
        # No assertion — just confirming nothing raises.


class TestParsePrUrl(TestCase):
    def test_valid_url(self):
        self.assertEqual(
            parse_pr_url("https://github.com/acme/rocket/pull/42"),
            ("acme", "rocket"),
        )

    def test_valid_url_with_trailing_slash(self):
        self.assertEqual(
            parse_pr_url("https://github.com/acme/rocket/pull/42/"),
            ("acme", "rocket"),
        )

    def test_non_pr_url_rejected(self):
        self.assertIsNone(parse_pr_url("https://github.com/acme/rocket"))
        self.assertIsNone(parse_pr_url("https://github.com/acme/rocket/issues/42"))
        self.assertIsNone(parse_pr_url("github.com/acme/rocket/pull/42"))
        self.assertIsNone(parse_pr_url(""))
        self.assertIsNone(parse_pr_url(None))
        self.assertIsNone(parse_pr_url(42))

    def test_only_names_github_can_have_are_taken(self):
        for owner, repo in (
            ("acme", "rocket#"),
            ("acme", "rocket?x=1"),
            ("acme", "rocket%2Fhooks"),
            ("acme", "rocket\\"),
            ("acme", "rocket\n"),
            ("acme", "rocket name"),
            ("acme", ".."),
            ("acme", "."),
            ("..", "rocket"),
            ("acme?", "rocket"),
            ("a" * 40, "rocket"),
            ("acme", "r" * 101),
        ):
            url = f"https://github.com/{owner}/{repo}/pull/42"
            with self.subTest(url=url):
                self.assertIsNone(parse_pr_url(url))
                self.assertIsNone(parse_pr_url_full(url))
        self.assertIsNone(parse_pr_url("https://github.com/acme/rocket/pull/42\n"))
        self.assertEqual(
            parse_pr_url_full("https://github.com/acme-inc/rocket.js_2/pull/42"),
            ("acme-inc", "rocket.js_2", 42),
        )
