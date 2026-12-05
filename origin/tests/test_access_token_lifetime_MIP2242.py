"""MIP-2242: the browser access token lives 30 minutes by default."""

from datetime import timedelta
from itertools import count
from unittest import mock

from django.test import SimpleTestCase
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.utils import aware_utcnow

from origin.tests.test_base import BaseAPITestCase


class AccessTokenLifetimeTests(SimpleTestCase):
    def test_default_is_thirty_minutes_and_refresh_stays_seven_days(self):
        self.assertEqual(api_settings.ACCESS_TOKEN_LIFETIME, timedelta(minutes=30))
        self.assertEqual(api_settings.REFRESH_TOKEN_LIFETIME, timedelta(days=7))


class MintedAccessTokenTests(BaseAPITestCase):
    def test_access_token_expires_in_thirty_minutes(self):
        # simplejwt counts the access token's `exp` from the refresh token's clock read, but
        # stamps its `iat` from a later one, so `exp - iat` of the access token alone is 1799
        # when a second turns between the two (MIP-2712). This clock turns one at every read.
        start, reads = aware_utcnow(), count()
        with mock.patch(
            "rest_framework_simplejwt.tokens.aware_utcnow",
            lambda: start + timedelta(seconds=next(reads)),
        ):
            refresh = RefreshToken.for_user(self.user)
            access = refresh.access_token
        self.assertGreater(access["iat"], refresh["iat"])
        self.assertEqual(access["exp"] - refresh["iat"], 30 * 60)
