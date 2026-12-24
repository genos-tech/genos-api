"""`ChannelDirectPair.host_left_at`, filled for the direct chats that exist (MIP-3741).

Not atomic, so that the new column's table lock is released before the fill, which writes one
chat at a time. Both steps can run again.
"""

from django.db import migrations, models


def fill(apps, schema_editor):
    """Store on each direct chat what is recorded today about its team having been left.

    It calls the rule in `services/direct_chat_host`, which reads the live models. A database
    with no direct chats reaches none of them.
    """
    from origin.services.direct_chat_host import fill_left_at

    fill_left_at()


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("origin", "0341_undelivered_messages_mip3628")]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        "ALTER TABLE origin_channeldirectpair "
                        "ADD COLUMN IF NOT EXISTS host_left_at timestamp with time zone NULL"
                    ),
                    reverse_sql=(
                        "ALTER TABLE origin_channeldirectpair DROP COLUMN IF EXISTS host_left_at"
                    ),
                )
            ],
            state_operations=[
                migrations.AddField(
                    model_name="channeldirectpair",
                    name="host_left_at",
                    field=models.DateTimeField(blank=True, null=True),
                )
            ],
        ),
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
