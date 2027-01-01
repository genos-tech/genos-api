"""How long the ticked checklist lines of one task take in a big team, on invented notes (MIP-4288).
A measurement, not a test: no `test_` prefix, so CI never runs it.

    docker/dt.sh <worktree> <suffix> \
        'python manage.py test origin.tests.ticked_lines_measure --noinput'

`MEASURE_NOTES` team notes edited in the window (a team of 1,000 writing 20 a month), one in
twenty with a chip of some other task, three with a ticked line that names the task read.
"""

from __future__ import annotations

import os
import random
import statistics
import time

from django.db import connection

from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.version_note_models import NoteVersionMaster
from origin.models.task.task_models import TaskMaster
from origin.services import checklist_ticks
from origin.tests.test_mcp_open_work import OpenWorkBase
from origin.views.utils.note_role import NOTE_TYPE_PERSONAL

NOTES = int(os.environ.get("MEASURE_NOTES", "20000"))
WORDS = "proof brand sheet sample printer colour order price sent checked page draft".split()


def _text(text):
    return [{"type": "text", "text": text, "styles": {}}]


def _body(number, chip_task=None, ticked=False):
    """About 5 KB of words that do not compress away."""
    draw = random.Random(number)
    blocks = [
        {
            "id": f"{number}-{i}",
            "type": "paragraph",
            "content": _text(
                " ".join(f"{draw.choice(WORDS)}{draw.randrange(999)}" for _ in range(30))
            ),
            "children": [],
        }
        for i in range(12)
    ]
    if chip_task is not None:
        chip = {"type": "hashTask", "props": {"taskId": str(chip_task), "displayId": "X-1"}}
        blocks.append(
            {
                "id": f"{number}-line",
                "type": "checkListItem",
                "props": {"checked": ticked},
                "content": _text("Try it ") + [chip],
                "children": [],
            }
        )
    return blocks


class MeasureTickedLines(OpenWorkBase):
    def test_measure(self):
        task = self._task("Try the huddle", "Pending")
        named = {NOTES // 4, NOTES // 2, NOTES - 5}
        batch = []
        for number in range(NOTES):
            if number in named:
                body = _body(number, task.task_id, ticked=True)
            else:
                body = _body(number, 10_000_000 + number if number % 20 == 0 else None)
            batch.append(
                PersonalNoteMaster(team=self.team, owner=self.user, title=f"n{number}", body=body)
            )
        PersonalNoteMaster.objects.bulk_create(batch, batch_size=1000)
        for note in PersonalNoteMaster.objects.filter(title__in=[f"n{n}" for n in named]).order_by(
            "note_id"
        ):
            for version, ticked in ((1, False), (2, True)):
                body = _body(int(note.title[1:]), task.task_id, ticked=ticked)
                NoteVersionMaster.objects.create(
                    team=self.team,
                    note_type=NOTE_TYPE_PERSONAL,
                    note_id=note.note_id,
                    version_no=version,
                    editor=self.user,
                    body=body,
                )
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexrelid::regclass FROM pg_index WHERE indrelid = "
                "'origin_personalnotemaster'::regclass AND indexrelid::regclass::text "
                "LIKE '%%task_chip_ids%%'"
            )
            for (index,) in cursor.fetchall():
                cursor.execute("SELECT gin_clean_pending_list(%s::regclass)", [str(index)])
            cursor.execute("ANALYZE origin_personalnotemaster")
            cursor.execute("SELECT pg_size_pretty(pg_table_size('origin_personalnotemaster'))")
            print(f"\n{NOTES} notes, table {cursor.fetchone()[0]}")
            cursor.execute(
                "SELECT indexname, pg_size_pretty(pg_relation_size(indexname::regclass)) FROM "
                "pg_indexes WHERE tablename = 'origin_personalnotemaster'"
            )
            for name, size in cursor.fetchall():
                print(f"  index {name}: {size}")

        task = TaskMaster.objects.get(task_id=task.task_id)
        took = []
        for _ in range(11):
            started = time.perf_counter()
            rows = checklist_ticks.ticked_lines(task, str(self.user.id), str(self.team.team_id))
            took.append((time.perf_counter() - started) * 1000)
        self.assertEqual(len(rows), 3)
        print(f"ticked_lines: median {statistics.median(took[1:]):.1f} ms")

        # The write side: what saving a note costs.
        note = PersonalNoteMaster.objects.filter(title="n7").get()
        saves = []
        for number in range(30):
            note.body = _body(number, 10_000_000 + number)
            started = time.perf_counter()
            note.save(update_fields=["body"])
            saves.append((time.perf_counter() - started) * 1000)
        print(f"one note save: median {statistics.median(saves):.2f} ms")
