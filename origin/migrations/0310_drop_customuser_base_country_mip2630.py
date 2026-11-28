# MIP-2630: drop the `base_country` column of origin_customuser, the second step of 0287 (MIP-2256).
#
# 0287 blanked the stored values and took the field out of Django's state, but left the column:
# Railway runs `migrate` while the previous release is still serving, and that release selected
# every column of the user table. The releases since 0287 do not select it, so it can go now.
#
# The UPDATE repeats 0287's: the release before 0287 could write a value back while 0287 was
# being deployed. DROP COLUMN alone only hides the values in the table's pages; the UPDATE makes
# the rows that hold one dead tuples, which vacuum reclaims.
#
# Database-only: the field is already out of state (0287), so `RemoveField` would find nothing to
# remove. DROP COLUMN changes only the catalog (no table rewrite). The reverse puts back the empty
# nullable column, so a rollback past 0287 still finds it; the values do not come back.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0309_drop_customuser_phone_number_mip2471"),
    ]

    operations = [
        migrations.RunSQL(
            "UPDATE origin_customuser SET base_country = NULL WHERE base_country IS NOT NULL",
            migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            sql="ALTER TABLE origin_customuser DROP COLUMN IF EXISTS base_country",
            reverse_sql="ALTER TABLE origin_customuser ADD COLUMN IF NOT EXISTS base_country text NULL",
        ),
    ]
