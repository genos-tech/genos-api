#!/usr/bin/env python3
"""Fail when a new migration would break the version that is live (MIP-4089).

The pre-deploy step runs `migrate` while the previous release is still serving, so
until the swap the OLD code works on the NEW tables. This reads the operations of
the migrations a change adds and fails on the ones the old code cannot live with:
a column, model or table removed or renamed, a column that becomes required with
no database default, and a column type the old code cannot write. `RunSQL` and
`RunPython` are only noted: what they do cannot be read, so a person must look.

The way to pass, once the live code has stopped using the thing, is a comment
line in the migration file naming the pull request or the release date:

    # unused-since: #1987

Like `check_migration_leaves.py` it needs no install and it only PARSES the files
(`ast`): it runs on open pull requests in a job that can post statuses, so it
must never import or run what it reads. To know what a column was before, it
replays the earlier migrations of each app.

usage: check_migration_compat.py <repo_root> --base <git ref> [--annotate]
       (the migrations checked are the ones in <repo_root> that <ref> lacks)
exit 0: nothing breaks.  exit 1: something would, printed.  exit 2: could not read.
"""

from __future__ import annotations

import argparse
import ast
import copy
import io
import re
import subprocess
import sys
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

USER_MODEL = "origin.customuser"  # `settings.AUTH_USER_MODEL`, which is not read here

PASS_LINE = re.compile(r"^#\s*unused-since:\s*(.+?)\s*$")
# A pull request (#12, repo#12, its URL) or the date of a release.
REFERENCE = re.compile(r"#\d+|/pull/\d+|\b\d{4}-\d{2}-\d{2}\b")

FOREIGN_KEYS = {"ForeignKey", "OneToOneField"}
# No column, or one the database fills by itself.
NEVER_REQUIRED = {
    "ManyToManyField",
    "GeneratedField",
    "AutoField",
    "BigAutoField",
    "SmallAutoField",
}

TEXT = {
    "TextField",
    "DecryptingTextField",
    "EncryptedTextField",
    "EncryptedPIITextField",
    "EncryptedCharField",
    "EncryptedEmailField",
}
# varchar columns and Django's default length for each (None: no limit).
VARCHAR = {
    "CharField": None,
    "DecryptingCharField": None,
    "EmailField": 254,
    "DecryptingEmailField": 254,
    "URLField": 200,
    "SlugField": 50,
    "FileField": 100,
    "ImageField": 100,
    "FilePathField": 100,
}
# (size, only zero and up)
INTEGERS = {
    "SmallIntegerField": (2, False),
    "SmallAutoField": (2, False),
    "PositiveSmallIntegerField": (2, True),
    "IntegerField": (4, False),
    "AutoField": (4, False),
    "PositiveIntegerField": (4, True),
    "BigIntegerField": (8, False),
    "BigAutoField": (8, False),
    "PositiveBigIntegerField": (8, True),
}

# Operations that neither remove anything nor make a column required.
HARMLESS = {
    "AddConstraint",
    "AddConstraintNotValid",
    "AddIndex",
    "AddIndexConcurrently",
    "AlterIndexTogether",
    "AlterModelManagers",
    "AlterModelOptions",
    "AlterOrderWithRespectTo",
    "AlterUniqueTogether",
    "BloomExtension",
    "BtreeGinExtension",
    "BtreeGistExtension",
    "CITextExtension",
    "CreateCollation",
    "CreateExtension",
    "HStoreExtension",
    "RemoveConstraint",
    "RemoveIndex",
    "RemoveIndexConcurrently",
    "RenameIndex",
    "TrigramExtension",
    "UnaccentExtension",
    "ValidateConstraint",
}

# Positional arguments, for an operation written without their names.
SIGNATURES = {
    "CreateModel": ("name", "fields", "options"),
    "DeleteModel": ("name",),
    "RenameModel": ("old_name", "new_name"),
    "AlterModelTable": ("name", "table"),
    "AddField": ("model_name", "name", "field"),
    "AlterField": ("model_name", "name", "field"),
    "RemoveField": ("model_name", "name"),
    "RenameField": ("model_name", "old_name", "new_name"),
    "SeparateDatabaseAndState": ("database_operations", "state_operations"),
    "RunSQL": ("sql", "reverse_sql", "state_operations"),
}


class Unreadable(Exception):
    pass


def _literal(node: ast.AST | None):
    if node is None:
        return None
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError, TypeError):
        return None


def _last_name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _clean(text: str) -> str:
    """Names come from the file under test: keep them from starting a new log line."""
    return "".join(c if c.isprintable() else "?" for c in text)


@dataclass
class Column:
    """A model field, as far as its column is concerned."""

    kind: str
    kwargs: dict[str, ast.AST]
    args: list[ast.AST]
    new: bool = False  # added by the migrations under test: the live code has never seen it

    @classmethod
    def read(cls, node: ast.AST | None, new: bool) -> Column | None:
        if not isinstance(node, ast.Call):
            return None
        kwargs = {k.arg: k.value for k in node.keywords if k.arg}
        return cls(_last_name(node.func), kwargs, list(node.args), new)

    @property
    def null(self) -> bool:
        return _literal(self.kwargs.get("null")) is True

    @property
    def db_default(self) -> bool:
        node = self.kwargs.get("db_default")
        return node is not None and not (isinstance(node, ast.Constant) and node.value is None)

    @property
    def required_without_default(self) -> bool:
        return not self.null and not self.db_default and self.kind not in NEVER_REQUIRED

    def column_name(self, name: str) -> str:
        given = _literal(self.kwargs.get("db_column"))
        if given:
            return str(given)
        return f"{name}_id" if self.kind in FOREIGN_KEYS else name

    @property
    def own_join_table(self) -> bool:
        """A many-to-many whose table Django names after the field."""
        return (
            self.kind == "ManyToManyField"
            and "through" not in self.kwargs
            and "db_table" not in self.kwargs
        )

    @property
    def target(self) -> str:
        node = self.kwargs.get("to") or (self.args[0] if self.args else None)
        if node is None:
            return ""
        value = _literal(node)
        if value is None:
            value = ast.unparse(node)
            if value == "settings.AUTH_USER_MODEL":
                value = USER_MODEL
        return str(value).lower()

    @property
    def type_name(self) -> str:
        if self.kind in FOREIGN_KEYS:
            to_field = _literal(self.kwargs.get("to_field"))
            return f"a key to {self.target}" + (f".{to_field}" if to_field else "")
        if self.kind in TEXT:
            return "text"
        if self.kind in VARCHAR:
            length = self.max_length
            return f"varchar({length})" if length else "varchar"
        return self.kind

    @property
    def max_length(self) -> int | None:
        value = _literal(self.kwargs.get("max_length"))
        return value if isinstance(value, int) else VARCHAR.get(self.kind)


def old_code_can_write(old: Column, new: Column) -> bool:
    """Whether a value the old code writes into `old` still fits the column `new` describes.
    Two keys are compared by what they point at, which `Replay.pointed_at` knows."""
    if old.kind in FOREIGN_KEYS or new.kind in FOREIGN_KEYS:
        return old.kind in FOREIGN_KEYS and new.kind in FOREIGN_KEYS
    if new.kind in TEXT:
        return old.kind in TEXT or old.kind in VARCHAR
    if new.kind in VARCHAR:
        if old.kind not in VARCHAR:
            return False
        if new.max_length is None:
            return True
        return old.max_length is not None and old.max_length <= new.max_length
    if old.kind in INTEGERS and new.kind in INTEGERS:
        old_size, old_positive = INTEGERS[old.kind]
        new_size, new_positive = INTEGERS[new.kind]
        return new_size >= old_size and (old_positive or not new_positive)
    if old.kind == new.kind == "DecimalField":
        sizes = [
            (_literal(c.kwargs.get("max_digits")), _literal(c.kwargs.get("decimal_places")))
            for c in (old, new)
        ]
        if not all(isinstance(v, int) for pair in sizes for v in pair):
            return False
        (old_digits, old_places), (new_digits, new_places) = sizes
        return new_places >= old_places and new_digits - new_places >= old_digits - old_places
    return old.kind == new.kind


@dataclass
class Model:
    name: str
    fields: dict[str, Column] = field(default_factory=dict)
    options: dict[str, object] = field(default_factory=dict)
    new: bool = False

    @property
    def has_table(self) -> bool:
        return self.options.get("managed") is not False and self.options.get("proxy") is not True


@dataclass
class Migration:
    app: str
    name: str
    path: Path
    deps: set[str]  # of the same app
    replaces: set[str]
    operations: list[ast.AST]


@dataclass
class Result:
    breaks: list[tuple[str, str]] = field(default_factory=list)  # (file, what)
    passed: list[tuple[str, str]] = field(default_factory=list)  # (file, what, with the line)
    look: list[tuple[str, str]] = field(default_factory=list)  # (file, why a person must)


def _read_operations(node: ast.AST) -> list[ast.AST]:
    """The elements of an `operations = ...` value; a part that is not a list stays as it is."""
    if isinstance(node, (ast.List, ast.Tuple)):
        return [op for element in node.elts for op in _read_operations(element)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _read_operations(node.left) + _read_operations(node.right)
    if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
        return [node.elt]
    if isinstance(node, ast.Starred):
        return _read_operations(node.value)
    return [node]


def _read_migration(path: Path, app: str) -> Migration:
    tree = ast.parse(path.read_text(), filename=str(path))
    found = Migration(app, path.stem, path, set(), set(), [])
    for node in ast.walk(tree):
        if not (isinstance(node, ast.ClassDef) and node.name == "Migration"):
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                target = _last_name(stmt.targets[0])
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                target = _last_name(stmt.target)
            else:
                continue
            if target == "operations":
                found.operations = _read_operations(stmt.value)
            elif target in ("dependencies", "replaces") and isinstance(
                stmt.value, (ast.List, ast.Tuple)
            ):
                for element in stmt.value.elts:
                    item = _literal(element)
                    if isinstance(item, (tuple, list)) and len(item) == 2 and item[0] == app:
                        getattr(found, "deps" if target == "dependencies" else target).add(
                            str(item[1])
                        )
    if any(_adds_operations(node) for node in ast.walk(tree)):
        # What is added cannot be replayed: the sentinel is read as "a person must look".
        found.operations.append(ast.Constant("operations added to after they are written"))
    return found


def _adds_operations(node: ast.AST) -> bool:
    """`operations += [...]`, `operations.append(...)`, `Migration.operations = ...`."""
    if isinstance(node, ast.AugAssign):
        return _last_name(node.target) == "operations"
    if isinstance(node, ast.Assign):
        return any(isinstance(t, ast.Attribute) and t.attr == "operations" for t in node.targets)
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("append", "extend", "insert")
        and _last_name(node.func.value) == "operations"
    )


def _in_order(migrations: dict[str, Migration]) -> list[Migration]:
    done: set[str] = set()
    order: list[Migration] = []
    waiting = sorted(migrations)
    while waiting:
        ready = [
            n for n in waiting if all(d in done or d not in migrations for d in migrations[n].deps)
        ]
        if not ready:
            raise Unreadable(f"the dependencies go in a circle: {', '.join(waiting[:3])}")
        # One at a time, so that the order is the same on every run.
        done.add(ready[0])
        order.append(migrations[ready[0]])
        waiting.remove(ready[0])
    return order


class Replay:
    """One app's tables, built up one operation at a time."""

    def __init__(self, app: str):
        self.app = app
        self.models: dict[str, Model] = {}

    def model(self, name: str) -> Model:
        # Missing only if an earlier operation could not be read: judged as a live one.
        return self.models.setdefault(name.lower(), Model(name))

    def pointed_at(self, column: Column) -> tuple[str, str]:
        """The model a key points at, and the field: its primary key unless it names another."""
        app, _, name = column.target.rpartition(".")
        model = self.models.get(name) if app in ("", self.app) else None
        primary = next(
            (
                field_name
                for field_name, c in (model.fields if model else {}).items()
                if _literal(c.kwargs.get("primary_key")) is True
            ),
            "id",
        )
        return column.target, str(_literal(column.kwargs.get("to_field")) or primary)

    def table(self, model: Model) -> str:
        return str(model.options.get("db_table") or f"{self.app}_{model.name.lower()}")

    def apply(self, node: ast.AST, new: bool, breaks: list[str], look: list[str]) -> None:
        """Changes the tables as `node` says. When `new`, what the live code cannot
        live with goes into `breaks`, what only a person can judge into `look`."""
        name = _last_name(node.func) if isinstance(node, ast.Call) else ""
        if name in HARMLESS:
            return
        if name == "RunPython":
            look.append(f"runs {name}")
            return
        if name not in SIGNATURES:
            look.append(f"has an operation this check cannot read ({name or 'not a call'})")
            return
        args = dict(zip(SIGNATURES[name], node.args))
        args.update({k.arg: k.value for k in node.keywords if k.arg})

        if name == "RunSQL":
            look.append(f"runs {name}")
        if name in ("RunSQL", "SeparateDatabaseAndState"):
            # State only changes what Django remembers: nothing happens to a table.
            database = copy.deepcopy(self)
            for op in _read_operations(args.get("database_operations") or ast.List(elts=[])):
                database.apply(op, new, breaks, look)
            for op in _read_operations(args.get("state_operations") or ast.List(elts=[])):
                self.apply(op, new, [], [])
            return

        texts = {key: _literal(args.get(key)) for key in SIGNATURES[name] if "name" in key}
        if not all(isinstance(v, str) for v in texts.values()):
            look.append(f"has a {name} whose names are not written out")
            return
        handler = getattr(self, f"_{name}")
        for what in handler(args, texts, new, look):
            if new:
                breaks.append(what)

    def _CreateModel(self, args, texts, new, look):
        model = Model(texts["name"], new=new)
        options = args.get("options")
        if isinstance(options, ast.Dict):
            for key, value in zip(options.keys, options.values):
                if _literal(key) is not None:
                    model.options[_literal(key)] = _literal(value)
        fields = args.get("fields")
        for element in fields.elts if isinstance(fields, (ast.List, ast.Tuple)) else []:
            if isinstance(element, (ast.List, ast.Tuple)) and len(element.elts) == 2:
                column = Column.read(element.elts[1], new)
                if column:
                    model.fields[str(_literal(element.elts[0]))] = column
        self.models[model.name.lower()] = model
        return []

    def _DeleteModel(self, args, texts, new, look):
        model = self.model(texts["name"])
        self.models.pop(model.name.lower())
        if not model.new and model.has_table:
            yield f"drops the table of {model.name}"

    def _RenameModel(self, args, texts, new, look):
        model = self.model(texts["old_name"])
        self.models.pop(model.name.lower())
        old_name, old_table = model.name, self.table(model)
        model.name = texts["new_name"]
        self.models[model.name.lower()] = model
        for other in self.models.values():
            for column in other.fields.values():
                if column.target == f"{self.app}.{old_name}".lower():
                    column.kwargs["to"] = ast.Constant(f"{self.app}.{model.name}".lower())
        if model.new or not model.has_table:
            return
        if old_table != self.table(model):
            yield f"renames model {old_name} to {model.name}, which renames its table"
        elif old_name.lower() != model.name.lower() and self._in_a_join_table(model):
            yield (
                f"renames model {old_name} to {model.name}, which renames a column of its "
                "join table"
            )

    def _in_a_join_table(self, model: Model) -> bool:
        """Whether a join table that Django made has a column named after `model`."""
        itself = f"{self.app}.{model.name}".lower()
        return any(
            column.kind == "ManyToManyField"
            and "through" not in column.kwargs
            and not column.new
            and (other is model or column.target == itself)
            for other in self.models.values()
            for column in other.fields.values()
        )

    def _AlterModelTable(self, args, texts, new, look):
        model = self.model(texts["name"])
        old_table = self.table(model)
        model.options["db_table"] = _literal(args.get("table"))
        if not model.new and model.has_table and old_table != self.table(model):
            yield f"moves {model.name} to another table"

    def _AddField(self, args, texts, new, look):
        model = self.model(texts["model_name"])
        column = Column.read(args.get("field"), new)
        if column is None:
            look.append(f"adds {model.name}.{texts['name']} with a field this check cannot read")
            return
        model.fields[texts["name"]] = column
        if not model.new and model.has_table and column.required_without_default:
            yield f"adds required column {model.name}.{texts['name']} with no database default"

    def _RemoveField(self, args, texts, new, look):
        model = self.model(texts["model_name"])
        column = model.fields.pop(texts["name"], None)
        if model.new or not model.has_table or (column and column.new):
            return
        label = f"{model.name}.{texts['name']}"
        if column and column.kind == "ManyToManyField":
            if column.own_join_table:
                yield f"drops the join table of {label}"
        else:
            yield f"removes column {label}"

    def _RenameField(self, args, texts, new, look):
        model = self.model(texts["model_name"])
        old_name, new_name = texts["old_name"], texts["new_name"]
        column = model.fields.pop(old_name, None)
        if column:
            model.fields[new_name] = column
        if model.new or not model.has_table or (column and column.new):
            return
        label = f"{model.name}.{old_name} to {new_name}"
        if column and column.kind == "ManyToManyField":
            if column.own_join_table:
                yield f"renames {label}, which renames its join table"
        elif not column or column.column_name(old_name) != column.column_name(new_name):
            yield f"renames column {label}"

    def _AlterField(self, args, texts, new, look):
        model = self.model(texts["model_name"])
        name = texts["name"]
        old = model.fields.get(name)
        column = Column.read(args.get("field"), bool(old and old.new))
        if column is None:
            look.append(f"changes {model.name}.{name} to a field this check cannot read")
            return
        model.fields[name] = column
        if model.new or not model.has_table:
            return
        label = f"{model.name}.{name}"
        if old and old.new:
            # The live code has never heard of it, so it inserts rows without it.
            if column.required_without_default and not old.required_without_default:
                yield f"adds required column {label} with no database default"
            return
        if old is None:
            look.append(f"changes {label}, whose old form this check could not find")
            return
        if "ManyToManyField" in (old.kind, column.kind):
            if old.target != column.target or old.own_join_table != column.own_join_table:
                look.append(f"changes the join table of {label}")
            return
        if old.column_name(name) != column.column_name(name):
            yield f"renames the column of {label}"
        if not old_code_can_write(old, column) or (
            column.kind in FOREIGN_KEYS and self.pointed_at(old) != self.pointed_at(column)
        ):
            yield f"changes the type of {label} ({old.type_name} to {column.type_name})"
        if column.kind in NEVER_REQUIRED or column.null:
            return
        # Old code writes NULL for a nullable column it was given no value for, unless
        # its own field said to leave the column to the database.
        if old.null and not (old.db_default and column.db_default):
            yield f"makes column {label} required with no database default"
        elif not old.null and old.db_default and not column.db_default:
            yield f"takes the database default off required column {label}"


def pass_line(text: str) -> str | None:
    """What the file's `# unused-since:` comment names, if it names anything."""
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                match = PASS_LINE.match(token.string)
                if match and REFERENCE.search(match.group(1)):
                    return _clean(match.group(1))
    except (tokenize.TokenError, SyntaxError):
        return None
    return None


def check(root: Path, added: set[Path]) -> Result:
    """Judges the migration files in `added` (paths under `root`)."""
    result = Result()
    added = {p.resolve() for p in added}
    for folder in sorted({p.parent for p in added}):
        app = folder.parent.name
        migrations = {p.stem: _read_migration(p, app) for p in folder.glob("[0-9]*.py")}
        replay = Replay(app)
        for migration in _in_order(migrations):
            new = migration.path.resolve() in added
            where = _clean(migration.path.resolve().relative_to(root.resolve()).as_posix())
            if migration.replaces & set(migrations):
                # A squash says again what the files it replaces already said.
                if new:
                    result.look.append((where, "replaces other migrations"))
                continue
            breaks: list[str] = []
            look: list[str] = []
            for operation in migration.operations:
                replay.apply(operation, new, breaks, look)
            if not new:
                continue
            named = pass_line(migration.path.read_text()) if breaks else None
            for what in breaks:
                if named:
                    result.passed.append((where, f"{_clean(what)} (unused since {named})"))
                else:
                    result.breaks.append((where, _clean(what)))
            result.look.extend((where, _clean(why)) for why in dict.fromkeys(look))
    return result


def added_migrations(root: Path, base: str) -> set[Path]:
    """The migration files in the working tree of `root` that `base` does not have."""
    done = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "diff",
            "--relative",
            "--name-only",
            "-z",
            "--no-renames",
            "--diff-filter=A",
            base,
            "--",
        ],
        capture_output=True,
    )
    if done.returncode != 0:
        raise Unreadable(f"git diff against {base} failed: {done.stderr.decode(errors='replace')}")
    found = set()
    for name in done.stdout.decode(errors="surrogateescape").split("\0"):
        path = Path(name)
        if path.parent.name == "migrations" and path.suffix == ".py" and path.name[:1].isdigit():
            found.add(root / path)
    return found


def report(result: Result, annotate: bool) -> None:
    # The summary lines come first: the commit status takes its text from them.
    for where, what in result.breaks:
        print(f"BREAKS LIVE: {where} {what}.")
    for where, why in result.look:
        print(f"LOOK: {where} {why}: a person must check that the live version still works.")
    for where, what in result.passed:
        print(f"allowed: {where} {what}.")
    if annotate:
        for level, items in (("error", result.breaks), ("warning", result.look)):
            for where, what in items:
                safe = where.replace("%", "%25").replace(",", "%2C").replace(":", "%3A")
                print(f"::{level} file={safe}::{what.replace('%', '%25')}")
    if result.breaks:
        print(
            "\nThe version that is live works on the new tables until the new one is deployed: "
            "add first, remove in a later release. A new column needs db_default or null=True "
            "(Django's `default` is not in the database). If the live code has already stopped "
            "using it, say so in the migration file with the pull request or the release date:\n"
            "    # unused-since: #1987\n"
            "    # unused-since: 2026-12-28"
        )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", type=Path)
    parser.add_argument("--base", required=True)
    parser.add_argument("--annotate", action="store_true")
    args = parser.parse_args(argv[1:])
    try:
        added = added_migrations(args.root, args.base)
        if not added:
            print("no new migrations")
            return 0
        result = check(args.root, added)
    except (OSError, SyntaxError, ValueError, RecursionError, Unreadable) as exc:
        print(f"could not read the migrations: {exc}", file=sys.stderr)
        return 2
    report(result, args.annotate)
    if not (result.breaks or result.look or result.passed):
        print(f"{len(added)} new migration(s): the live version keeps working.")
    return 1 if result.breaks else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
