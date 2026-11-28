# MIP-2471: drop the `phone_number` column of origin_customuser, the second step of 0297 (MIP-2464).
#
# 0297 cleared the stored numbers and took the field out of Django's state, but left the column:
# Railway runs `migrate` while the previous release is still serving, and that release selected
# every column of the user table. The releases since 0297 do not select it, so it can go now.
#
# The UPDATE repeats 0297's: the release before 0297 could write a number back while 0297 was
# being deployed. DROP COLUMN alone only hides the values in the table's pages; the UPDATE makes
# the rows that hold one dead tuples, which vacuum reclaims.
#
# Database-only: the field is already out of state (0297), so `RemoveField` would find nothing to
# remove. DROP COLUMN changes only the catalog (no table rewrite). The reverse puts back the empty
# nullable column, so a rollback past 0297 still finds it; the numbers do not come back.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0308_rename_in_review_status_ready"),
    ]

    operations = [
        migrations.RunSQL(
            "UPDATE origin_customuser SET phone_number = NULL WHERE phone_number IS NOT NULL",
            migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            sql="ALTER TABLE origin_customuser DROP COLUMN IF EXISTS phone_number",
            reverse_sql="ALTER TABLE origin_customuser ADD COLUMN IF NOT EXISTS phone_number text NULL",
        ),
    ]
