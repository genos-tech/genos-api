"""A passkey mail shows its time in the owner's time zone, with the zone written (MIP-3726)."""

from datetime import UTC, datetime

from origin.services import mfa_alert, passkey_alert

from .test_base import BaseAPITestCase

WHEN = datetime(2026, 12, 24, 20, 30, tzinfo=UTC)
TOKYO = "2026-12-25 05:30 (Asia/Tokyo)"


class PasskeyMailTimeZoneTests(BaseAPITestCase):
    def bodies(self, language="en") -> dict[str, str]:
        self.user.language = language
        messages = {
            "added": passkey_alert.build_message(
                self.user, event=passkey_alert.ADDED, label="k", when=WHEN
            ),
            "removed": passkey_alert.build_message(
                self.user, event=passkey_alert.REMOVED, label="k", when=WHEN
            ),
            "paused": passkey_alert.build_paused_message(
                self.user, labels=["k"], reason="counter", when=WHEN
            ),
            "paused many": passkey_alert.build_paused_message(
                self.user, labels=["k", "l"], reason="counter", when=WHEN
            ),
            "removed by support": mfa_alert.build_message(
                self.user, event=mfa_alert.PASSKEYS_RESET, when=WHEN
            ),
        }
        return {name: message["context"]["body"] for name, message in messages.items()}

    def assert_every_body_says(self, stamp: str, language="en"):
        for name, body in self.bodies(language).items():
            with self.subTest(name, language=language):
                self.assertIn(stamp, body)

    def test_the_zone_the_browser_reported(self):
        self.user.timezone = "Asia/Tokyo"
        self.user.current_location = "Europe/Paris"
        for language in passkey_alert.LOCALES:
            self.assert_every_body_says("2026-12-25 05:30", language)
            self.assert_every_body_says("Asia/Tokyo", language)
        self.assert_every_body_says(TOKYO)

    def test_the_zone_in_the_profile_when_the_browser_reported_none(self):
        self.user.timezone = None
        self.user.current_location = "Asia/Tokyo"
        self.assert_every_body_says(TOKYO)

    def test_utc_when_no_zone_is_known(self):
        self.user.timezone = None
        self.user.current_location = "somewhere"
        self.assert_every_body_says("2026-12-24 20:30 (UTC)")

    def test_other_account_mail_from_the_same_sender_stays_in_utc(self):
        self.user.timezone = "Asia/Tokyo"
        message = mfa_alert.build_message(self.user, event=mfa_alert.DISABLED, when=WHEN)
        self.assertIn("2026-12-24 20:30 (UTC)", message["context"]["body"])
