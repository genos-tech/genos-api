"""A new migration must leave the live version working (MIP-4089).

The api's migrations run while the previous release still serves. `scripts/check_migration_compat.py`
reads the operations of the migrations a change adds and fails on a removal, a rename, a column
that becomes required without a database default, or a type the old code cannot write. It parses
the files and replays the earlier ones to know what a column was before.
"""

import importlib.util
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, skipUnless

from django.db.migrations.loader import MigrationLoader

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_migration_compat.py"
_spec = importlib.util.spec_from_file_location("check_migration_compat", SCRIPT)
compat = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = compat  # `dataclass` looks its module up
_spec.loader.exec_module(compat)

# The tables the migrations under test are applied to.
BASE = """\
    migrations.CreateModel(
        name="Project",
        fields=[("id", models.BigAutoField(primary_key=True))],
    ),
    migrations.CreateModel(
        name="Task",
        fields=[
            ("id", models.BigAutoField(primary_key=True)),
            ("title", models.CharField(max_length=100)),
            ("note", models.TextField(null=True)),
            ("rank", models.IntegerField(db_default=0, default=0)),
            ("project", models.ForeignKey(on_delete=models.CASCADE, to="origin.project")),
            ("watchers", models.ManyToManyField(to="origin.project")),
        ],
    ),
"""


def source(operations: str, previous: str | None, comment: str = "") -> str:
    deps = f'[("origin", "{previous}")]' if previous else "[]"
    return (
        f"{comment}\nfrom django.conf import settings\n"
        "from django.db import migrations, models\n\n\n"
        "class Migration(migrations.Migration):\n"
        f"    dependencies = {deps}\n\n"
        f"    operations = [\n{operations}\n    ]\n"
    )


class Tree(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.folder = self.root / "origin" / "migrations"
        self.folder.mkdir(parents=True)
        self.previous = None
        self.number = 0
        self.add(BASE)

    def add(self, operations: str, comment: str = "") -> Path:
        self.number += 1
        name = f"{self.number:04d}_m"
        path = self.folder / f"{name}.py"
        path.write_text(source(operations, self.previous, comment))
        self.previous = name
        return path

    def judge(self, operations: str, comment: str = ""):
        return compat.check(self.root, {self.add(operations, comment)})

    def breaks(self, operations: str) -> list[str]:
        return [what for _, what in self.judge(operations).breaks]

    def assert_fine(self, operations: str):
        result = self.judge(operations)
        self.assertEqual((result.breaks, result.look), ([], []))


class RemovalTests(Tree):
    def test_a_removed_column(self):
        self.assertEqual(
            self.breaks('migrations.RemoveField(model_name="task", name="note"),'),
            ["removes column Task.note"],
        )

    def test_a_removed_model(self):
        self.assertEqual(
            self.breaks('migrations.DeleteModel(name="Task"),'), ["drops the table of Task"]
        )

    def test_a_removed_many_to_many(self):
        self.assertEqual(
            self.breaks('migrations.RemoveField(model_name="task", name="watchers"),'),
            ["drops the join table of Task.watchers"],
        )

    def test_a_renamed_column(self):
        self.assertEqual(
            self.breaks('migrations.RenameField("task", "title", "name"),'),
            ["renames column Task.title to name"],
        )

    def test_a_field_renamed_over_the_same_column_is_fine(self):
        self.add(
            'migrations.AddField("task", "label", '
            'models.CharField(db_column="label_text", null=True)),'
        )
        self.add(
            'migrations.AlterField("task", "label", '
            'models.CharField(db_column="label_text", null=True, blank=True)),'
        )
        self.assert_fine('migrations.RenameField("task", "label", "caption"),')

    def test_a_renamed_model(self):
        self.assertEqual(
            self.breaks('migrations.RenameModel(old_name="Task", new_name="Ticket"),'),
            ["renames model Task to Ticket, which renames its table"],
        )

    def test_a_renamed_model_that_keeps_its_table_still_renames_join_columns(self):
        table = 'migrations.AlterModelTable(name="project", table="origin_project"),'
        self.add(table)
        # `Task.watchers` points at it: the join table has a `project_id` column.
        self.assertEqual(
            self.breaks('migrations.RenameModel("Project", "Board"),'),
            ["renames model Project to Board, which renames a column of its join table"],
        )

    def test_a_renamed_model_that_keeps_its_table_and_has_no_join_table(self):
        self.add(
            'migrations.RemoveField("task", "watchers"),\n'
            'migrations.AlterModelTable(name="project", table="origin_project"),'
        )
        self.assert_fine('migrations.RenameModel("Project", "Board"),')

    def test_a_table_moved(self):
        self.assertEqual(
            self.breaks('migrations.AlterModelTable(name="task", table="tickets"),'),
            ["moves Task to another table"],
        )

    def test_a_column_name_changed_by_alter_field(self):
        self.assertEqual(
            self.breaks(
                'migrations.AlterField("task", "title", '
                'models.CharField(db_column="name", max_length=100)),'
            ),
            ["renames the column of Task.title"],
        )


class RequiredTests(Tree):
    def add_field(self, field: str) -> str:
        return f'migrations.AddField(model_name="task", name="x", field={field}),'

    def test_a_required_column_with_only_djangos_default(self):
        self.assertEqual(
            self.breaks(self.add_field('models.CharField(default="", max_length=8)')),
            ["adds required column Task.x with no database default"],
        )

    def test_a_required_column_with_a_database_default(self):
        self.assert_fine(self.add_field('models.CharField(db_default="", max_length=8)'))

    def test_a_nullable_column(self):
        self.assert_fine(self.add_field("models.IntegerField(null=True)"))

    def test_a_many_to_many_has_no_column(self):
        self.assert_fine(self.add_field('models.ManyToManyField(to="origin.project")'))

    def test_a_required_column_on_a_model_this_change_creates(self):
        self.assert_fine(
            'migrations.CreateModel(name="New", fields=[]),\n'
            'migrations.AddField("new", "x", models.IntegerField()),\n'
            'migrations.RemoveField("new", "x"),'
        )

    def test_a_column_made_required(self):
        self.assertEqual(
            self.breaks('migrations.AlterField("task", "note", models.TextField()),'),
            ["makes column Task.note required with no database default"],
        )

    def test_a_database_default_taken_off_a_required_column(self):
        self.assertEqual(
            self.breaks('migrations.AlterField("task", "rank", models.IntegerField(default=0)),'),
            ["takes the database default off required column Task.rank"],
        )

    def test_a_column_added_as_optional_then_made_required(self):
        for first, then in (
            ("models.IntegerField(null=True)", "models.IntegerField()"),
            ("models.IntegerField(db_default=0)", "models.IntegerField()"),
        ):
            with self.subTest(first):
                added = self.add(f'migrations.AddField("task", "x", {first}),')
                required = self.add(f'migrations.AlterField("task", "x", {then}),')
                result = compat.check(self.root, {added, required})
                self.assertEqual(
                    result.breaks,
                    [
                        (
                            f"origin/migrations/{required.name}",
                            "adds required column Task.x with no database default",
                        )
                    ],
                )
                self.setUp()

    def test_a_column_added_and_dropped_by_the_same_change(self):
        first = self.add('migrations.AddField("task", "x", models.IntegerField(null=True)),')
        second = self.add('migrations.RemoveField("task", "x"),')
        self.assertEqual(compat.check(self.root, {first, second}).breaks, [])


class TypeTests(Tree):
    def alter(self, name: str, field: str) -> str:
        return f'migrations.AlterField(model_name="task", name="{name}", field={field}),'

    def test_a_shorter_varchar(self):
        self.assertEqual(
            self.breaks(self.alter("title", "models.CharField(max_length=50)")),
            ["changes the type of Task.title (varchar(100) to varchar(50))"],
        )

    def test_a_longer_varchar_or_text_takes_what_the_old_code_writes(self):
        self.assert_fine(self.alter("title", "models.CharField(max_length=200)"))
        self.assert_fine(self.alter("title", "models.TextField()"))

    def test_a_number_into_text(self):
        self.assertEqual(len(self.breaks(self.alter("rank", "models.JSONField(db_default=0)"))), 1)

    def test_a_wider_number_but_not_one_that_refuses_negatives(self):
        self.assert_fine(self.alter("rank", "models.BigIntegerField(db_default=0)"))
        self.assertEqual(
            len(self.breaks(self.alter("rank", "models.PositiveBigIntegerField(db_default=0)"))), 1
        )

    def test_a_key_that_points_elsewhere(self):
        self.assertEqual(
            len(
                self.breaks(
                    self.alter(
                        "project",
                        "models.ForeignKey(on_delete=models.CASCADE, to=settings.AUTH_USER_MODEL)",
                    )
                )
            ),
            1,
        )

    def test_a_key_that_only_changes_how_django_treats_it(self):
        # Naming the primary key in `to_field` says what was already so.
        self.assert_fine(
            self.alter(
                "project",
                'models.ForeignKey(on_delete=models.PROTECT, related_name="t", '
                'to="origin.project", to_field="id")',
            )
        )


class PersonAndStateTests(Tree):
    def test_run_sql_and_run_python_are_noted_not_stopped(self):
        result = self.judge(
            'migrations.RunSQL("ALTER TABLE x DROP COLUMN y"),\nmigrations.RunPython(fill),'
        )
        self.assertEqual(result.breaks, [])
        self.assertEqual([why for _, why in result.look], ["runs RunSQL", "runs RunPython"])

    def test_operations_written_another_way_are_still_read_or_noted(self):
        path = self.folder / "0002_m.py"
        removal = 'migrations.RemoveField("task", "note")'
        path.write_text(
            source(removal + ",", "0001_m").replace("operations = [", "operations: list = [")
        )
        self.assertEqual(len(compat.check(self.root, {path}).breaks), 1)
        for later in (
            f"    operations += [{removal}]\n",
            f"    operations.append({removal})\n",
            f"\nMigration.operations = [{removal}]\n",
        ):
            with self.subTest(later):
                path.write_text(source("", "0001_m") + later)
                self.assertIn("cannot read", compat.check(self.root, {path}).look[0][1])

    def test_the_state_operations_of_run_sql_are_replayed(self):
        self.add(
            'migrations.RunSQL("SELECT 1", state_operations=['
            'migrations.AddField("task", "y", models.TextField(null=True))]),'
        )
        self.assertEqual(
            self.breaks('migrations.AlterField("task", "y", models.TextField()),'),
            ["makes column Task.y required with no database default"],
        )

    def test_operations_built_in_a_loop_are_noted(self):
        path = self.folder / "0002_m.py"
        path.write_text(
            source("", "0001_m").replace(
                "operations = [\n\n    ]",
                "operations = [migrations.RunSQL(n) for n in NAMES]",
            )
        )
        self.assertEqual([w for _, w in compat.check(self.root, {path}).look], ["runs RunSQL"])

    def test_an_unknown_operation_is_noted(self):
        result = self.judge("something.Custom(),")
        self.assertIn("cannot read", result.look[0][1])

    def test_a_state_only_removal_is_not_a_removal(self):
        self.assert_fine(
            "migrations.SeparateDatabaseAndState(state_operations=["
            'migrations.RemoveField(model_name="task", name="note")]),'
        )

    def test_a_removal_in_the_database_operations_is_one(self):
        self.assertEqual(
            self.breaks(
                "migrations.SeparateDatabaseAndState(database_operations=["
                'migrations.RemoveField(model_name="task", name="note")]),'
            ),
            ["removes column Task.note"],
        )

    def test_earlier_migrations_are_not_judged_again(self):
        self.add('migrations.RemoveField("task", "note"),')
        self.assert_fine('migrations.AddField("task", "note", models.TextField(null=True)),')


class PassLineTests(Tree):
    REMOVE = 'migrations.RemoveField(model_name="task", name="note"),'

    def test_the_line_names_a_pull_request_or_a_release(self):
        for comment in (
            "# unused-since: #1987",
            "# unused-since: genos-api#1987",
            "# unused-since: https://github.com/genos-tech/genos-api/pull/1987",
            "# unused-since: the release of 2026-12-28",
        ):
            with self.subTest(comment):
                result = self.judge(self.REMOVE, comment)
                self.assertEqual(result.breaks, [])
                self.assertIn("unused since", result.passed[0][1])
                self.assertEqual(
                    self.breaks('migrations.AlterModelTable("task", "tickets"),'),
                    ["moves Task to another table"],
                    "a line in one file does not pass another",
                )
                self.setUp()

    def test_a_line_that_names_nothing_does_not_pass(self):
        for comment in (
            "# unused-since: a while ago",
            "# unused-since:",
            'NOTE = "# unused-since: #1987"',
        ):
            with self.subTest(comment):
                self.assertEqual(len(self.judge(self.REMOVE, comment).breaks), 1)
                self.setUp()


def git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@skipUnless(shutil.which("git"), "needs git (CI has it)")
class CommandTests(Tree):
    """As the workflow runs it: the migrations checked are the ones the base lacks."""

    def setUp(self):
        super().setUp()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "base")

    def run_check(self, *extra):
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(self.root), "--base", "HEAD", *extra],
            capture_output=True,
            text=True,
        )

    def test_a_change_without_a_migration_reads_nothing(self):
        (self.folder / "0001_m.py").write_text("def broken(:\n")  # changed, not added
        done = self.run_check()
        self.assertEqual((done.returncode, done.stdout), (0, "no new migrations\n"))

    def test_a_breaking_migration_fails_with_its_line_first(self):
        self.add('migrations.RemoveField("task", "note"),')
        git(self.root, "add", "-A")
        done = self.run_check()
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertTrue(
            done.stdout.startswith(
                "BREAKS LIVE: origin/migrations/0002_m.py removes column Task.note."
            ),
            done.stdout,
        )
        self.assertNotIn("::error", done.stdout)
        self.assertIn(
            "::error file=origin/migrations/0002_m.py::removes column Task.note",
            self.run_check("--annotate").stdout,
        )

    def test_a_safe_migration_passes(self):
        self.add('migrations.AddField("task", "x", models.IntegerField(null=True)),')
        git(self.root, "add", "-A")
        done = self.run_check()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("the live version keeps working", done.stdout)

    def test_what_cannot_be_read_is_not_a_pass(self):
        self.add("] broken [")
        git(self.root, "add", "-A")
        self.assertEqual(self.run_check().returncode, 2)

    def test_a_base_git_does_not_know_is_not_a_pass(self):
        done = subprocess.run(
            [sys.executable, str(SCRIPT), str(self.root), "--base", "nowhere"],
            capture_output=True,
        )
        self.assertEqual(done.returncode, 2)


class ReplayTests(TestCase):
    """What a column "was before" comes from replaying the migrations without Django. If that
    drifts from what Django builds, the check judges changes against tables that do not exist."""

    def test_the_replay_of_the_real_migrations_matches_djangos(self):
        django_models = MigrationLoader(None).project_state().models
        for folder in (ROOT / "origin/migrations", ROOT / "origin/search_engine/migrations"):
            app = folder.parent.name
            replay = compat.Replay(app)
            for migration in compat._in_order(
                {p.stem: compat._read_migration(p, app) for p in folder.glob("[0-9]*.py")}
            ):
                for operation in migration.operations:
                    replay.apply(operation, False, [], [])

            def shape(kind, null, db_default):
                return (kind, bool(null), db_default)

            ours = {
                (name, field): shape(column.kind, column.null, column.db_default)
                for name, model in replay.models.items()
                for field, column in model.fields.items()
            }
            theirs = {
                (name, field): shape(type(f).__name__, f.null, f.has_db_default())
                for (label, name), model in django_models.items()
                if label == app
                for field, f in model.fields.items()
            }
            self.assertEqual(ours, theirs, app)
