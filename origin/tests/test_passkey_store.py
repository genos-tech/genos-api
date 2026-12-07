"""Passkey storage foundation (MIP-2980): settings derivation, the switch, challenge store, rules."""

from datetime import timedelta
from unittest import mock

from django.core.cache import caches
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from origin.models.common.passkey_models import UserPasskey, WebAuthnUserHandle
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.user_models import CustomUser
from origin.services import passkey_challenges, passkeys
from origin.services.throttles import CacheDown


class RelyingPartyDerivationTests(SimpleTestCase):
    @override_settings(FRONTEND_BASE_URL="https://genosai.dev")
    def test_production(self):
        self.assertEqual(passkeys.rp_id(), "genosai.dev")
        self.assertEqual(passkeys.expected_origins(), ["https://genosai.dev"])

    @override_settings(FRONTEND_BASE_URL="http://localhost:3000/")
    def test_local_keeps_port_and_http(self):
        self.assertEqual(passkeys.rp_id(), "localhost")
        self.assertEqual(passkeys.expected_origins(), ["http://localhost:3000"])

    @override_settings(FRONTEND_BASE_URL="https://GenosAI.dev/some/path?x=1")
    def test_path_and_case_dropped(self):
        self.assertEqual(passkeys.rp_id(), "genosai.dev")
        self.assertEqual(passkeys.expected_origins(), ["https://genosai.dev"])

    @override_settings(FRONTEND_BASE_URL="not a url")
    def test_unusable_url_is_an_error_not_a_guess(self):
        with self.assertRaises(ValueError):
            passkeys.rp_id()


class SwitchTests(SimpleTestCase):
    def test_off_by_default(self):
        self.assertFalse(passkeys.enabled())

    @override_settings(PASSKEYS_ENABLED=True)
    def test_on(self):
        self.assertTrue(passkeys.enabled())


class CounterTests(SimpleTestCase):
    def test_zero_both_sides_allowed(self):
        self.assertTrue(passkeys.check_counter(0, 0))

    def test_synced_stored_zero_allows_anything(self):
        self.assertTrue(passkeys.check_counter(0, 7))
        self.assertFalse(passkeys.check_counter(7, 0))

    def test_forward_allowed(self):
        self.assertTrue(passkeys.check_counter(5, 6))

    def test_equal_or_backwards_refused(self):
        self.assertFalse(passkeys.check_counter(5, 5))
        self.assertFalse(passkeys.check_counter(5, 4))


class LabelTests(SimpleTestCase):
    def test_default_label_from_user_agent(self):
        iphone = (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
        )
        mac_chrome = (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
        )
        win_edge = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0"
        )
        self.assertEqual(passkeys.default_label(iphone), "iPhone · Safari")
        self.assertEqual(passkeys.default_label(mac_chrome), "Mac · Chrome")
        self.assertEqual(passkeys.default_label(win_edge), "Windows · Edge")
        self.assertEqual(passkeys.default_label(""), "Passkey")
        self.assertEqual(passkeys.default_label(None), "Passkey")

    def test_clean_label(self):
        self.assertEqual(passkeys.clean_label("  My phone "), "My phone")
        self.assertIsNone(passkeys.clean_label("   "))
        self.assertIsNone(passkeys.clean_label("x" * 65))
        self.assertEqual(passkeys.clean_label("x" * 64), "x" * 64)
        self.assertIsNone(passkeys.clean_label("bad\x00name"))
        self.assertIsNone(passkeys.clean_label("line\nbreak"))
        for sneaky in ("a\u202eb", "a\u200bb", "a\u2028b"):
            self.assertIsNone(passkeys.clean_label(sneaky), sneaky)
        self.assertIsNone(passkeys.clean_label(None))
        self.assertIsNone(passkeys.clean_label(5))


class ChallengeStoreTests(SimpleTestCase):
    def setUp(self):
        caches["default"].clear()

    def test_round_trip_single_use(self):
        c = passkey_challenges.issue("signin")
        self.assertEqual(len(c.challenge), 32)
        self.assertEqual(passkey_challenges.consume(c.challenge_id, "signin"), c.challenge)
        self.assertIsNone(passkey_challenges.consume(c.challenge_id, "signin"))

    def test_challenges_are_random(self):
        a, b = passkey_challenges.issue("signin"), passkey_challenges.issue("signin")
        self.assertNotEqual(a.challenge, b.challenge)
        self.assertNotEqual(a.challenge_id, b.challenge_id)

    def test_wrong_purpose_refused_and_burnt(self):
        c = passkey_challenges.issue("register", user_id="u1")
        self.assertIsNone(passkey_challenges.consume(c.challenge_id, "signin", "u1"))
        self.assertIsNone(passkey_challenges.consume(c.challenge_id, "register", "u1"))

    def test_wrong_user_refused(self):
        c = passkey_challenges.issue("register", user_id="u1")
        self.assertIsNone(passkey_challenges.consume(c.challenge_id, "register", "u2"))

    def test_user_bound_challenge_needs_a_user(self):
        c = passkey_challenges.issue("reauth", user_id="u1")
        self.assertIsNone(passkey_challenges.consume(c.challenge_id, "reauth"))

    def test_anonymous_challenge_is_not_spendable_as_a_user_one(self):
        c = passkey_challenges.issue("signin")
        self.assertIsNone(passkey_challenges.consume(c.challenge_id, "signin", "u1"))

    def test_expired(self):
        c = passkey_challenges.issue("signin")
        caches["default"].delete(passkey_challenges._key(c.challenge_id))
        self.assertIsNone(passkey_challenges.consume(c.challenge_id, "signin"))

    def test_ttl_is_five_minutes(self):
        with mock.patch.object(caches["default"].__class__, "add", return_value=True) as add:
            passkey_challenges.issue("signin")
        self.assertEqual(add.call_args.args[2], 300)

    def test_unknown_and_malformed_ids(self):
        for bad in (None, "", "nope", 5, "x" * 500):
            self.assertIsNone(passkey_challenges.consume(bad, "signin"))

    def test_unknown_purpose_cannot_be_issued(self):
        with self.assertRaises(ValueError):
            passkey_challenges.issue("anything")

    def test_cache_down_on_issue_fails_closed(self):
        with mock.patch.object(passkey_challenges, "throttle_cache", side_effect=CacheDown):
            with self.assertRaises(passkey_challenges.ChallengeStoreUnavailable):
                passkey_challenges.issue("signin")

    def test_cache_down_on_consume_fails_closed(self):
        c = passkey_challenges.issue("signin")
        with mock.patch.object(passkey_challenges, "throttle_cache", side_effect=OSError):
            with self.assertRaises(passkey_challenges.ChallengeStoreUnavailable):
                passkey_challenges.consume(c.challenge_id, "signin")

    def test_two_racing_consumers_only_one_wins(self):
        c = passkey_challenges.issue("signin")
        cache = caches["default"]
        real_delete = cache.delete
        # The loser read the value before the winner deleted it, then its own delete finds nothing.
        with mock.patch.object(type(cache), "delete", side_effect=[False]):
            self.assertIsNone(passkey_challenges.consume(c.challenge_id, "signin"))
        real_delete(passkey_challenges._key(c.challenge_id))


class PasskeyModelTests(TestCase):
    def setUp(self):
        self.user = CustomUser.objects.create_user(
            username="pk-user", email="pk-user@example.com", password="correct-horse-battery"
        )
        self.other = CustomUser.objects.create_user(
            username="pk-other", email="pk-other@example.com", password="correct-horse-battery"
        )

    def _make(self, user, cred=b"cred-1", **kw):
        return UserPasskey.objects.create(
            user=user, credential_id=cred, public_key=b"pub", label="Mac · Chrome", **kw
        )

    def test_credential_id_is_unique_across_accounts(self):
        self._make(self.user)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._make(self.other)

    def test_str_never_shows_credential_material(self):
        pk = self._make(self.user, cred=b"secret-credential-id")
        text = str(pk)
        self.assertNotIn("secret-credential-id", text)
        self.assertNotIn("Mac", text)
        self.assertIn(str(pk.id), text)

    def test_user_handle_unique_and_one_per_user(self):
        WebAuthnUserHandle.objects.create(user=self.user, handle=b"h" * 32)
        with self.assertRaises(IntegrityError), transaction.atomic():
            WebAuthnUserHandle.objects.create(user=self.other, handle=b"h" * 32)
        with self.assertRaises(IntegrityError), transaction.atomic():
            WebAuthnUserHandle.objects.create(user=self.user, handle=b"g" * 32)

    def test_deleting_the_user_deletes_the_rows(self):
        self._make(self.user)
        WebAuthnUserHandle.objects.create(user=self.user, handle=b"h" * 32)
        self.user.delete()
        self.assertEqual(UserPasskey.objects.count(), 0)
        self.assertEqual(WebAuthnUserHandle.objects.count(), 0)

    def test_limit_is_twenty(self):
        self.assertEqual(passkeys.MAX_PASSKEYS_PER_USER, 20)
        for i in range(19):
            self._make(self.user, cred=f"c{i}".encode())
        self.assertTrue(passkeys.can_add(self.user))
        self._make(self.user, cred=b"c19")
        self.assertFalse(passkeys.can_add(self.user))
        self.assertTrue(passkeys.can_add(self.other))

    def test_last_used_written_at_most_once_a_minute(self):
        pk = self._make(self.user)
        t0 = timezone.now()
        self.assertTrue(passkeys.touch_last_used(pk, now=t0))
        self.assertFalse(passkeys.touch_last_used(pk, now=t0 + timedelta(seconds=30)))
        pk.refresh_from_db()
        self.assertEqual(pk.last_used_at, t0)
        self.assertTrue(passkeys.touch_last_used(pk, now=t0 + timedelta(seconds=61)))

    def test_new_security_actions_exist(self):
        for value in (
            "passkey.added",
            "passkey.removed",
            "passkey.renamed",
            "passkey.suspended",
            "passkey.reauth",
            "passkey.resumed",
        ):
            self.assertIn(value, SecurityAction.values)
