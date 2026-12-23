"""The signed-in phones in Settings (MIP-3538): the list, signing one out, signing all out."""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from origin.models.common.app_session_models import AppSession
from origin.services import app_sessions, recent_auth
from origin.services.session_tokens import SessionRefreshToken
from origin.services.throttles import CacheDown
from origin.tests.test_app_session import PASSWORD_URL, _Base

User = get_user_model()
LIST = "/api/v2/user/app-sessions/"
ACTION = "session.phone_signed_out"


class _ListBase(_Base):
    recent_auth_gate = True

    def setUp(self):
        super().setUp()
        self.web = self.web_of(self.user)
        self.confirmed = {"recent_auth_token": self.confirmation(self.user)}

    def web_of(self, user, **claims):
        access = SessionRefreshToken.for_user(user).access_token
        for name, value in claims.items():
            access[name] = value
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        return client

    def confirmation(self, user):
        return recent_auth.issue(user, by=recent_auth.BY_PASSWORD)

    def url(self, session_id):
        return f"{LIST}{session_id}/"

    def session_of(self, body) -> str:
        return str(uuid.UUID(AccessToken(body["access"])["fam"]))

    def listed(self, client=None):
        response = (client or self.web).get(LIST)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def other_persons_phone(self):
        body = self.sign_in("other@example.com", "otherpass123").json()
        return body, self.session_of(body)


class WhoMayTests(_ListBase):
    def calls(self, session_id):
        return (("get", LIST), ("delete", LIST), ("delete", self.url(session_id)))

    def test_nothing_is_there_while_off(self):
        body = self.signed_in()
        with override_settings(APP_SESSION_ENABLED=False):
            for client in (self.web, APIClient()):
                for method, url in self.calls(self.session_of(body)):
                    response = getattr(client, method)(url, self.confirmed, format="json")
                    self.assertEqual(response.status_code, 404, (method, url))
        self.renewed(body["renewal_token"])

    def test_not_without_signing_in(self):
        body = self.signed_in()
        for method, url in self.calls(self.session_of(body)):
            response = getattr(APIClient(), method)(url, self.confirmed, format="json")
            self.assertEqual(response.status_code, 401, (method, url))
        self.assertEqual(AppSession.objects.count(), 1)

    def test_another_persons_phone_is_not_found(self):
        body, theirs = self.other_persons_phone()
        self.signed_in()
        self.assertNotIn(theirs, [row["id"] for row in self.listed()])
        for wanted in (theirs, uuid.uuid4()):
            # Also without the confirmation: the answer does not tell the two apart.
            for sent in (self.confirmed, {}):
                response = self.web.delete(self.url(wanted), sent, format="json")
                self.assertEqual(response.status_code, 404)
        self.web.delete(LIST, self.confirmed, format="json")
        self.assertEqual(self.use(body["access"]).status_code, 200)
        self.renewed(body["renewal_token"])

    def test_it_asks_to_confirm_first(self):
        body = self.signed_in()
        another = {"recent_auth_token": self.confirmation(self.user2)}
        for url in (LIST, self.url(self.session_of(body))):
            for sent in ({}, {"recent_auth_token": "x"}, {"recent_auth_token": 5}, another):
                response = self.web.delete(url, sent, format="json")
                self.assertEqual(
                    (response.status_code, response.json()["code"]), (403, "recent_auth_required")
                )
        self.assertEqual(self.events(ACTION).count(), 0)
        self.renewed(body["renewal_token"])

    def test_an_account_without_a_password_signs_in_again(self):
        body = self.signed_in()
        self.user.refresh_from_db()
        self.user.set_unusable_password()
        self.user.save()
        session = AppSession.objects.get()
        session.password_stamp = self.user.get_session_auth_hash()
        session.save()
        url = self.url(self.session_of(body))
        refused = self.web_of(self.user).delete(url, {}, format="json")
        self.assertEqual(
            (refused.status_code, refused.json()["code"]), (403, "recent_signin_required")
        )
        now = int(app_sessions.timezone.now().timestamp())
        fresh = self.web_of(self.user, auth_time=now)
        self.assertEqual(fresh.delete(url, {}, format="json").status_code, 204)

    def test_an_id_that_is_none(self):
        response = self.web.delete(f"{LIST}not-an-id/", self.confirmed, format="json")
        self.assertEqual(response.status_code, 404)


class ListTests(_ListBase):
    def test_what_a_row_says(self):
        body = self.signed_in()
        session = AppSession.objects.get()
        self.assertEqual(
            self.listed(),
            [
                {
                    "id": self.session_of(body),
                    "app": "phone",
                    "signed_in_at": session.ts_created_at.isoformat(),
                    "last_used_at": session.ts_renewed_at.isoformat(),
                }
            ],
        )

    def test_nobody_signed_in(self):
        self.assertEqual(self.listed(), [])

    def test_the_last_used_is_first_and_a_renewal_counts(self):
        first, second = self.signed_in(), self.signed_in()
        ids = [self.session_of(second), self.session_of(first)]
        self.assertEqual([row["id"] for row in self.listed()], ids)
        self.renewed(first["renewal_token"])
        rows = self.listed()
        self.assertEqual([row["id"] for row in rows], ids[::-1])
        self.assertGreater(rows[0]["last_used_at"], rows[0]["signed_in_at"])

    def test_only_those_still_signed_in(self):
        self.signed_in()
        self.later(days=400)
        self.assertEqual(len(self.listed()), 0)

    def test_one_of_before_a_new_password_is_gone(self):
        self.signed_in()
        self.user.refresh_from_db()
        self.user.set_password("another-pass-1234")
        self.user.save()
        self.assertEqual(self.listed(self.web_of(self.user)), [])

    def test_the_cost_does_not_grow_with_the_phones(self):
        self.signed_in()
        with self.assertNumQueries(2):  # the person, the rows
            self.listed()
        for _ in range(3):
            self.signed_in()
        with self.assertNumQueries(2):
            self.listed()

    def test_no_cache_keeps_it(self):
        self.assertEqual(self.web.get(LIST)["Cache-Control"], "no-store")


class SignOutTests(_ListBase):
    def test_one_phone_at_once(self):
        lost, kept = self.signed_in(), self.signed_in()
        self.assertEqual(self.use(lost["access"]).status_code, 200)
        url = self.url(self.session_of(lost))
        response = self.web.delete(url, self.confirmed, format="json")
        self.assertEqual((response.status_code, response.content), (204, b""))
        self.assertEqual([row["id"] for row in self.listed()], [self.session_of(kept)])
        # The access token it still has does not outlive it.
        self.assertEqual(self.use(lost["access"]).status_code, 401)
        self.assertOver(self.renew(lost["renewal_token"]))
        self.assertEqual(self.use(kept["access"]).status_code, 200)
        self.renewed(kept["renewal_token"])
        event = self.events(ACTION).get()
        self.assertEqual(
            (event.actor_id, event.target_id, event.metadata),
            (self.user.pk, self.session_of(lost), {"app": "phone", "count": 1}),
        )
        # Pressed again, or in another tab.
        self.assertEqual(self.web.delete(url, self.confirmed, format="json").status_code, 404)
        self.assertEqual(self.events(ACTION).count(), 1)

    def test_all_of_them_and_nothing_else(self):
        phones = [self.signed_in(), self.signed_in()]
        theirs, _ = self.other_persons_phone()
        response = self.web.delete(LIST, self.confirmed, format="json")
        self.assertEqual((response.status_code, response.json()), (200, {"signed_out": 2}))
        for body in phones:
            self.assertEqual(self.use(body["access"]).status_code, 401)
            self.assertOver(self.renew(body["renewal_token"]))
        self.assertEqual(self.listed(), [])  # and the web session goes on
        self.renewed(theirs["renewal_token"])
        event = self.events(ACTION).get()
        self.assertEqual((event.target_id, event.metadata), ("", {"app": "phone", "count": 2}))

    def test_all_when_there_are_none(self):
        response = self.web.delete(LIST, self.confirmed, format="json")
        self.assertEqual((response.status_code, response.json()), (200, {"signed_out": 0}))
        self.assertEqual(self.events(ACTION).count(), 0)

    def test_without_the_cache_the_phone_is_out_at_its_next_renewal(self):
        body = self.signed_in()
        with patch.object(app_sessions.throttles, "throttle_cache", side_effect=CacheDown):
            url = self.url(self.session_of(body))
            self.assertEqual(self.web.delete(url, self.confirmed, format="json").status_code, 204)
            self.assertEqual(self.use(body["access"]).status_code, 200)
        self.assertOver(self.renew(body["renewal_token"]))

    def test_the_web_never_asks_whether_a_phone_was_signed_out(self):
        with patch.object(app_sessions, "was_signed_out") as asked:
            self.listed()
            self.assertEqual(asked.call_count, 0)
            asked.return_value = False
            self.use(self.sign_in().json()["access"])
            self.assertEqual(asked.call_count, 1)

    def test_signing_in_again_on_that_phone(self):
        body = self.signed_in()
        self.web.delete(self.url(self.session_of(body)), self.confirmed, format="json")
        again = self.post(
            PASSWORD_URL, {"email": "test@example.com", "password": "testpass123"}
        ).json()
        self.assertEqual(self.use(again["access"]).status_code, 200)

    def test_open_connections_are_closed_after_it_is_marked(self):
        self.signed_in()
        order = []
        with (
            patch.object(
                app_sessions, "_remember_signed_out", side_effect=lambda _f: order.append("marked")
            ),
            patch.object(
                app_sessions, "push_user_disconnect", side_effect=lambda pk: order.append(pk)
            ),
        ):
            self.assertEqual(app_sessions.sign_out(self.user, uuid.uuid4()), 0)
            self.assertEqual(order, [])
            app_sessions.sign_out(self.user)
        self.assertEqual(order, ["marked", self.user.pk])
