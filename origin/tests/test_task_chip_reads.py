"""The `#` chip search reads only what it needs, and finds what it found before (MIP-3854)."""

from importlib import import_module

from django.db import connection

from origin.models.task.task_models import TaskComments
from origin.services import item_lines
from origin.services.plain_text import chip_task_ids
from origin.tests.test_item_lines import LineBase, body_with, chip, text_inline

MIGRATION = import_module("origin.migrations.0347_task_chip_partial_idx")


class ChipIndexTests(LineBase):
    def test_the_filter_repeats_the_predicate_of_the_indexes(self):
        same = MIGRATION.HAS_CHIP.format(column="x")
        self.assertEqual(item_lines.HAS_CHIP_SQL.format(column="x"), same)
        self.assertEqual(
            {(table, column) for _name, table, _by, column in MIGRATION.INDEXES},
            item_lines._CHIP_INDEXED,
        )

    def test_the_planner_can_use_each_index(self):
        since, until = self.since, self.until
        for name, table, column, extra in (
            ("taskcomment_chip_idx", "origin_taskcomments", "comment_body", ""),
            ("message_chip_idx", "origin_message", "body", ""),
            (
                "noteversion_chip_idx",
                "origin_noteversionmaster",
                "body",
                f"team_id = '{self.team.pk}' AND ",
            ),
        ):
            stamp = "ts_updated_at" if "noteversion" in table else "ts_sent_at"
            where = item_lines.HAS_CHIP_SQL.format(column=f'"{table}"."{column}"')
            with self.subTest(table=table), connection.cursor() as cursor:
                cursor.execute("SET LOCAL enable_seqscan = off")
                cursor.execute(
                    f'EXPLAIN SELECT 1 FROM "{table}" WHERE {extra}{stamp} >= %s '
                    f"AND {stamp} < %s AND {where}",
                    [since, until],
                )
                self.assertIn(name, "\n".join(row[0] for row in cursor.fetchall()))

    def test_the_chip_nodes_name_the_same_tasks_as_the_whole_body(self):
        nested = {
            "type": "table",
            "content": {"rows": [{"cells": [[chip(4), chip(5, as_text=False)]]}]},
            "children": [{"type": "paragraph", "content": [chip(6, title="six")]}],
        }
        bodies = [
            body_with(text_inline("no chip")),
            body_with(chip(1), chip(1), chip(2, as_text=False)),
            [nested],
            body_with({"type": "hashTask", "props": {"taskId": True}}),
            body_with({"type": "hashTask", "props": {"taskId": "x1"}}),
            body_with({"type": "hashTask", "props": {"taskId": 7.5}}),
            body_with({"type": "hashTask", "props": "8"}),
            body_with({"type": ["hashTask"], "props": {"taskId": 9}}),
            body_with({"type": "hashTask", "props": {"taskId": 10}, "content": [chip(11)]}),
            body_with({"type": "text", "props": {"taskId": 12}}),
            {"type": "hashTask", "props": {"taskId": 13}},
        ]
        for i, body in enumerate(bodies):
            self.comment(self.task, self.user2, i, body=body)

        rows = list(
            item_lines._chips_only(
                TaskComments.objects.filter(task=self.task), "comment_body"
            ).order_by("pk")
        )
        self.assertEqual(len(rows), len(bodies))
        for body, row in zip(bodies, rows):
            with self.subTest(body=body):
                self.assertIn("comment_body", row.get_deferred_fields())
                self.assertEqual(chip_task_ids(row.chip_nodes), chip_task_ids(body))
