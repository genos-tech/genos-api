"""A refused Google or GitHub sign-in names every way that works (MIP-3550).

`primary` still names the way the account was made, as before, so an older web client reads the
same answer. `also` adds the connected accounts that would pass the sign-in rules. Who may sign
in is not changed here: each test that names a way also signs in with it.
"""

from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from origin.models.common.mfa_models import UserMFA
from origin.models.common.user_models import ConnectedAccount
from origin.services.oauth.base import ProviderProfile, TokenResponse
from origin.tests.app_signin_client import Attempt
from origin.tests.test_app_signin import FRONTEND, _Base, _query
from origin.views.common.oauth_views import OAuthCallbackView

User = get_user_model()

OWN = "person@example.com"
TOKENS = TokenResponse(
    access_token="tok",
    refresh_token=None,
    expires_in_seconds=3600,
    granted_scopes=["openid", "email", "profile"],
)


def _connected(user, provider, sub, email, **kwargs):
    return ConnectedAccount.objects.create(
        user=user,
        provider=provider,
        provider_user_id=sub,
        provider_email=email,
        access_token_encrypted="placeholder",
        **kwargs,
    )


@override_settings(FRONTEND_BASE_URL="https://app.test")
class WebRefusalNamesEveryWayTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="Person", email=OWN, password="pw-123456-long"
        )

    def _made_with(self, provider, sub="signup-sub"):
        self.user.primary_auth_provider = provider
        self.user.set_unusable_password()
        self.user.save()
        _connected(self.user, provider, sub, OWN, is_login_identity=True)

    def _answer(self, provider, sub="stranger-sub", email=OWN, verified=True):
        response = OAuthCallbackView()._handle_login(
            request=RequestFactory().get("/"),
            provider_name=provider,
            profile=ProviderProfile(
                provider_user_id=sub,
                email=email,
                display_name="P",
                email_verified=verified,
            ),
            token_response=TOKENS,
            next_path="/workspace",
        )
        return {k: v[0] for k, v in parse_qs(urlparse(response.url).query).items()}

    def _signs_in(self, provider, sub, email=OWN):
        self.assertEqual(self._answer(provider, sub=sub, email=email), {})

    def test_password_only(self):
        self.assertEqual(self._answer("github"), {"error": "email_in_use", "primary": "email"})
        self.assertEqual(self._answer("google"), {"error": "email_in_use", "primary": "email"})

    def test_google_only(self):
        self._made_with("google")
        self.assertEqual(self._answer("github"), {"error": "email_in_use", "primary": "google"})

    def test_password_with_google_of_the_same_address(self):
        _connected(self.user, "google", "g-own", OWN.upper())
        self.assertEqual(
            self._answer("github"),
            {"error": "email_in_use", "primary": "email", "also": "google"},
        )
        self._signs_in("google", "g-own")

    def test_password_with_github_of_the_same_address(self):
        _connected(self.user, "github", "gh-own", OWN)
        self.assertEqual(
            self._answer("google"),
            {"error": "email_in_use", "primary": "email", "also": "github"},
        )
        self._signs_in("github", "gh-own")

    def test_made_with_google_and_github_of_the_same_address(self):
        self._made_with("google")
        _connected(self.user, "github", "gh-own", OWN)
        # Another Google identity carrying the same address: Google is already the first way.
        self.assertEqual(
            self._answer("google"),
            {"error": "email_in_use", "primary": "google", "also": "github"},
        )
        self._signs_in("github", "gh-own")

    def test_made_with_github_and_google_of_the_same_address(self):
        self._made_with("github")
        _connected(self.user, "google", "g-own", OWN)
        self.assertEqual(
            self._answer("github"), {"error": "email_in_use", "primary": "github", "also": "google"}
        )
        self._signs_in("google", "g-own")

    def test_a_calendar_account_of_another_address_is_not_named(self):
        _connected(self.user, "google", "g-work", "work@elsewhere.example")
        answer = self._answer("github")
        self.assertEqual(answer, {"error": "email_in_use", "primary": "email"})
        self.assertNotIn("elsewhere", str(answer))

    def test_a_connection_with_no_stored_address_is_not_named(self):
        _connected(self.user, "google", "g-unknown", None)
        self.assertEqual(self._answer("github"), {"error": "email_in_use", "primary": "email"})

    def test_an_address_the_account_has_since_left_is_not_named(self):
        _connected(self.user, "google", "g-old", OWN)
        self.user.email = "moved@example.com"
        self.user.save()
        self.assertEqual(
            self._answer("github", email="moved@example.com"),
            {"error": "email_in_use", "primary": "email"},
        )

    def test_the_provider_just_refused_is_not_offered_again(self):
        # The identity on screen carries the address, so a stored row of the same provider that
        # also claims it is out of date.
        _connected(self.user, "github", "gh-stale", OWN)
        self.assertEqual(self._answer("github"), {"error": "email_in_use", "primary": "email"})

    def test_a_github_app_connection_is_not_a_way_to_sign_in(self):
        _connected(self.user, "github_app", "app-1", OWN)
        self.assertEqual(self._answer("google"), {"error": "email_in_use", "primary": "email"})

    def test_two_factor_leaves_only_the_password(self):
        _connected(self.user, "google", "g-own", OWN)
        UserMFA.objects.create(user=self.user, secret_encrypted="x", confirmed_at=timezone.now())
        self.assertEqual(self._answer("github"), {"error": "email_in_use", "primary": "email"})
        self.assertEqual(
            self._answer("google", sub="g-own"),
            {"error": "mfa_password_only"},
        )

    def test_an_unfinished_two_factor_setup_changes_nothing(self):
        _connected(self.user, "google", "g-own", OWN)
        UserMFA.objects.create(user=self.user, secret_encrypted="x")
        self.assertEqual(self._answer("github").get("also"), "google")

    def test_a_suspended_account_is_told_nothing_more(self):
        _connected(self.user, "google", "g-own", OWN)
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self._answer("github"), {"error": "email_in_use", "primary": "email"})

    def test_an_unverified_address_learns_nothing(self):
        _connected(self.user, "google", "g-own", OWN)
        self.assertEqual(self._answer("github", verified=False), {"error": "email_not_verified"})

    def test_a_connected_identity_of_another_address_is_told_what_it_was_told_before(self):
        # A colleague's calendar account: it is connected here, but its owner has not shown that
        # the account's address is theirs, so nothing is added.
        _connected(self.user, "google", "g-colleague", "colleague@example.com")
        _connected(self.user, "github", "gh-own", OWN)
        self.assertEqual(
            self._answer("google", sub="g-colleague", email="colleague@example.com"),
            {"error": "not_a_login_account", "primary": "email"},
        )
        self.assertEqual(
            self._answer("google", sub="g-colleague", verified=False),
            {"error": "not_a_login_account", "primary": "email"},
        )

    def test_naming_reads_only_this_accounts_connections(self):
        other = User.objects.create_user(
            username="Other", email="other@example.com", password="pw-123456-long"
        )
        _connected(other, "google", "g-other", OWN)
        self.assertEqual(self._answer("github"), {"error": "email_in_use", "primary": "email"})


class AppPageNamesEveryWayTests(_Base):
    """The same answer on the browser page of the apps."""

    def _refused_page(self):
        self.provider.person = ("gh-stranger", OWN, True)
        state = _query(self.start(Attempt(), provider="github")["Location"])["state"]
        return self.callback(state, provider="github")["Location"]

    def test_the_page_is_told_every_way(self):
        ConnectedAccount.objects.filter(user=self.user).delete()
        _connected(self.user, "google", "g-own", OWN)
        url = self._refused_page()
        self.assertTrue(url.startswith(f"{FRONTEND}/oauth/app?"), url)
        self.assertEqual(
            _query(url), {"error": "email_in_use", "primary": "email", "also": "google"}
        )

    def test_nothing_is_added_when_there_is_one_way(self):
        ConnectedAccount.objects.filter(user=self.user).delete()
        self.assertEqual(
            _query(self._refused_page()), {"error": "email_in_use", "primary": "email"}
        )
