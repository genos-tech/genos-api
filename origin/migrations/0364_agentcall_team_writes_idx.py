"""The team's recent writes alone, for "which AI session is on this" (MIP-4231).

A teammate's agent shows from its writes only, and most logged calls are reads: without this the
lookup reads every call of the team's last 30 minutes. A partial index, so a read costs nothing to
log. Built CONCURRENTLY (`atomic = False`): no write lock on the log while it builds. If the build
is cut off it leaves an INVALID index: drop it (`DROP INDEX CONCURRENTLY agentcall_team_writes`)
and run the migration again.
"""

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("origin", "0363_note_decision_mip4234"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="agentcall",
            index=models.Index(
                condition=models.Q(("op__in", ("write", "delete")), ("outcome", "ok")),
                fields=["team", "-ts"],
                name="agentcall_team_writes",
            ),
        ),
    ]
