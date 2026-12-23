from django.db import migrations, models


class Migration(migrations.Migration):
    """What an approval card showed, for a write that may run only while it still holds (MIP-3518).

    One NULLABLE JSON column with no default: Postgres adds it without rewriting the table and every
    existing step reads NULL. It holds ids and hashes only, never text.

    Rollback: `migrate search_engine 0038` drops the column. It can also just stay.
    """

    dependencies = [
        ("search_engine", "0038_agentrun_kept_sources"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentstep",
            name="approval_snapshot_json",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
