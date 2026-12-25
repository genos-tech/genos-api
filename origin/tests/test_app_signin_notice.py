"""The "New sign-in" mail for a sign-in in the phone app (MIP-3850)."""

from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from origin.models.common.known_browser_models import KnownBrowser
from origin.models.common.mfa_models import UserMFA
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.models.common.user_models import ConnectedAccount
from origin.services import credential_alert, crypto, signin_notice, totp
from origin.services.security_events import record_security_event
from origin.tests import test_app_session, test_app_signin
from origin.tests.app_signin_client import PHONE, Attempt
from origin.tests.test_passkey_signin import PasskeySigninBase

PHONE_SENTENCE = "in the Genos app on a phone:"


class _Mail:
    """Mails are sent at once, and each request's after-commit work runs."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        spawn = mock.patch.object(credential_alert, "_spawn", lambda job: job())
        spawn.start()
        self.addCleanup(spawn.stop)
        mail.outbox = []

    def run_committed(self, call):
        with self.captureOnCommitCallbacks(execute=True):
            response = call()
        self.assertEqual(response.status_code, 200, response.content)
        return response

    def signed_in_before(self):
        record_security_event(SecurityAction.SIGNIN_SUCCEEDED, request=None, actor=self.user)

    def assertOneMail(self):
        (sent,) = mail.outbox
        self.assertEqual(sent.to, [self.user.email])
        self.assertIn("New sign-in", sent.subject)
        self.assertIn(PHONE_SENTENCE, sent.body)


class PhonePasswordNoticeTests(_Mail, test_app_session._Base):
    def phone_sign_in(self):
        return self.run_committed(self.sign_in).json()

    def test_the_first_sign_in_of_an_account_sends_none_and_the_next_one_does(self):
        self.phone_sign_in()
        self.assertEqual(mail.outbox, [])
        self.phone_sign_in()
        self.assertOneMail()

    def test_each_new_phone_session_is_told(self):
        for _ in range(3):
            self.phone_sign_in()
        self.assertEqual(len(mail.outbox), 2)

    def test_an_account_that_signed_in_before_is_told_at_its_first_phone_sign_in(self):
        self.signed_in_before()
        self.phone_sign_in()
        self.assertOneMail()

    def test_a_browser_after_the_phone_is_a_new_sign_in(self):
        self.phone_sign_in()
        self.run_committed(
            lambda: self.post(
                test_app_session.WEB_SIGNIN,
                {"email": self.user.email, "password": test_app_session.PASSWORD},
            )
        )
        self.assertEqual(len(mail.outbox), 1)

    def test_a_renewal_sends_none(self):
        self.signed_in_before()
        token = self.phone_sign_in()["renewal_token"]
        mail.outbox = []
        self.run_committed(lambda: self.renew(token))
        self.assertEqual(mail.outbox, [])

    def test_the_mail_is_in_the_persons_language(self):
        self.signed_in_before()
        self.user.language = "ja"
        self.user.save(update_fields=["language"])
        self.phone_sign_in()
        (sent,) = mail.outbox
        self.assertEqual(sent.subject, "Genos アカウントへの新しいサインイン")
        self.assertIn("スマートフォンの Genos アプリから", sent.body)

    def test_every_language_names_the_app_and_no_kind_of_phone(self):
        for locale in signin_notice.LOCALES:
            with self.subTest(locale=locale):
                self.user.language = locale
                body = signin_notice.build_message(
                    self.user, signin_notice.SIGNIN, browser=None, moment=timezone.now()
                )["context"]["body"]
                self.assertIn("Genos", body)
                self.assertNotIn("iPhone", body)
                self.assertNotIn("{", body)

    def test_the_sign_in_goes_through_when_the_notice_fails(self):
        with (
            mock.patch.object(signin_notice, "_see", side_effect=RuntimeError),
            self.assertLogs("origin.services.signin_notice", "ERROR"),
        ):
            self.phone_sign_in()

    def test_the_demo_account_is_left_out(self):
        self.signed_in_before()
        self.user.is_demo = True
        self.user.save(update_fields=["is_demo"])
        self.phone_sign_in()
        self.assertEqual(mail.outbox, [])
        self.assertFalse(KnownBrowser.objects.exists())


class PhoneSecondStepNoticeTests(_Mail, test_app_session._Base):
    def test_the_mail_goes_after_the_code_not_before(self):
        secret = totp.generate_secret()
        UserMFA.objects.create(
            user=self.user,
            secret_encrypted=crypto.encrypt(secret),
            confirmed_at=timezone.now(),
        )
        self.signed_in_before()
        token = self.run_committed(self.sign_in).json()["mfa_token"]
        self.assertEqual(mail.outbox, [])
        self.run_committed(
            lambda: self.post(test_app_session.MFA, {"mfa_token": token, "code": totp.totp(secret)})
        )
        self.assertOneMail()


@override_settings(**test_app_session.ON)
class PhonePasskeyNoticeTests(_Mail, PasskeySigninBase):
    def answer(self, options_url, verify_url, **extra):
        cid, challenge, _ = self.begin(options_url, **extra)
        credential = self.device.assert_(challenge)
        return self.client.post(
            verify_url, {"challenge_id": cid, "credential": credential, **extra}, format="json"
        )

    def test_a_passkey_sign_in_is_told(self):
        self.signed_in_before()
        self.run_committed(
            lambda: self.answer(test_app_session.PASSKEY_OPTIONS, test_app_session.PASSKEY_VERIFY)
        )
        self.assertOneMail()

    def test_a_passkey_as_the_second_step_is_told(self):
        self.signed_in_before()
        self.turn_on_mfa(self.user)
        token = self.pending()["mfa_token"]
        mail.outbox = []
        self.run_committed(
            lambda: self.answer(
                test_app_session.STEP_OPTIONS, test_app_session.STEP_VERIFY, mfa_token=token
            )
        )
        self.assertOneMail()


@override_settings(**test_app_session.ON)
class PhoneProviderNoticeTests(_Mail, test_app_signin._Base):
    def phone_sign_in(self, provider="google", **extra):
        attempt = Attempt(PHONE)
        started = self.start(attempt, provider=provider, **extra)
        state = test_app_signin._query(started["Location"])["state"]
        self.callback(state, provider=provider)
        code = attempt.read_return(self.decide().data["url"])["code"]
        return self.run_committed(lambda: self.exchange(attempt, code, origin=None))

    def test_a_google_sign_in_is_told(self):
        self.signed_in_before()
        self.phone_sign_in("google")
        self.assertOneMail()

    def test_a_github_sign_in_is_told(self):
        ConnectedAccount.objects.update(provider="github")
        self.signed_in_before()
        self.phone_sign_in("github")
        self.assertOneMail()

    def test_the_first_sign_in_of_a_new_account_sends_none(self):
        self.provider.person = ("p-new", "new@example.com", True)
        response = self.phone_sign_in(accepted_terms="true")
        self.assertEqual(response.json()["account"]["email"], "new@example.com")
        self.assertEqual(mail.outbox, [])
        self.assertEqual(SecurityEvent.objects.filter(action="signin.succeeded").count(), 1)
        self.assertEqual(KnownBrowser.objects.count(), 1)
