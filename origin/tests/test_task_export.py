"""MIP-2743: a project's tasks as a CSV file, and that file imported back.

What these pin: who may export (a member on the team, not a guest); Deleted tasks and everything
under them are left out; a cell a spreadsheet would run as a formula is quoted, and the importer
undoes exactly that, also where a spreadsheet splits the file at ";" or a tab (MIP-4113); the file
round-trips through the importer (text, dates, tags, assignee,
hierarchy); the number of queries does not grow with the number of tasks inside a chunk.
"""

import csv
import io
import random
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers, ProjectTags
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools.blocknote_md import task_body_blocks
from origin.search_engine.agent.tools.blocknote_render import blocks_to_markdown
from origin.services import task_export, throttles
from origin.services.task_import import FIELDS
from origin.services.throttles import ExportThrottle, TaskExportThrottle
from origin.tests.security_clock import MidMinute
from origin.tests.test_base import BaseAPITestCase

EXPORT = "/api/v2/task/export/"
COMMIT = "/api/v2/task/import/"


# What a spreadsheet would compute at the start of a cell.
FORMULA_LEADS = tuple("=+-@＝＋－＠")


def split_like_excel(text, delimiter):
    """The cells of `text` as Excel reads them: a quote quotes only at the start of a cell, what
    follows the closing quote up to the next delimiter or line break stays in the cell, and a line
    break outside quotes ends the record."""
    cells, cell, quoted, at_start, i = [], [], False, True, 0
    while i < len(text):
        char = text[i]
        if quoted:
            if char != '"':
                cell.append(char)
            elif text[i + 1 : i + 2] == '"':
                cell.append('"')
                i += 1
            else:
                quoted = False
        elif char == delimiter or char in "\r\n":
            cells.append("".join(cell))
            cell, at_start = [], True
            i += 1
            continue
        elif char == '"' and at_start:
            quoted = True
        else:
            cell.append(char)
        at_start = False
        i += 1
    cells.append("".join(cell))
    return cells


def computed(cells):
    return [c for c in cells if c.lstrip("\t\r\n").startswith(FORMULA_LEADS)]


NASTY = [
    "x;=1+1",
    "line one\n=1+2;",
    "line one\r\n+1+3",
    "a\r-1+4",
    'say "hi";=1+5;b',
    'a;"=1+6',
    'a\n"=1+7',
    'a;""\'=1+8',
    "tab\t@SUM(1;2)",
    "a;\n;＝1+9",
    "ends;",
    'ends;"',
    "=1;=2;=3",
]


class CellTests(BaseAPITestCase):
    def test_restore_is_the_exact_inverse_of_neutralise(self):
        values = ["", "plain", "'quoted'", "a=b", " =x"]
        for lead in "=+-@\t\r\n＝＋－＠":
            values += [lead, lead + "x", "'" + lead + "x", "''" + lead]
        for value in values:
            cell = task_export.neutralise(value)
            self.assertEqual(task_export.restore(cell), value, repr(value))
            self.assertNotIn(cell[:1], tuple("=+-@\t\r\n＝＋－＠"), repr(value))

    def test_no_cell_starts_a_formula_where_the_file_is_split_elsewhere(self):
        # Without the apostrophes these rows do compute there, so the check below can fail.
        plain = io.StringIO(newline="")
        csv.writer(plain, quoting=csv.QUOTE_ALL).writerow(["t", "a;=1+1;", "b\n=1+2"])
        self.assertEqual(len(computed(split_like_excel(plain.getvalue(), ";"))), 2)

        rows = [[value, value, "SRC-1"] for value in NASTY]
        rows += [[a, "", b] for a in NASTY for b in NASTY]
        data = task_export._lines(rows).decode("utf-8")
        for delimiter in (";", "\t", ","):
            self.assertEqual(computed(split_like_excel(data, delimiter)), [], repr(delimiter))
        back = list(csv.reader(io.StringIO(data, newline="")))
        self.assertEqual([[task_export.restore(c) for c in row] for row in back], rows)

    def test_any_mix_of_separators_quotes_and_formula_characters(self):
        random_ = random.Random(4113)
        alphabet = ["a", " ", ",", ";", "\t", "\r", "\n", '"', "'", "=", "+", "-", "@", "＝"]
        for _ in range(3000):
            row = [
                "".join(random_.choices(alphabet, k=random_.randrange(9)))
                for _ in range(random_.randrange(1, 5))
            ]
            data = task_export._lines([row, row]).decode("utf-8")
            for delimiter in (";", "\t", ","):
                self.assertEqual(computed(split_like_excel(data, delimiter)), [], repr(row))
            back = list(csv.reader(io.StringIO(data, newline="")))
            self.assertEqual([[task_export.restore(c) for c in r] for r in back], [row, row])

    def test_bullets_written_with_an_asterisk_read_back_the_same(self):
        def blocks(markdown):
            def bare(block):
                return {
                    **{k: v for k, v in block.items() if k != "id"},
                    "children": [bare(c) for c in block.get("children") or []],
                }

            return [bare(b) for b in task_body_blocks(markdown)]

        bodies = [
            BODY,
            "- a\n  - nested\n    - [ ] deeper\n\n---\n\ntext",
            "- **bold** first\n- *italic* first\n- ~~gone~~",
            "- **\n- * *\n- \\[ ] not a box\n- [x]\n\n\\- not a list\n\n* * *",
        ]
        for body in bodies:
            written = blocks_to_markdown(task_body_blocks(body), bullet="*")
            self.assertEqual(blocks(written), blocks(body), written)

    def test_tags_keep_their_separators(self):
        names = ["a,b", "x;y", "設計、実装", "back\\slash", "end\\", "Q&A"]
        self.assertEqual(task_export.split_tags(task_export.join_tags(names)), names)


class ExportCase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = self.make_project("Source", "SRC")
        self.authenticate()

    def make_project(self, name, code):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name=name,
            code=code,
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        ProjectMembers.objects.create(
            team=self.team, project=project, attendee=self.user2, member_role="viewer"
        )
        return project

    def task(self, title, **kwargs):
        kwargs.setdefault("status", "Open")
        return TaskMaster.objects.create(
            team=self.team, project=self.project, reporter=self.user, title=title, **kwargs
        )

    def export(self, project=None):
        return self.client.get(EXPORT, {"project_id": (project or self.project).project_id})

    def rows(self, response):
        text = b"".join(response.streaming_content).decode("utf-8-sig")
        return list(csv.DictReader(io.StringIO(text, newline="")))


class ExportAccessTests(MidMinute, ExportCase):
    clock_modules = (throttles,)  # the limit counts in fixed minutes

    def test_a_viewer_who_is_on_the_team_may_export(self):
        self.task("One")
        self.client.force_authenticate(self.user2)
        response = self.export()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([r["Title"] for r in self.rows(response)], ["One"])

    def test_who_may_not(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.user2).update(
            member_role="guest"
        )
        self.client.force_authenticate(self.user2)
        self.assertEqual(self.export().status_code, status.HTTP_403_FORBIDDEN)
        # A project seat without a team row: a guest, or a member of a connected team.
        ProjectMembers.objects.filter(project=self.project, attendee=self.user2).update(
            member_role="editor"
        )
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).delete()
        self.assertEqual(self.export().status_code, status.HTTP_403_FORBIDDEN)
        ProjectMembers.objects.filter(project=self.project, attendee=self.user2).delete()
        self.assertEqual(self.export().status_code, status.HTTP_404_NOT_FOUND)

    def test_missing_and_deleted_projects_answer_404(self):
        for params in ({}, {"project_id": "999999"}):
            self.assertEqual(self.client.get(EXPORT, params).status_code, 404, params)
        # A malformed id is the base view's 400 (MIP-1060).
        self.assertEqual(self.client.get(EXPORT, {"project_id": "abc"}).status_code, 400)
        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)
        self.assertEqual(self.export().status_code, 404)

    def test_it_is_rate_limited_on_its_own_budget(self):
        with mock.patch.object(TaskExportThrottle, "rate", "1/min", create=True):
            self.assertEqual(self.export().status_code, status.HTTP_200_OK)
            self.assertEqual(self.export().status_code, status.HTTP_429_TOO_MANY_REQUESTS)
            # The account export still has its own.
            with mock.patch.object(ExportThrottle, "rate", "1/min", create=True):
                response = self.client.post("/api/v2/user/account/export/", {}, format="json")
                self.assertNotEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_signed_out(self):
        self.client.force_authenticate(None)
        self.client.credentials()
        self.assertEqual(self.export().status_code, status.HTTP_401_UNAUTHORIZED)

    def test_the_answer_is_a_download_with_a_bom_and_the_importer_columns(self):
        response = self.export()
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertRegex(response["Content-Disposition"], r'filename="SRC-tasks-\d{8}\.csv"')
        body = b"".join(response.streaming_content)
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
        header = next(csv.reader(io.StringIO(body.decode("utf-8-sig"))))
        self.assertEqual(tuple(header), task_export.HEADERS)
        self.assertEqual(len(header), len(FIELDS))

    def test_deleted_tasks_and_what_is_under_them_are_left_out(self):
        keep = self.task("Keep")
        gone = self.task("Gone", status="Deleted")
        self.task("Under gone", parent_task_id=gone.task_id)
        self.task("Soft deleted", is_deleted=True)
        self.task("Scaffold", is_init_task=True)
        other = self.make_project("Other", "OTH")
        TaskMaster.objects.create(team=self.team, project=other, title="Elsewhere", status="Open")
        self.assertEqual([r["Title"] for r in self.rows(self.export())], [keep.title])

    def test_parents_come_before_children(self):
        child = self.task("Child")
        parent = self.task("Parent")
        TaskMaster.objects.filter(pk=child.pk).update(parent_task_id=parent.task_id)
        rows = self.rows(self.export())
        self.assertEqual([r["Title"] for r in rows], ["Parent", "Child"])
        self.assertEqual(rows[1]["Parent"], rows[0]["ID"])


BODY = """## 目的

- [ ] first
- [x] second

1. one
2. two

A **bold** word, a [link](https://example.com/a) and `code`.

```python
x = 1
```"""


class RoundTripTests(ExportCase):
    def test_the_file_imports_back(self):
        self.import_back(",")

    def test_the_file_saved_with_semicolons_imports_back(self):
        self.import_back(";")

    def import_back(self, delimiter):
        self.user2.email = "dev1@example.com"
        self.user2.save()
        ProjectTags.objects.create(
            team=self.team,
            project=self.project,
            tag_id=1,
            tag_name="a,b",
            tag_color="#111111",
            tag_text_color="#ffffff",
        )
        parent = self.task(
            "=HYPERLINK(1)",
            status="WIP",
            priority="High",
            assignee=self.user2,
            due_date="2026-12-31",
            start_date="2026-12-01",
            content=task_body_blocks(BODY),
            tags=[{"tagName": "a,b"}, {"tagName": "-ops"}],
        )
        self.task("+1 に返信", parent_task_id=parent.task_id, content=task_body_blocks("- item"))
        self.task("@Ken's list", status="Closed", priority="Minimal")
        self.task("'=already quoted", status="Rejected", priority="Critical")
        self.task('日本語, "quotes"\nand a line', status="Blocked", priority="Low")
        self.task("-", status="Pending", priority="Normal")
        self.task("x;=1+1", content=task_body_blocks("a;=1+2;\n\n```\n-old\n=1+3\n```"))

        data = b"".join(self.export().streaming_content)
        if delimiter != ",":
            # The file as a spreadsheet writes it again, with its own list separator.
            saved = io.StringIO(newline="")
            text = data.decode("utf-8-sig")
            csv.writer(saved, delimiter=delimiter).writerows(
                csv.reader(io.StringIO(text, newline=""))
            )
            data = saved.getvalue().encode("utf-8-sig")
        target = self.make_project("Target", "TGT")
        ProjectMembers.objects.filter(project=target, attendee=self.user2).update(
            member_role="editor"
        )
        response = self.client.post(
            COMMIT,
            {
                "file": SimpleUploadedFile("SRC-tasks.csv", data),
                "project_id": str(target.project_id),
                "create_tags": "true",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["created"], 7)
        self.assertEqual([e for e in response.data["report"] if e["outcome"] != "created"], [])

        def snapshot(project):
            tasks = list(TaskMaster.objects.filter(project=project).order_by("task_id"))
            titles = {t.task_id: t.title for t in tasks}
            return {
                t.title: (
                    blocks_to_markdown(t.content) if t.content else "",
                    t.status,
                    t.priority,
                    str(t.assignee_id),
                    str(t.due_date),
                    str(t.start_date),
                    sorted(tag["tagName"] for tag in t.tags or []),
                    titles.get(t.parent_task_id),
                )
                for t in tasks
            }

        before, after = snapshot(self.project), snapshot(target)
        self.assertEqual(sorted(before), sorted(after))
        for title, values in before.items():
            self.assertEqual(after[title], values, title)

    def test_an_ordinary_description_gets_no_apostrophe(self):
        self.task("Plan", content=task_body_blocks(BODY + "\n\n---\n\n- last"))
        [row] = self.rows(self.export())
        self.assertIn("* [ ] first", row["Description"])
        self.assertIn("***", row["Description"])
        self.assertNotIn("'", row["Description"])

    def test_a_very_long_description_does_not_refuse_the_file(self):
        self.task("Log", content=task_body_blocks("x" * 200_000))
        data = b"".join(self.export().streaming_content)
        response = self.client.post(
            COMMIT,
            {
                "file": SimpleUploadedFile("SRC-tasks.csv", data),
                "project_id": str(self.make_project("Target", "TGT").project_id),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["created"], 1)

    def test_another_csv_is_read_as_before(self):
        """Only our own headers get the apostrophe taken off and keep a leading `=`."""
        content = "Title,Description\n'=a,'-b\n=c,d\n".encode()
        response = self.client.post(
            "/api/v2/task/import/preview/",
            {
                "file": SimpleUploadedFile("other.csv", content),
                "project_id": str(self.project.project_id),
            },
            format="multipart",
        )
        rows = response.data["rows"]
        self.assertEqual([r["title"] for r in rows], ["'=a", "c"])
        self.assertEqual(rows[0]["description"], "'-b")


class ExportCostTests(ExportCase):
    def queries(self):
        with CaptureQueriesContext(connection) as ctx:
            response = self.export()
            rows = self.rows(response)
        return len(ctx.captured_queries), len(rows)

    def test_queries_do_not_grow_with_the_tasks(self):
        parent = self.task("Parent", assignee=self.user2)
        self.task("Child", parent_task_id=parent.task_id, assignee=self.user)
        few, n = self.queries()
        self.assertEqual(n, 2)
        for i in range(20):
            self.task(f"More {i}", parent_task_id=parent.task_id, assignee=self.user2)
        many, n = self.queries()
        self.assertEqual(n, 22)
        self.assertEqual(many, few)
        with mock.patch.object(task_export, "CHUNK", 10):
            chunked, n = self.queries()
        self.assertEqual(n, 22)
        self.assertEqual(chunked, few + 2)  # 22 tasks in 3 chunks, one query each
