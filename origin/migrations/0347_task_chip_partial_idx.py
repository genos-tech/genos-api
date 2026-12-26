"""Partial indexes over the rows that hold a `#` task chip (MIP-3854).

`item_lines._chip_filter` looks for chips that point at a set of tasks in comments, note
versions and chat messages. The path search (`jsonb_path_exists`) walks a whole body, so without
an index every body of the window is read and walked, whether it holds a chip or not; most hold
none. Each index keeps only the rows that hold some chip, by the time column its readers cut on,
and the filter repeats the index's predicate so the planner can use it.

The predicate must stay the same expression as `item_lines.HAS_CHIP_SQL` (a test pins it).

Raw SQL, non-atomic: built CONCURRENTLY, so no write lock while it builds. Not declared in the
models' Meta, so makemigrations has nothing to detect. Reversible.
"""

from django.db import migrations

HAS_CHIP = """jsonb_path_exists({column}, '$.** ? (@.type == "hashTask")'::jsonpath)"""

INDEXES = (
    ("taskcomment_chip_idx", "origin_taskcomments", "(ts_sent_at)", "comment_body"),
    ("noteversion_chip_idx", "origin_noteversionmaster", "(team_id, ts_updated_at)", "body"),
    ("message_chip_idx", "origin_message", "(ts_sent_at)", "body"),
)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("origin", "0345_known_browser"),
    ]

    operations = [
        migrations.RunSQL(
            sql=(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} {columns} "
                f"WHERE {HAS_CHIP.format(column=column)}"
            ),
            reverse_sql=f"DROP INDEX CONCURRENTLY IF EXISTS {name}",
        )
        for name, table, columns, column in INDEXES
    ]
