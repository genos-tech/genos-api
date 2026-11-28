"""`CustomUser.base_country` is gone from the database too (MIP-2630).

0287 (MIP-2256) blanked the stored values and took the field off the model; 0310 dropped the
column. The migration is run here both ways against a row that holds a value.
"""

import importlib

from django.contrib.auth import get_user_model
from django.db import connection

from origin.tests.test_base import BaseAPITestCase

User = get_user_model()


def _column_type():
    """The column's type in the database, or None when the table has no such column."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'origin_customuser' AND column_name = 'base_country'"
        )
        return cursor.fetchone()


class DropBaseCountryColumnTests(BaseAPITestCase):
    def _run(self, forwards):
        migration = importlib.import_module(
            "origin.migrations.0310_drop_customuser_base_country_mip2630"
        ).Migration
        operations = migration.operations if forwards else migration.operations[::-1]
        with connection.schema_editor(atomic=False) as editor:
            for operation in operations:
                run = operation.database_forwards if forwards else operation.database_backwards
                run("origin", editor, None, None)

    def test_the_column_is_gone(self):
        self.assertIsNone(_column_type())

    def test_backwards_adds_an_empty_column_and_forwards_drops_it_with_a_value_in_it(self):
        with connection.cursor() as cursor:
            # The fixtures' deferred foreign key checks, which would block ALTER TABLE.
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        self._run(forwards=False)
        self.assertEqual(_column_type(), ("text", "YES"))
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM origin_customuser WHERE base_country IS NOT NULL")
            self.assertEqual(cursor.fetchone()[0], 0)
            cursor.execute(
                "UPDATE origin_customuser SET base_country = %s WHERE id = %s",
                ["JP", self.user.pk],
            )
        self._run(forwards=True)
        self.assertIsNone(_column_type())
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
