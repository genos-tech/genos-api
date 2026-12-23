"""`GET /api/v2/app/versions/` (MIP-3562): public, from three settings, no database.

`SimpleTestCase` refuses any database query, so every test here is also the proof of that.
"""

from __future__ import annotations

from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from origin.views.common import app_version_views

URL = "/api/v2/app/versions/"
NONE = dict(MIN_APP_VERSION_DESKTOP="", MIN_APP_VERSION_IPHONE="", MIN_APP_VERSION_ANDROID="")
LOGGER = app_version_views.__name__


@override_settings(**NONE)
class AppVersionsTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        app_version_views._limit.cache_clear()
        self.addCleanup(app_version_views._limit.cache_clear)

    def test_nothing_set_answers_an_empty_list_without_sign_in(self):
        response = self.client.get(URL)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {})
        self.assertEqual(response["Cache-Control"], "public, max-age=60")

    def test_each_app_has_its_own_limit(self):
        with override_settings(MIN_APP_VERSION_DESKTOP="0.2.0"):
            self.assertEqual(self.client.get(URL).json(), {"desktop": {"minimum": "0.2.0"}})

        with override_settings(
            MIN_APP_VERSION_DESKTOP="0.2.0",
            MIN_APP_VERSION_IPHONE="1.0.0",
            MIN_APP_VERSION_ANDROID="9999.9999.9999",
        ):
            self.assertEqual(
                self.client.get(URL).json(),
                {
                    "desktop": {"minimum": "0.2.0"},
                    "iphone": {"minimum": "1.0.0"},
                    "android": {"minimum": "9999.9999.9999"},
                },
            )

    def test_removing_a_limit_takes_it_out_of_the_answer(self):
        with override_settings(MIN_APP_VERSION_IPHONE="2.0.0"):
            self.assertIn("iphone", self.client.get(URL).json())

        self.assertEqual(self.client.get(URL).json(), {})

    def test_a_value_that_is_not_a_version_is_no_limit_and_is_logged_once(self):
        for value in (
            "1",
            "1.2",
            "1.2.3.4",
            "v1.2.3",
            "1.2.3-beta",
            "1.2.x",
            "12345.0.0",
            "1.2.3\n",
            "١.٢.٣",  # digits, but not ASCII ones
        ):
            with (
                self.subTest(value=value),
                override_settings(MIN_APP_VERSION_DESKTOP=value, MIN_APP_VERSION_IPHONE="1.0.0"),
                self.assertLogs(LOGGER, "WARNING") as logs,
            ):
                for _ in range(3):
                    self.assertEqual(self.client.get(URL).json(), {"iphone": {"minimum": "1.0.0"}})
                self.assertEqual(len(logs.records), 1)
                self.assertIn("MIN_APP_VERSION_DESKTOP", logs.output[0])

    def test_the_log_line_does_not_carry_the_value(self):
        with (
            override_settings(MIN_APP_VERSION_DESKTOP="pasted-by-mistake"),
            self.assertLogs(LOGGER, "WARNING") as logs,
        ):
            self.client.get(URL)

        self.assertNotIn("pasted", logs.output[0])

    def test_nothing_set_logs_nothing(self):
        with self.assertNoLogs(LOGGER):
            self.client.get(URL)

    def test_a_bad_token_is_not_read(self):
        response = self.client.get(URL, HTTP_AUTHORIZATION="Bearer expired-or-garbage")

        self.assertEqual(response.status_code, 200)

    def test_only_get_is_allowed(self):
        self.assertEqual(self.client.post(URL).status_code, 405)

    def test_one_address_is_limited(self):
        with mock.patch.object(app_version_views.AppVersionsThrottle, "rate", "2/min"):
            codes = [self.client.get(URL).status_code for _ in range(3)]

        self.assertEqual(codes, [200, 200, 429])
