"""MIP-2806: a body the editor writes back unchanged is not a "Description edited".

`fixtures/mip2806_bodies.json` is real: a body as an agent write stored it, and what the web editor
(BlockNote 0.57) PUT for the same task after only its status was changed.
"""

import copy
import json
from pathlib import Path

from django.test import SimpleTestCase

from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskMaster
from origin.services.body_equivalence import same_readable_body
from origin.tests.cross_team_fixtures import CrossTeamTestCase

BODIES = json.loads((Path(__file__).parent / "fixtures" / "mip2806_bodies.json").read_text())
STORED = BODIES["stored_by_tool"]
WRITTEN_BACK = BODIES["written_back_by_editor"]


def _find(body, kind):
    return next(b for b in body if b["type"] == kind)


def _link(body):
    return next(
        c
        for b in body
        if isinstance(b.get("content"), list)
        for c in b["content"]
        if c.get("type") == "link"
    )


class SameReadableBodyTests(SimpleTestCase):
    def test_what_the_editor_writes_back_reads_the_same(self):
        self.assertNotEqual(STORED, WRITTEN_BACK)
        self.assertTrue(same_readable_body(STORED, WRITTEN_BACK))

    def test_ids_split_runs_and_a_trailing_empty_line_do_not_count(self):
        old = [{"type": "paragraph", "content": [{"type": "text", "text": "ab", "styles": {}}]}]
        new = [
            {
                "id": "x",
                "type": "paragraph",
                "props": {"textColor": "default"},
                "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
                "children": [],
            },
            {"id": "y", "type": "paragraph", "content": []},
        ]
        self.assertTrue(same_readable_body(old, new))

    def test_each_real_change_counts(self):
        def check(b):
            item = _find(b, "checkListItem")
            item["props"]["checked"] = not item["props"]["checked"]

        def link_target(b):
            _link(b)["href"] = "https://example.com/other"

        def bold(b):
            _find(b, "numberedListItem")["content"][0]["styles"] = {"bold": True}

        def text(b):
            _find(b, "numberedListItem")["content"][0]["text"] += "!"

        def nest(b):
            at = next(i for i, x in enumerate(b) if x["type"] == "numberedListItem")
            b[at]["children"] = [b.pop(at + 1)]

        def reorder(b):
            b[0], b[1] = b[1], b[0]

        def retype(b):
            _find(b, "checkListItem")["type"] = "bulletListItem"

        def cell(b):
            _find(b, "table")["content"]["rows"][1]["cells"][0]["content"][0]["text"] = "9"

        def level(b):
            _find(b, "heading")["props"]["level"] = 2

        def colour(b):
            b[1]["props"]["backgroundColor"] = "red"

        def empty_line_inside(b):
            b.insert(1, {"type": "paragraph", "content": []})

        for change in (
            check,
            link_target,
            bold,
            text,
            nest,
            reorder,
            retype,
            cell,
            level,
            colour,
            empty_line_inside,
        ):
            with self.subTest(change.__name__):
                body = copy.deepcopy(WRITTEN_BACK)
                change(body)
                self.assertFalse(same_readable_body(STORED, body))

    def test_a_chip_pointing_elsewhere_counts(self):
        def chip(task_id):
            return [
                {"type": "paragraph", "content": [{"type": "taskRef", "props": {"id": task_id}}]}
            ]

        self.assertFalse(same_readable_body(chip("1"), chip("2")))

    def test_a_code_block_defaults_to_javascript_not_text(self):
        def code(**props):
            return [{"type": "codeBlock", "props": props, "content": "x"}]

        self.assertTrue(same_readable_body(code(), code(language="javascript")))
        self.assertFalse(same_readable_body(code(), code(language="text")))

    def test_empty_and_missing_bodies(self):
        self.assertTrue(same_readable_body(None, []))
        self.assertFalse(same_readable_body([], STORED))


class DescriptionHistoryTests(CrossTeamTestCase):
    def _rows(self, task):
        return TaskActivity.objects.filter(
            task=task, action_type=TaskActivityActionType.DESCRIPTION
        ).count()

    def test_a_write_back_records_nothing_and_a_check_records_one_row(self):
        task = TaskMaster.objects.create(
            team=self.team_a, project=self.project, title="t", content=STORED
        )
        task.content = WRITTEN_BACK
        task.save()
        self.assertEqual(self._rows(task), 0)

        edited = copy.deepcopy(WRITTEN_BACK)
        item = _find(edited, "checkListItem")
        item["props"]["checked"] = True
        task.content = edited
        task.save()
        self.assertEqual(self._rows(task), 1)
