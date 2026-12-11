"""MIP-2687: what the `rotate` CLI needs from the api. All of it is inert by default."""

import io
import json
import os
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.conf import settings
from django.core import signing
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from apis.settings import _validate_prod_secrets
from origin.management.commands.rotation_check import fingerprint
from origin.models import CustomUser
from origin.services import operator_audit
from origin.services.jwt_backend import build_backend, parse_public_keys
from origin.tests.test_jwt_asymmetric import (
    HS_KEY,
    OTHER_PRIVATE,
    OTHER_PUBLIC,
    PRIVATE,
    PUBLIC,
    _backend,
    _hmac_with,
    installed,
)


class ExtraPublicKeys(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = CustomUser.objects.create_user(
            username="rotuser", email="rotuser@example.com", password="pw-Strong-123!"
        )

    def _rs(self, private=PRIVATE, **kw):
        return _backend(signing_algorithm="RS256", private_key=private, accept_hs256=False, **kw)

    def test_the_default_has_no_extra_key(self):
        self.assertEqual(settings.JWT_EXTRA_PUBLIC_KEYS, "")
        self.assertEqual(build_backend(settings)._extra_public_keys, [])

    def test_a_key_rotation_signs_nobody_out(self):
        with installed(self._rs()):
            old_access = str(AccessToken.for_user(self.user))
            old_refresh = str(RefreshToken.for_user(self.user))
        # Round 1: still signing with the old key, already accepting the new one.
        with installed(self._rs(OTHER_PRIVATE)):
            from_new = str(AccessToken.for_user(self.user))
        with installed(self._rs(extra_public_keys=OTHER_PUBLIC)):
            self.assertEqual(AccessToken(from_new)["user_id"], str(self.user.id))
            self.assertEqual(AccessToken(old_access)["user_id"], str(self.user.id))
        # Round 2: signing with the new key, the old one only verifies.
        with installed(self._rs(OTHER_PRIVATE, extra_public_keys=PUBLIC)):
            self.assertEqual(AccessToken(old_access)["user_id"], str(self.user.id))
            self.assertEqual(RefreshToken(old_refresh)["user_id"], str(self.user.id))
            self.assertEqual(AccessToken(from_new)["user_id"], str(self.user.id))
        # Finish: the old key is gone.
        with installed(self._rs(OTHER_PRIVATE)):
            with self.assertRaises(Exception):
                AccessToken(old_access)

    def test_an_extra_key_is_never_an_hmac_secret(self):
        forged = _hmac_with(
            OTHER_PUBLIC,
            {
                "user_id": str(self.user.id),
                "exp": 4102444800,
                "token_type": "access",
                "jti": "x",
            },
        )
        for backend in (
            self._rs(extra_public_keys=OTHER_PUBLIC),
            _backend(extra_public_keys=OTHER_PUBLIC),
        ):
            with installed(backend), self.assertRaises(Exception):
                AccessToken(forged)

    def test_an_expired_token_of_an_extra_key_is_refused(self):
        from datetime import timedelta

        with installed(self._rs()):
            token = AccessToken.for_user(self.user)
            token.set_exp(lifetime=timedelta(seconds=-60))
            old = str(token)
        with (
            installed(self._rs(OTHER_PRIVATE, extra_public_keys=PUBLIC)),
            self.assertRaises(Exception),
        ):
            AccessToken(old)


class ParsePublicKeys(SimpleTestCase):
    def test_several_keys_in_one_variable(self):
        both = f"{PUBLIC}\n{OTHER_PUBLIC}"
        self.assertEqual(len(parse_public_keys(both)), 2)
        self.assertEqual(len(parse_public_keys(both.replace("\n", "\\n"))), 2)
        self.assertEqual(parse_public_keys("  "), [])

    def test_anything_else_stops_the_boot(self):
        for value in (PRIVATE, "nonsense", PUBLIC + "tail", PUBLIC + PRIVATE):
            with self.subTest(value=value[:30]), self.assertRaises(ImproperlyConfigured):
                parse_public_keys(value)
        ec_pem = (
            ec.generate_private_key(ec.SECP256R1())
            .public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode()
        )
        with self.assertRaises(ImproperlyConfigured):
            parse_public_keys(ec_pem)
        broken = "-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----"
        with self.assertRaises(ImproperlyConfigured):
            parse_public_keys(broken)


class DjangoSecretFallbacks(SimpleTestCase):
    def test_the_default_is_empty(self):
        self.assertEqual(settings.SECRET_KEY_FALLBACKS, [])

    def test_a_link_signed_with_the_old_key_still_works(self):
        with override_settings(SECRET_KEY="old-key-" + "x" * 50):
            link = signing.dumps({"u": "1"}, salt="s")
        with override_settings(
            SECRET_KEY="new-key-" + "y" * 50, SECRET_KEY_FALLBACKS=["old-key-" + "x" * 50]
        ):
            self.assertEqual(signing.loads(link, salt="s"), {"u": "1"})
        with override_settings(SECRET_KEY="new-key-" + "y" * 50):
            with self.assertRaises(signing.BadSignature):
                signing.loads(link, salt="s")

    def test_the_public_dev_key_is_refused_as_a_fallback(self):
        good = {
            "debug": False,
            "secret_key": "real",
            "jwt_signing_key": "real",
            "database_url": "postgres://x",
        }
        _validate_prod_secrets(**good, secret_key_fallbacks=["older"])
        with self.assertRaises(ImproperlyConfigured):
            _validate_prod_secrets(**good, secret_key_fallbacks=["django-insecure-x"])


class RotationCheck(SimpleTestCase):
    def _run(self, **env):
        out = io.StringIO()
        with mock.patch.dict(os.environ, env):
            call_command("rotation_check", stdout=out)
        return out.getvalue(), json.loads(out.getvalue())

    def test_it_says_whether_opensearch_answers(self):
        with mock.patch("origin.search_engine.opensearch_client.get_client") as client:
            _, report = self._run()
        self.assertEqual(report["opensearch"], {"ok": True})
        client.return_value.info.assert_called_once_with(request_timeout=10)

    def test_a_failed_opensearch_request_names_the_error_class_only(self):
        with mock.patch("origin.search_engine.opensearch_client.get_client") as client:
            client.return_value.info.side_effect = ConnectionError("https://user:hunter2@host")
            raw, report = self._run()
        self.assertEqual(report["opensearch"], {"ok": False, "error": "ConnectionError"})
        self.assertNotIn("hunter2", raw)

    def test_it_prints_fingerprints_and_never_a_value(self):
        value = "sk-" + "a" * 40
        raw, report = self._run(OPENAI_API_KEY=value, JWT_SECRET_KEY="j" * 40)
        self.assertEqual(report["fingerprints"]["OPENAI_API_KEY"], fingerprint(value))
        self.assertNotIn(value, raw)
        self.assertNotIn("j" * 40, raw)
        self.assertEqual(
            report["jwt"],
            {"algorithm": "HS256", "signs_and_verifies": True, "accepts_hs256": True},
        )
        self.assertIn("jwt_extra_public_keys", report["features"])

    def test_an_unset_secret_is_left_out(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("GIPHY_API_KEY", None)
            _, report = self._run()
        self.assertNotIn("GIPHY_API_KEY", report["fingerprints"])

    def test_after_the_token_switch(self):
        rs = _backend(signing_algorithm="RS256", private_key=PRIVATE, accept_hs256=False)
        with installed(rs):
            _, report = self._run()
        self.assertEqual(
            report["jwt"],
            {"algorithm": "RS256", "signs_and_verifies": True, "accepts_hs256": False},
        )

    def test_it_is_not_for_a_password(self):
        from origin.management.commands.rotation_check import NAMES

        self.assertFalse({n for n in NAMES if n.startswith(("PG_", "DATABASE", "REDIS"))})


class RecordRotation(TestCase):
    def test_a_known_name_only(self):
        call_command("record_rotation", "JWT", "done", stdout=io.StringIO())
        for args in (("sk-abc", "done"), ("NOPE", "done"), ("JWT", "a value with spaces")):
            with self.assertRaises(CommandError):
                call_command("record_rotation", *args, stdout=io.StringIO())

    def test_the_audit_row_keeps_the_name(self):
        for name in ("JWT", "OPENAI_API_KEY", "FIELD_ENCRYPTION_KEYS"):
            self.assertEqual(operator_audit.redact_args([name, "done"]), [name, "done"])

    def test_the_planned_steps_raise_no_alert(self):
        for name in ("rotation_check", "record_rotation", "rotate_field_keys"):
            self.assertIn(name, operator_audit.ALLOWED_INTERACTIVE)


# The old shared secret stays refused whatever extra public keys are set.
class ForgedHs256(SimpleTestCase):
    def test_refused_with_extra_keys(self):
        forged = _hmac_with(HS_KEY, {"token_type": "access", "exp": 4102444800})
        backend = _backend(
            signing_algorithm="RS256",
            private_key=PRIVATE,
            accept_hs256=False,
            extra_public_keys=OTHER_PUBLIC,
        )
        with self.assertRaises(Exception):
            backend.decode(forged)
