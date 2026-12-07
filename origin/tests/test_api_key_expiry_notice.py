"""API key expiry notice (MIP-795): the owner is emailed once, shortly before a key expires.

Also the legacy backfill command: keys with no expiry get one only on an explicit --apply.
"""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.utils import timezone

from origin.models.common.api_key_models import ApiKey, generate_key, hash_key
from origin.services import api_key_expiry_notice as notice
from origin.tests.test_base import BaseAPITestCase


def make_key(user, *, expires_in_days=None, revoked=False, name="ci"):
    raw = generate_key()
    return ApiKey.objects.create(
        user=user,
        name=name,
        key_hash=hash_key(raw),
        prefix=raw[:11],
        expires_at=None if expires_in_days is None else timezone.now() + timedelta(days=expires_in_days),
        revoked_at=timezone.now() if revoked else None,
    )


class TestNotice(BaseAPITestCase):
    def run_cmd(self, *args):
        out = StringIO()
        call_command("notify_expiring_api_keys", *args, stdout=out)
        return out.getvalue()

    def test_sends_once_inside_the_window(self):
        key = make_key(self.user, expires_in_days=5)
        self.assertIn("would notify 1", self.run_cmd())
        self.assertEqual(len(mail.outbox), 0)  # dry run sends nothing
        self.run_cmd("--apply")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.user.email])
        key.refresh_from_db()
        self.assertIsNotNone(key.expiry_notice_sent_at)
        self.run_cmd("--apply")
        self.assertEqual(len(mail.outbox), 1)  # once per key

    def test_never_for_keys_outside_the_window_or_dead(self):
        make_key(self.user, expires_in_days=60)
        make_key(self.user, expires_in_days=-1)
        make_key(self.user, expires_in_days=5, revoked=True)
        make_key(self.user, expires_in_days=None)
        self.run_cmd("--apply")
        self.assertEqual(len(mail.outbox), 0)

    def test_inactive_owner_gets_nothing(self):
        make_key(self.user, expires_in_days=5)
        type(self.user).objects.filter(pk=self.user.pk).update(is_active=False)
        self.run_cmd("--apply")
        self.assertEqual(len(mail.outbox), 0)

    def test_failed_send_is_retried_next_run(self):
        key = make_key(self.user, expires_in_days=5)
        with mock.patch.object(notice, "send_templated_email", side_effect=RuntimeError("boom")):
            self.run_cmd("--apply")
        key.refresh_from_db()
        self.assertIsNone(key.expiry_notice_sent_at)
        self.run_cmd("--apply")
        self.assertEqual(len(mail.outbox), 1)

    def test_mail_names_the_key_not_the_secret(self):
        key = make_key(self.user, expires_in_days=5, name="deploy bot")
        self.run_cmd("--apply")
        body = mail.outbox[0].body
        self.assertIn("deploy bot", body)
        self.assertNotIn(key.key_hash, body)

    def test_every_locale_has_the_same_fields(self):
        base = set(notice._COPY["en"])
        for loc, copy in notice._COPY.items():
            self.assertEqual(set(copy), base, loc)


class TestBackfill(BaseAPITestCase):
    def run_cmd(self, *args):
        out = StringIO()
        call_command("backfill_api_key_expiry", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_changes_nothing_apply_sets_expiry_only_on_null_live_keys(self):
        legacy = make_key(self.user, expires_in_days=None, name="old")
        dated = make_key(self.user, expires_in_days=200, name="dated")
        revoked = make_key(self.user, expires_in_days=None, revoked=True, name="gone")
        self.assertIn("would set 1", self.run_cmd("--days", "90"))
        legacy.refresh_from_db()
        self.assertIsNone(legacy.expires_at)
        self.run_cmd("--days", "90", "--apply")
        legacy.refresh_from_db()
        dated_before = dated.expires_at
        dated.refresh_from_db()
        revoked.refresh_from_db()
        self.assertIsNotNone(legacy.expires_at)
        self.assertEqual(dated.expires_at, dated_before)
        self.assertIsNone(revoked.expires_at)
        self.assertAlmostEqual(
            (legacy.expires_at - timezone.now()).days, 90, delta=1
        )

    def test_days_is_bounded(self):
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            self.run_cmd("--days", "0")
        with self.assertRaises(CommandError):
            self.run_cmd("--days", "400")
