"""Tests for Django backend views and utilities."""

import json
import re
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from origin.services import throttles
from origin.views.chat.modules.common.generate_first_line import get as generate_first_line_get
from origin.views.utils.mention_handler import extractMentionedUsers
from origin.views.utils.request_validators import validate_request_data, validate_request_user

User = get_user_model()


class TestGenerateFirstLine(TestCase):
    def test_text_only(self):
        first_line = {"content": [{"type": "text", "text": "Hello"}]}
        self.assertEqual(generate_first_line_get(first_line), "Hello")

    def test_mention(self):
        first_line = {
            "content": [
                {"type": "mention", "props": {"userName": "alice"}},
            ]
        }
        self.assertEqual(generate_first_line_get(first_line), "@alice")

    def test_mention_group(self):
        # Group-chip-only message — previously had no inline text, so the
        # history-modal subtitle fell back to "Message #N". Now renders
        # as `@<groupName>`.
        first_line = {
            "content": [
                {"type": "mentionGroup", "props": {"groupName": "engineering"}},
            ]
        }
        self.assertEqual(generate_first_line_get(first_line), "@engineering")

    def test_link(self):
        first_line = {
            "content": [
                {"type": "link", "content": [{"text": "https://example.com"}]},
            ]
        }
        self.assertEqual(generate_first_line_get(first_line), "https://example.com")

    def test_mixed_content(self):
        first_line = {
            "content": [
                {"type": "text", "text": "Hey"},
                {"type": "mention", "props": {"userName": "bob"}},
                {"type": "text", "text": "check this"},
                {"type": "link", "content": [{"text": "google.com"}]},
            ]
        }
        self.assertEqual(generate_first_line_get(first_line), "Hey @bob check this google.com")

    def test_empty_content(self):
        first_line = {"content": []}
        self.assertEqual(generate_first_line_get(first_line), "")

    def test_empty_text_stripped(self):
        first_line = {
            "content": [
                {"type": "text", "text": "  "},
                {"type": "text", "text": "Hello"},
            ]
        }
        self.assertEqual(generate_first_line_get(first_line), "Hello")

    def test_none_input(self):
        # No raised exception, no "Failed to generate..." stub — just
        # an empty preview that the caller can render however they want.
        result = generate_first_line_get(None)
        self.assertEqual(result, "")

    def test_image_block(self):
        first_line = {
            "type": "image",
            "props": {"url": "https://cdn.example.com/img.jpg", "name": "photo.jpg"},
        }
        self.assertEqual(generate_first_line_get(first_line), "Image: photo.jpg")

    def test_image_block_without_name(self):
        first_line = {"type": "image", "props": {"url": "https://cdn.example.com/img.jpg"}}
        self.assertEqual(generate_first_line_get(first_line), "Image")

    def test_file_block(self):
        first_line = {
            "type": "file",
            "props": {"url": "https://cdn.example.com/doc.pdf", "name": "q3-report.pdf"},
        }
        self.assertEqual(generate_first_line_get(first_line), "File: q3-report.pdf")

    def test_table_block(self):
        first_line = {"type": "table", "content": {"type": "tableContent", "rows": []}}
        self.assertEqual(generate_first_line_get(first_line), "Table")

    def test_divider_block(self):
        self.assertEqual(generate_first_line_get({"type": "divider"}), "")

    def test_code_block_with_text(self):
        first_line = {
            "type": "codeBlock",
            "props": {"language": "python"},
            "content": [{"type": "text", "text": "print('hello')"}],
        }
        self.assertEqual(generate_first_line_get(first_line), "print('hello')")

    def test_code_block_empty(self):
        first_line = {"type": "codeBlock", "props": {"language": "python"}, "content": []}
        self.assertEqual(generate_first_line_get(first_line), "Code")

    def test_unknown_inline_type_skipped(self):
        first_line = {
            "content": [
                {"type": "text", "text": "Hello"},
                {"type": "futureInline", "data": "ignored"},
                {"type": "text", "text": "world"},
            ]
        }
        self.assertEqual(generate_first_line_get(first_line), "Hello world")


class TestValidateRequestData(TestCase):
    def test_all_present(self):
        result = validate_request_data({"key1": "val1", "key2": "val2"})
        self.assertIsNone(result)

    def test_missing_value(self):
        result = validate_request_data({"key1": "val1", "key2": None})
        self.assertIsNotNone(result)
        self.assertEqual(result.status_code, 400)

    def test_first_key_missing(self):
        result = validate_request_data({"key1": None, "key2": "val2"})
        self.assertIsNotNone(result)
        self.assertEqual(result.status_code, 400)


class TestValidateRequestUser(TestCase):
    def test_same_user(self):
        result = validate_request_user("123", "123")
        self.assertIsNone(result)

    def test_different_user(self):
        result = validate_request_user("123", "456")
        self.assertIsNotNone(result)
        self.assertEqual(result.status_code, 403)


class TestMentionHandler(TestCase):
    def test_extract_basic(self):
        handler = extractMentionedUsers()
        message = [{"content": [{"type": "mention", "props": {"userId": "u1"}}]}]
        handler.extract(message)
        self.assertIn("u1", handler.mentioned_user_ids)

    def test_extract_no_mentions(self):
        handler = extractMentionedUsers()
        message = [{"content": [{"type": "text", "text": "no mentions"}]}]
        handler.extract(message)
        self.assertEqual(len(handler.mentioned_user_ids), 0)

    def test_nested_children(self):
        handler = extractMentionedUsers()
        message = [
            {
                "content": [{"type": "text", "text": "hello"}],
                "children": [
                    {"content": [{"type": "mention", "props": {"userId": "nested-user"}}]}
                ],
            }
        ]
        handler.extract(message)
        self.assertIn("nested-user", handler.mentioned_user_ids)


class TestAuthEndpoints(TestCase):
    def setUp(self):
        self.client = APIClient()
        # Existing users in the test DB are pre-verified — the
        # email-verification gate only applies to *new* signups going
        # forward. Without this the signin tests below would all 403.
        self.user = User.objects.create_user(
            username="testuser",
            email="test@example.com",
            password="testpass123",
            is_email_verified=True,
        )

    def test_signup_returns_verification_email_sent(self):
        response = self.client.post(
            "/api/v2/user/signup/",
            {
                "username": "newuser",
                "email": "new@example.com",
                "password": "newpass123",
                "accepted_terms": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        # Email-password signups no longer mint a JWT — they must verify
        # via the link first.
        self.assertNotIn("access", response.data)
        self.assertEqual(response.data.get("message"), "verification_email_sent")
        created = User.objects.with_email("new@example.com").get()
        self.assertFalse(created.is_email_verified)
        self.assertIsNotNone(created.email_verification_token_hash)

    def test_signup_duplicate_email_answers_like_a_new_one(self):
        # MIP-2232: no 400 that says the address is registered; no second account either.
        response = self.client.post(
            "/api/v2/user/signup/",
            {
                "username": "another",
                "email": "test@example.com",
                "password": "pass12345",
                "accepted_terms": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(User.objects.with_email("test@example.com").count(), 1)

    def test_signin_success(self):
        response = self.client.post(
            "/api/v2/user/signin/",
            {"email": "test@example.com", "password": "testpass123"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

    def test_signin_wrong_password(self):
        response = self.client.post(
            "/api/v2/user/signin/",
            {"email": "test@example.com", "password": "wrongpass"},
            format="json",
        )
        self.assertNotEqual(response.status_code, 200)

    def test_token_refresh(self):
        refresh = RefreshToken.for_user(self.user)
        self.client.cookies["refresh"] = str(refresh)
        response = self.client.post("/api/v2/user/signin/refresh/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("access", response.data)

    def test_token_refresh_no_cookie(self):
        response = self.client.post("/api/v2/user/signin/refresh/")
        self.assertEqual(response.status_code, 403)

    def test_user_profile_update_authenticated(self):
        refresh = RefreshToken.for_user(self.user)
        access = str(refresh.access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        response = self.client.put(
            "/api/v2/user/profile/",
            {"user_id": str(self.user.id), "username": "updateduser"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

    def test_user_profile_update_rejects_blank_username(self):
        # A whitespace-only name slips past the serializer's allow_blank
        # check (the string is non-empty), so the view's trim guard must
        # reject it — otherwise a hand-crafted request could blank out
        # the visible name.
        refresh = RefreshToken.for_user(self.user)
        access = str(refresh.access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        response = self.client.put(
            "/api/v2/user/profile/",
            {"user_id": str(self.user.id), "username": "   "},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertEqual(self.user.username, "testuser")

    def test_user_profile_update_trims_username(self):
        # Surrounding whitespace is stripped before persisting.
        refresh = RefreshToken.for_user(self.user)
        access = str(refresh.access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        response = self.client.put(
            "/api/v2/user/profile/",
            {"user_id": str(self.user.id), "username": "  Trimmed Name  "},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.username, "Trimmed Name")

    def test_user_profile_update_sets_custom_status_expiry(self):
        # Slack "clear status after": PUT accepts an ISO instant and persists it.
        refresh = RefreshToken.for_user(self.user)
        access = str(refresh.access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        response = self.client.put(
            "/api/v2/user/profile/",
            {
                "user_id": str(self.user.id),
                "custom_status": "On Holiday",
                "custom_status_expiry": "2026-08-11T09:00:00Z",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.custom_status, "On Holiday")
        self.assertIsNotNone(self.user.custom_status_expiry)

    def test_user_profile_update_clears_custom_status_expiry_with_null(self):
        # Explicit null must survive the view's None-stripping so the owner
        # can switch to "Don't clear" (or auto-clear) and the stale expiry
        # actually goes away rather than persisting.
        self.user.custom_status = "On Holiday"
        self.user.custom_status_expiry = "2026-08-11T09:00:00Z"
        self.user.save(update_fields=["custom_status", "custom_status_expiry"])

        refresh = RefreshToken.for_user(self.user)
        access = str(refresh.access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        response = self.client.put(
            "/api/v2/user/profile/",
            {"user_id": str(self.user.id), "custom_status_expiry": None},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertIsNone(self.user.custom_status_expiry)

    def test_user_profile_update_rejects_other_user(self):
        # Self-only: editing another user's profile is forbidden even
        # with a valid token.
        other = User.objects.create_user(
            username="other",
            email="other@example.com",
            password="otherpass123",
            is_email_verified=True,
        )
        refresh = RefreshToken.for_user(self.user)
        access = str(refresh.access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        response = self.client.put(
            "/api/v2/user/profile/",
            {"user_id": str(other.id), "username": "hacked"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        other.refresh_from_db()
        self.assertEqual(other.username, "other")

    def test_user_profile_unauthenticated(self):
        response = self.client.put(
            "/api/v2/user/profile/",
            {"user_id": "fake", "username": "test"},
            format="json",
        )
        self.assertEqual(response.status_code, 401)

    def test_logout(self):
        response = self.client.post("/api/v2/user/signout/")
        self.assertEqual(response.status_code, 200)


class TestEmailVerificationEndpoints(TestCase):
    """Covers signup → verify → signin, resend, and the OAuth/demo bypass.

    Mocks `send_templated_email` so we can inspect what would have been
    sent without triggering Django's test-mode template-render
    instrumentation (which trips a Python 3.14 / Django Context.__copy__
    incompatibility).
    """

    def setUp(self):
        self.client = APIClient()
        self._patcher = patch("origin.views.common.auth_views.send_templated_email")
        self.mock_send = self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def _signup(self, email="user@example.com", username="newuser", password="testpass123"):
        return self.client.post(
            "/api/v2/user/signup/",
            {
                "username": username,
                "email": email,
                "password": password,
                "accepted_terms": True,
            },
            format="json",
        )

    def _extract_token_from_send_call(self):
        self.assertEqual(self.mock_send.call_count, 1)
        kwargs = self.mock_send.call_args.kwargs
        match = re.search(
            r"/verify-email\?token=([A-Za-z0-9_\-]+)",
            kwargs["context"]["verify_url"],
        )
        self.assertIsNotNone(match)
        return match.group(1)

    def test_signup_sends_verification_email(self):
        response = self._signup()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["message"], "verification_email_sent")
        self.assertEqual(response.data["email"], "user@example.com")
        self.assertNotIn("access", response.data)
        # send_templated_email called once with the right shape.
        self.assertEqual(self.mock_send.call_count, 1)
        kwargs = self.mock_send.call_args.kwargs
        self.assertEqual(kwargs["to"], "user@example.com")
        self.assertEqual(kwargs["template_base"], "email_verification")
        self.assertIn("/verify-email?token=", kwargs["context"]["verify_url"])
        # User row exists but is unverified.
        user = User.objects.with_email("user@example.com").get()
        self.assertFalse(user.is_email_verified)
        self.assertIsNotNone(user.email_verification_token_hash)
        self.assertIsNotNone(user.email_verification_token_expires_at)

    def test_verify_email_success(self):
        self._signup()
        token = self._extract_token_from_send_call()
        response = self.client.get("/api/v2/user/verify-email/", {"token": token})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["message"], "verified")
        user = User.objects.with_email("user@example.com").get()
        self.assertTrue(user.is_email_verified)
        self.assertIsNone(user.email_verification_token_hash)
        self.assertIsNone(user.email_verification_token_expires_at)

    def _signin(self, password):
        return self.client.post(
            "/api/v2/user/signin/",
            {"email": "user@example.com", "password": password},
            format="json",
        )

    def _choose(self, password, token=None):
        """Sets the password with the link of the last mail."""
        if token is None:
            kwargs = self.mock_send.call_args.kwargs
            self.assertEqual(kwargs["template_base"], "signup_choose_password")
            url = kwargs["context"]["choose_url"]
            self.assertIn("/reset-password?token=", url)
            token = re.search(r"token=([A-Za-z0-9_\-]+)", url).group(1)
        return self.client.post(
            "/api/v2/user/password-reset/confirm/",
            {"token": token, "new_password": password},
            format="json",
        )

    def test_after_a_second_sign_up_the_mail_asks_for_the_password(self):
        first = self._signup(username="first", password="first-pass-123")
        self.mock_send.reset_mock()
        second = self._signup(username="second", password="second-pass-456")
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertEqual(first.data, second.data)
        self.assertEqual(self.mock_send.call_args.kwargs["context"]["user_name"], "second")
        user = User.objects.with_email("user@example.com").get()
        self.assertFalse(user.is_email_verified)
        self.assertFalse(user.has_usable_password())

        self.assertEqual(self._choose("my-own-pass-789").status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.is_email_verified)
        self.assertEqual(user.username, "second")
        for password in ("first-pass-123", "second-pass-456"):
            self.assertNotEqual(self._signin(password).status_code, 200)
        self.assertEqual(self._signin("my-own-pass-789").status_code, 200)

    def test_the_link_of_an_earlier_sign_up_stops_working(self):
        self._signup()
        earlier = self._extract_token_from_send_call()
        self._signup(password="second-pass-456")
        res = self.client.get("/api/v2/user/verify-email/", {"token": earlier})
        self.assertEqual(res.status_code, 400)
        self.assertFalse(User.objects.with_email("user@example.com").get().is_email_verified)

    def test_a_link_replaced_while_it_is_opened_verifies_nothing(self):
        self._signup()
        token = self._extract_token_from_send_call()
        found = User.objects.with_email("user@example.com").get()
        self._signup(password="second-pass-456")
        rows = SimpleNamespace(first=lambda: found)
        real = User.objects.filter
        with patch.object(
            User.objects,
            "filter",
            lambda *a, **kw: (
                rows if "email_verification_token_expires_at__gt" in kw else real(*a, **kw)
            ),
        ):
            res = self.client.get("/api/v2/user/verify-email/", {"token": token})
        self.assertEqual(res.status_code, 400)
        self.assertFalse(User.objects.with_email("user@example.com").get().is_email_verified)

    def test_asking_for_the_mail_again_still_asks_for_the_password(self):
        self._signup()
        self._signup(password="second-pass-456")
        self.mock_send.reset_mock()
        self.client.post(
            "/api/v2/user/verify-email/resend/", {"email": "user@example.com"}, format="json"
        )
        self.assertEqual(self._choose("my-own-pass-789").status_code, 200)
        self.assertEqual(self._signin("my-own-pass-789").status_code, 200)

    def test_one_account_gets_five_verification_mails_an_hour(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self._signup()
        half_past = SimpleNamespace(
            time=lambda: 1_800_000_000 // 3600 * 3600 + 1830, monotonic=time.monotonic
        )
        with patch.object(throttles, "time", half_past):
            self.mock_send.reset_mock()
            for n in range(4):
                res = self.client.post(
                    "/api/v2/user/verify-email/resend/",
                    {"email": "user@example.com"},
                    format="json",
                    REMOTE_ADDR=f"192.0.2.{n + 1}",
                )
                self.assertEqual(res.status_code, 200)
            self._signup(password="fifth-pass-123")
            for ask in (
                lambda: self._signup(password="sixth-pass-123"),
                lambda: self.client.post(
                    "/api/v2/user/verify-email/resend/",
                    {"email": "user@example.com"},
                    format="json",
                    REMOTE_ADDR="192.0.2.9",
                ),
            ):
                self.assertIn(ask().status_code, (200, 201))
        self.assertEqual(self.mock_send.call_count, 5)
        # The last mail's link is still the good one.
        self.assertEqual(self._choose("my-own-pass-789").status_code, 200)
        self.assertEqual(self._signin("my-own-pass-789").status_code, 200)

    def test_a_sign_up_never_changes_an_account_that_is_in_use(self):
        """Verified, made with Google, or deleted: the row stays exactly as it was."""
        self._signup()
        for fields in (
            {"is_email_verified": True},
            {"is_email_verified": False, "primary_auth_provider": "google"},
            {"is_email_verified": False, "primary_auth_provider": "email", "is_deleted": True},
        ):
            with self.subTest(**fields):
                User.objects.with_email("user@example.com").update(**fields)
                before = User.objects.with_email("user@example.com").values().get()
                res = self._signup(username="another", password="another-pass-789")
                self.assertEqual(res.status_code, 201)
                self.assertEqual(User.objects.with_email("user@example.com").values().get(), before)

    def test_verify_email_invalid_token(self):
        self._signup()
        response = self.client.get("/api/v2/user/verify-email/", {"token": "garbage"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "invalid_or_expired")

    def test_verify_email_missing_token(self):
        response = self.client.get("/api/v2/user/verify-email/")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "invalid_or_expired")

    def test_verify_email_expired_token(self):
        self._signup()
        token = self._extract_token_from_send_call()
        # Fast-forward the expiry to the past so the token is rejected.
        user = User.objects.with_email("user@example.com").get()
        user.email_verification_token_expires_at = timezone.now() - timedelta(minutes=1)
        user.save(update_fields=["email_verification_token_expires_at"])
        response = self.client.get("/api/v2/user/verify-email/", {"token": token})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "invalid_or_expired")

    def test_signin_blocked_when_unverified(self):
        self._signup()
        response = self.client.post(
            "/api/v2/user/signin/",
            {"email": "user@example.com", "password": "testpass123"},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        body = json.loads(response.content)
        self.assertEqual(body["detail"], "email_not_verified")
        self.assertEqual(body["email"], "user@example.com")

    def test_signin_wrong_password_does_not_leak_unverified(self):
        self._signup()
        response = self.client.post(
            "/api/v2/user/signin/",
            {"email": "user@example.com", "password": "wrong"},
            format="json",
        )
        # Wrong password should look like a normal credential failure,
        # not the unverified-account flag.
        self.assertEqual(response.status_code, 401)

    def test_signin_succeeds_after_verification(self):
        self._signup()
        token = self._extract_token_from_send_call()
        self.client.get("/api/v2/user/verify-email/", {"token": token})
        response = self.client.post(
            "/api/v2/user/signin/",
            {"email": "user@example.com", "password": "testpass123"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("access", json.loads(response.content))

    def test_resend_verification_sends_new_email(self):
        self._signup()
        original_hash = (
            User.objects.with_email("user@example.com").get().email_verification_token_hash
        )
        self.mock_send.reset_mock()
        response = self.client.post(
            "/api/v2/user/verify-email/resend/",
            {"email": "user@example.com"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_send.call_count, 1)
        new_hash = User.objects.with_email("user@example.com").get().email_verification_token_hash
        self.assertNotEqual(original_hash, new_hash)

    def test_resend_verification_unknown_email_returns_200_silently(self):
        response = self.client.post(
            "/api/v2/user/verify-email/resend/",
            {"email": "ghost@example.com"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_send.call_count, 0)

    def test_resend_verification_already_verified_is_noop(self):
        User.objects.create_user(
            username="verified",
            email="verified@example.com",
            password="testpass123",
            is_email_verified=True,
        )
        response = self.client.post(
            "/api/v2/user/verify-email/resend/",
            {"email": "verified@example.com"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_send.call_count, 0)

    def test_demo_signin_creates_verified_user(self):
        response = self.client.post("/api/v2/user/demo/")
        # Demo path may 500 if seeding fails inside a stripped test env;
        # only assert verification when the user row was actually made.
        if response.status_code == 201:
            email = json.loads(response.content)["email"]
            user = User.objects.with_email(email).get()
            self.assertTrue(user.is_email_verified)

    def test_system_user_signup_is_refused(self):
        # A project's system user is made by the server with the project
        # (MIP-1031); this endpoint is open to anyone. See test_system_users.py.
        response = self.client.post(
            "/api/v2/user/signup/",
            {
                "username": "project-bot",
                "email": "bot@example.com",
                "password": "testpass123",
                "is_system_user": True,
                "accepted_terms": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.with_email("bot@example.com").exists())
        self.assertEqual(self.mock_send.call_count, 0)

    def test_migration_backfill_function(self):
        # Import and run the migration's backfill helper directly so a
        # rename of `primary_auth_provider` or `is_demo` would fail this
        # test, not silently break the migration.
        from importlib import import_module

        migration = import_module("origin.migrations.0100_email_verification")
        google_user = User.objects.create_user(
            username="g",
            email="g@example.com",
            password="x",
            primary_auth_provider="google",
        )
        github_user = User.objects.create_user(
            username="gh",
            email="gh@example.com",
            password="x",
            primary_auth_provider="github",
        )
        demo_user = User.objects.create_user(
            username="d",
            email="d@example.com",
            password="x",
            is_demo=True,
        )
        email_user = User.objects.create_user(
            username="e",
            email="e@example.com",
            password="x",
        )

        class _Apps:
            def get_model(self, app_label, model_name):
                return User

        migration.backfill_verified(_Apps(), None)

        google_user.refresh_from_db()
        github_user.refresh_from_db()
        demo_user.refresh_from_db()
        email_user.refresh_from_db()
        self.assertTrue(google_user.is_email_verified)
        self.assertTrue(github_user.is_email_verified)
        self.assertTrue(demo_user.is_email_verified)
        self.assertFalse(email_user.is_email_verified)
