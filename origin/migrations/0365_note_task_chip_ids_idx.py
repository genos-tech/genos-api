"""An index of the tasks each note's `#` chips name, for the ticked lines of a task (MIP-4288).

Reading a task over MCP asks which notes of the last days name it (`checklist_ticks`). Without
this every recent note of the team is read and searched. A GIN index on the chip task ids alone:
small, kept by Postgres whoever writes the body, and nothing to backfill.

The indexed expression must stay the same as `checklist_ticks.CHIP_TASK_IDS_SQL` (a test pins
it).

Raw SQL, non-atomic: built CONCURRENTLY, so no write lock while it builds. A build that was cut
off leaves an invalid index, so each is dropped first: running the migration again repairs it. Not
declared in the models' Meta, so makemigrations has nothing to detect. Reversible.
"""

from django.db import migrations

CHIP_TASK_IDS = (
    """jsonb_path_query_array({column}, '$.** ? (@.type == "hashTask").props.taskId'::jsonpath)"""
)

INDEXES = (
    ("personalnote_task_chip_ids", "origin_personalnotemaster"),
    ("tasknote_task_chip_ids", "origin_tasknotemaster"),
)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("origin", "0364_agentcall_team_writes_idx"),
    ]

    operations = [
        migrations.RunSQL(
            sql=[
                f"DROP INDEX CONCURRENTLY IF EXISTS {name}",
                f"CREATE INDEX CONCURRENTLY {name} ON {table} "
                f"USING gin (({CHIP_TASK_IDS.format(column='body')}) jsonb_path_ops)",
            ],
            reverse_sql=f"DROP INDEX CONCURRENTLY IF EXISTS {name}",
        )
        for name, table in INDEXES
    ]
