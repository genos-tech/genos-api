"""The daily totals of what a stranger may start (MIP-3826)."""

import time
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from origin.models.common.ops_models import OpsAlert
from origin.models.common.user_models import CustomUser
from origin.services import throttles

CONTACT = "/api/v2/contact/"
DEMO = "/api/v2/user/demo/"
MESSAGE = {
    "name": "Jo",
    "email": "jo@example.com",
    "topic": "general",
    "message": "Hello, I have a question about the plans.",
}


class DailyTotalTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        noon = SimpleNamespace(
            time=lambda: 1_800_000_000 // 86400 * 86400 + 43200, monotonic=time.monotonic
        )
        clock = mock.patch.object(throttles, "time", noon)
        clock.start()
        self.addCleanup(clock.stop)

    def ask(self, url, n, body=None):
        """Every request from an address of its own."""
        return APIClient().post(url, body or {}, format="json", REMOTE_ADDR=f"192.0.2.{n}")

    @override_settings(CONTACT_MAILS_PER_DAY=2)
    def test_contact_mails_stop_at_the_total_and_the_operator_hears_once(self):
        with mock.patch("origin.views.common.contact_views.send_contact_email") as send:
            wrong = self.ask(CONTACT, 9, {**MESSAGE, "message": ""})
            codes = [
                self.ask(CONTACT, n, {**MESSAGE, "email": f"p{n}@example.com"}).status_code
                for n in range(1, 6)
            ]
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(codes, [202, 202, 429, 429, 429])
        self.assertEqual(send.call_count, 2)
        alert = OpsAlert.objects.get(key="daily_total:contact_mails")
        self.assertEqual(alert.occurrences, 1)

    @override_settings(DEMO_SIGNINS_PER_DAY=1)
    def test_demo_sign_ins_stop_at_the_total(self):
        with mock.patch(
            "origin.views.common.auth_views.create_demo_people", side_effect=ValueError
        ):
            self.assertEqual(self.ask(DEMO, 1).status_code, 500)
            self.assertEqual(self.ask(DEMO, 2).status_code, 429)
        self.assertFalse(CustomUser.objects.filter(is_demo=True).exists())
        self.assertTrue(OpsAlert.objects.filter(key="daily_total:demo_signins").exists())

    @override_settings(CONTACT_MAILS_PER_DAY=0)
    def test_zero_switches_a_total_off(self):
        with mock.patch("origin.views.common.contact_views.send_contact_email"):
            self.assertEqual(self.ask(CONTACT, 1, MESSAGE).status_code, 202)
        self.assertFalse(OpsAlert.objects.exists())
