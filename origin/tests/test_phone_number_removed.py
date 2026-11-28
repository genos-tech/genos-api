"""Genos no longer asks for, stores, shows or hands out a phone number (MIP-2464, MIP-2471).

Migration 0297 cleared the stored numbers and took the field off the model; 0309
dropped the column. So no request can set one, no answer names it, and the
migration is run here both ways against rows that hold a number.
"""

import importlib
import json

from django.contrib.auth import get_user_model
from django.db import connection

from origin.services.account_export import build_export
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()


def _column_type():
    """The column's type in the database, or None when the table has no such column."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'origin_customuser' AND column_name = 'phone_number'"
        )
        return cursor.fetchone()


class PhoneNumberRemovedTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)

    def assert_no_number(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        body = response.content.decode()
        self.assertNotIn("phone_number", body)
        self.assertNotIn("phoneNumber", body)

    def test_writing_it_is_refused_by_name(self):
        res = self.client.put(
            "/api/v2/user/profile/",
            {"user_id": str(self.user.id), "phone_number": "+1 555-0100"},
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(res.data["fields"], ["phone_number"])

    def test_sign_up_ignores_it(self):
        self.client.force_authenticate(user=None)
        res = self.client.post(
            "/api/v2/user/signup/",
            {
                "username": "newcomer",
                "email": "newcomer@example.com",
                "password": "correct horse battery staple 9",
                "phone_number": "+1 555-0100",
                "accepted_terms": True,
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertTrue(User.objects.with_email("newcomer@example.com").exists())

    def test_me(self):
        self.assert_no_number(self.client.get("/api/v2/user/me/"))

    def test_profile_update_answer(self):
        self.assert_no_number(
            self.client.put(
                "/api/v2/user/profile/",
                {"user_id": str(self.user.id), "role": "Engineer"},
                format="json",
            )
        )

    def test_sign_in_answer(self):
        self.user.set_password("correct horse battery staple 9")
        self.user.is_email_verified = True
        self.user.save()
        self.client.force_authenticate(user=None)
        self.assert_no_number(
            self.client.post(
                "/api/v2/user/signin/",
                {"email": self.user.email, "password": "correct horse battery staple 9"},
                format="json",
            )
        )

    def test_my_teams(self):
        self.assert_no_number(
            self.client.get("/api/v2/team/getMyTeams/", {"user_id": str(self.user.id)})
        )

    def test_team_members(self):
        self.assert_no_number(
            self.client.get(
                "/api/v2/team/getTeamMembers/",
                {"team_id": str(self.team.team_id), "team_name": self.team.team_name},
            )
        )

    def test_team_member_info(self):
        self.assert_no_number(
            self.client.get(
                "/api/v2/team/getTeamMemberInfo/",
                {"team_id": str(self.team.team_id), "user_id": str(self.user2.id)},
            )
        )

    def test_account_export(self):
        export = json.dumps(build_export(self.user), default=str)
        self.assertNotIn("phone_number", export)

    def test_the_column_is_gone(self):
        self.assertIsNone(_column_type())


class DropColumnMigrationTests(BaseAPITestCase):
    """0309, run backwards and forwards. Postgres DDL is transactional, so the test rolls back."""

    def _run(self, forwards):
        migration = importlib.import_module(
            "origin.migrations.0309_drop_customuser_phone_number_mip2471"
        ).Migration
        operations = migration.operations if forwards else migration.operations[::-1]
        with connection.schema_editor(atomic=False) as editor:
            for operation in operations:
                run = operation.database_forwards if forwards else operation.database_backwards
                run("origin", editor, None, None)

    def test_backwards_adds_an_empty_column_and_forwards_drops_it_with_a_number_in_it(self):
        with connection.cursor() as cursor:
            # The fixtures' deferred foreign key checks, which would block ALTER TABLE.
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        self._run(forwards=False)
        self.assertEqual(_column_type(), ("text", "YES"))
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM origin_customuser WHERE phone_number IS NOT NULL")
            self.assertEqual(cursor.fetchone()[0], 0)
            cursor.execute(
                "UPDATE origin_customuser SET phone_number = %s WHERE id = %s",
                ["+81 90-1234-5678", self.user.pk],
            )
        self._run(forwards=True)
        self.assertIsNone(_column_type())
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
