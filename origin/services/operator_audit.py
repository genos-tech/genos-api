"""Audit every management command run in production (MIP-2260).

Django admin is off, so every operator action is a `railway ssh` command.
Only `operator_cutoff` wrote an audit row; everything else typed at a shell
left no trace of who did what. `install()` (called from `OriginConfig.ready`)
wraps `BaseCommand.run_from_argv`, the one entry point of a process started as
`python manage.py <name>`, so a command run from inside another one
(`call_command`) is not counted twice.

Only when `RAILWAY_ENVIRONMENT=production`. What is written:

- **A person at a shell** (no `--heartbeat`): two `ops.command` rows, one at the
  start (`phase=started`) and one at the end (`phase=finished` or `failed`, with
  the duration and the exit status). Source `operator`, actor label
  `os:<user>`. A command that is neither in `ALLOWED_INTERACTIVE` nor in
  `ALLOWED_WITHOUT_ARGS` and run bare also writes an `alert.ops_command_unlisted` row, which
  opens an `OpsAlert` that `ops_alert_tick` mails (the alert states the command name and nothing
  else). `ALLOWED_EXACT_ARGV` lists a command that is quiet with one exact argument list
  (the file purge run that backend-django starts itself). Two other runs it starts vary per run,
  so each has its own shape check: `_is_team_index_child` (the one-team search indexing run after
  a sign-up or join) and `_is_schedule_run_child` (a schedule's "Run now").
- **`shell`** writes `ops.shell_opened` and `ops.shell_closed` and is never on
  the allowlist, so it alerts too. What is typed inside it is NOT captured:
  the row says that a shell was open, not what ran in it. The arguments of
  `shell` are dropped altogether (`-c "<code>"` is code).
- **A cron** (started with `--heartbeat <name>`, set only by the railway
  config): one INFO log line per run, no row. `CronHeartbeat` already records
  every run, and a tick every minute would bury the audit trail. On the web
  service no cron runs but a person's shell does, so there the flag changes
  nothing: the command is audited as a person's.
- **An inline script** that loads Django (`python -c "..."`, `python -` or a
  piped script, the bare REPL, `python some_script.py`): `ops.command` rows
  named `python -c`, `python -` or `python some_script.py`, `phase=started`
  and `phase=exited` (the exit status is not known), and always an unlisted
  alert. The code is NOT captured. `record_inline_script` is called from
  `OriginConfig.ready`, i.e. by `django.setup()`.

**Not covered:** a process that never loads Django (`psql`, a script that opens
its own database connection, `railway connect`). Whoever has a shell on the
container has the database credentials, so no hook inside the app can be.

**Arguments** are never stored raw. The value of any flag whose name suggests
a person or a secret (`--email`, `--token`, ...) becomes `[REDACTED]`; every
other token goes through `apis.log_redaction.redact` and `mask_email`, and is
cut to a length limit.

**It never raises.** A failure to write an audit row logs at ERROR and the
command goes ahead, as `record_security_event` does for every other row.
"""

from __future__ import annotations

import atexit
import getpass
import logging
import os
import re
import sys
import time
import uuid
import warnings
from datetime import datetime

from django.core.management.base import BaseCommand

from apis.log_redaction import MASK, redact
from origin.models.common.security_event_models import SecurityAction, SecuritySource
from origin.services.pii_mask import mask_email
from origin.services.security_events import record_security_event

logger = logging.getLogger(__name__)

# Commands an operator may run by hand without raising an alert: deploy steps, read-only checks and
# planned runbook steps. A name here is quiet with ANY arguments, so a command belongs only if none
# of its flags can grant access, move data out or destroy data.
# `operator_cutoff` and `operator_access_report` are here because they write their own, richer rows.
ALLOWED_INTERACTIVE = frozenset(
    {
        "check",
        "collectstatic",
        "help",
        # Only changes what reports count and whether the web app sends analytics: no access,
        # no data out, nothing destroyed. Writes its own row (ids and the operator).
        "mark_internal_account",
        "migrate",
        "operator_access_report",  # ids and counts about one credential; writes its own row
        "operator_cutoff",
        "record_rotation",  # SECRET_ROTATION.md: writes nothing but its own audit rows
        "rotate_field_keys",  # SECRET_ROTATION.md: re-encrypts in place; prints ids and counts
        "rotation_check",  # SECRET_ROTATION.md: fingerprints and booleans, never a value
        "read_alert_counts",  # ALERTS.md: how often the read alerts fired; counts only
        "showmigrations",
        "sync_official_skills",  # publishes the catalog shipped in the image; prints slugs only
        "throttle_denials",  # RAILWAY_DEPLOY: 429 counts per scope
        "version",
    }
)

# Quiet only when run with NO argument at all; any flag alerts (argparse takes abbreviations, so
# naming the bad flags would not be enough).
ALLOWED_WITHOUT_ARGS = frozenset(
    {
        "media_check",  # BACKUP_RESTORE: counts per field; `--list` prints file paths
        # MIP-795: bare it is a dry run that prints one count and sends nothing. `--apply` mails
        # the owners, so it alerts (the cron's own form is in `ALLOWED_EXACT_ARGV`).
        "notify_expiring_api_keys",
        # ALERTS.md "Skill moderation": the queue (ids, names, reasons, a staff count). `--show`
        # prints a skill's text and the reports, and a decision changes it: both alert.
        "skills_moderate",
        # The reports of content that wait for Genos support (ids, kinds, reasons, times, a staff
        # count). `--show` prints private words and an answer changes data: both alert.
        "reports_moderate",
        # Not typed by a person: the backend-django pre-deploy step and the reindexer cron's
        # entrypoint run it bare, without `--heartbeat`. `--recreate` destroys the index.
        "opensearch_setup",
    }
)

# Quiet only with exactly these arguments: the one way backend-django starts a planned job itself
# (`origin/services/file_purge.py` `_spawn`). The child runs in the web service, where a
# `--heartbeat` flag is ignored on purpose, so it cannot be told from a person's command by that
# flag. Any other form (`run_file_purge` bare, another flag) still alerts. The rows are still
# written; only the alert is skipped. What the run does is set by `FILE_PURGE_MODE`, not a flag.
ALLOWED_EXACT_ARGV = {
    "run_file_purge": ("--as-child", "--heartbeat", "file-purge"),
    # The `api-key-expiry-notice` cron's start command (`.railway/railway.ts`, MIP-795); a test
    # reads it from there. `backfill_api_key_expiry` is run by hand and stays unlisted.
    "notify_expiring_api_keys": ("--apply", "--heartbeat", "api-key-expiry-notice"),
}


def _is_team_index_child(rest: list[str]) -> bool:
    """Whether `opensearch_reindex`'s arguments are what `team_reindex._spawn_argv` builds:
    `--as-child --team-id <uuid> --skip-checks`, then optionally `--entity-types` and team-scoped
    types. The
    team and the types vary per run, so this is a shape, not an entry in `ALLOWED_EXACT_ARGV`.
    Nothing else may follow: no window, `--repair`, `--apply` or `--dry-run`."""
    if rest[:2] != ["--as-child", "--team-id"] or len(rest) < 3:
        return False
    try:
        if str(uuid.UUID(rest[2])) != rest[2]:
            return False
    except ValueError:
        return False
    if rest[3:4] != ["--skip-checks"]:
        return False
    tail = rest[4:]
    if not tail:
        return True
    from origin.search_engine.ingestion import TEAM_SCOPED_ENTITY_TYPES  # noqa: PLC0415 - heavy

    return (
        tail[0] == "--entity-types"
        and len(tail) > 1
        and all(t in TEAM_SCOPED_ENTITY_TYPES for t in tail[1:])
    )


def _is_schedule_run_child(rest: list[str]) -> bool:
    """Whether `schedule_run_now`'s arguments are what `schedule_runner._spawn_argv` builds:
    `--as-child --schedule <uuid> --claim <datetime>`, both values in the form the service writes
    them, and nothing after."""
    if len(rest) != 5 or (rest[0], rest[1], rest[3]) != ("--as-child", "--schedule", "--claim"):
        return False
    try:
        return (
            str(uuid.UUID(rest[2])) == rest[2]
            and datetime.fromisoformat(rest[4]).isoformat() == rest[4]
        )
    except ValueError:
        return False


SHELL_COMMANDS = frozenset({"shell", "shell_plus", "dbshell"})

# The service a person's `railway ssh` lands in. No cron runs there.
WEB_SERVICE = "backend-django"

# A flag whose value is never kept.
_SENSITIVE_FLAG = re.compile(
    r"email|mail|token|secret|password|passwd|key|phone|name|address|cookie|auth|credential|code",
    re.IGNORECASE,
)
_ARG_MAX = 120
_ARGS_MAX = 20


def enabled() -> bool:
    return os.environ.get("RAILWAY_ENVIRONMENT", "").strip().lower() == "production"


def _is_cron(heartbeat: str) -> bool:
    return bool(heartbeat) and os.environ.get("RAILWAY_SERVICE_NAME", "") != WEB_SERVICE


def _operator() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - no passwd entry for the uid
        return "unknown"


def _clean(token: str) -> str:
    return mask_email(redact(token))[:_ARG_MAX]


def redact_args(argv: list[str]) -> list[str]:
    """`argv` (the words after the command name) as safe to store.

    `--flag=value` and `--flag value` are both handled: a sensitive flag keeps
    its name and loses its value. A bare positional goes through `redact`.
    A flag we cannot tell from a positional (`--reason why`) keeps the word, redacted."""
    out: list[str] = []
    hide_next = False
    for raw in argv[:_ARGS_MAX]:
        token = str(raw)
        if hide_next and not token.startswith("-"):
            out.append(MASK)
            hide_next = False
            continue
        hide_next = False
        if token.startswith("-"):
            name, eq, value = token.partition("=")
            if _SENSITIVE_FLAG.search(name):
                if eq:
                    out.append(f"{name}={MASK}")
                else:
                    out.append(name)
                    hide_next = True
            else:
                out.append(f"{name}={_clean(value)}" if eq else name)
        else:
            out.append(_clean(token))
    if len(argv) > _ARGS_MAX:
        out.append(f"...(+{len(argv) - _ARGS_MAX} more)")
    return out


def _flag_value(argv: list[str], flag: str) -> str:
    for i, tok in enumerate(argv):
        if tok == flag and i + 1 < len(argv):
            return argv[i + 1]
        if tok.startswith(flag + "="):
            return tok.partition("=")[2]
    return ""


def _is_allowed(name: str, rest: list[str]) -> bool:
    return (
        name in ALLOWED_INTERACTIVE
        or (name in ALLOWED_WITHOUT_ARGS and not rest)
        or ALLOWED_EXACT_ARGV.get(name) == tuple(rest)
        or (name == "opensearch_reindex" and _is_team_index_child(rest))
        or (name == "schedule_run_now" and _is_schedule_run_child(rest))
    )


def _write(action: str, command: str, who: str, metadata: dict) -> None:
    record_security_event(
        action,
        actor_label=f"os:{who}",
        target_type="command",
        target_id=command[:64],
        target_label=command,
        metadata=metadata,
        force_source=SecuritySource.OPERATOR,
    )


def run_audited(command: BaseCommand, argv: list[str], run):
    """Run `run()` (the real `run_from_argv`) with the audit around it."""
    name = argv[1] if len(argv) > 1 else ""
    rest = list(argv[2:])
    # Outside the `try`: its `except` runs the command, so a command that raised in here would
    # be run a second time (MIP-2501).
    if not name or not enabled():
        return run()
    try:
        heartbeat = _flag_value(rest, "--heartbeat")
        who = _operator()
        is_shell = name in SHELL_COMMANDS
        args = [] if is_shell else redact_args(rest)
        meta = {"command": name, "args": args, "os_user": who}
    except Exception:  # noqa: BLE001 - never stop the command over its audit
        logger.exception("operator audit setup failed")
        return run()

    if _is_cron(heartbeat):
        logger.info("ops.command cron=%s command=%s", heartbeat[:64], name)
        return run()

    started = time.monotonic()
    try:
        if is_shell:
            _write(SecurityAction.OPS_SHELL_OPENED, name, who, {**meta, "content_captured": False})
        else:
            _write(SecurityAction.OPS_COMMAND, name, who, {**meta, "phase": "started"})
        if is_shell or not _is_allowed(name, rest):
            _write(SecurityAction.ALERT_OPS_COMMAND_UNLISTED, name, who, meta)
    except Exception:  # noqa: BLE001
        logger.exception("operator audit start failed command=%s", name)

    status = "finished"
    try:
        return run()
    except SystemExit as exc:
        # `run_from_argv` turns a CommandError into sys.exit(1).
        if exc.code not in (None, 0):
            status = "failed"
        raise
    except BaseException:
        status = "failed"
        raise
    finally:
        try:
            end = {"duration_seconds": round(time.monotonic() - started, 1)}
            if is_shell:
                _write(SecurityAction.OPS_SHELL_CLOSED, name, who, {**meta, **end})
            else:
                _write(
                    SecurityAction.OPS_COMMAND,
                    name,
                    who,
                    {**meta, **end, "phase": status},
                )
        except Exception:  # noqa: BLE001
            logger.exception("operator audit end failed command=%s", name)


def inline_script(orig_argv: list[str]) -> tuple[str, list[str]] | None:
    """What an interpreter started with `orig_argv` runs, when it is a person's
    inline script: `(name, its arguments)`. None for `manage.py` (audited by
    `run_from_argv`), `-m` modules and console scripts such as gunicorn."""
    words = [str(w) for w in orig_argv[1:]]
    i = 0
    while i < len(words):
        word = words[i]
        if word == "-":
            return "python -", words[i + 1 :]
        if word.startswith("--"):
            i += 1
            continue
        if not word.startswith("-"):
            base = os.path.basename(word)
            if base == "manage.py" or not base.endswith(".py"):
                return None
            return f"python {base}", words[i + 1 :]
        # A cluster of short options (`-u`, `-Ic`, `-Wignore`).
        for j, flag in enumerate(word[1:], start=1):
            if flag == "m":
                return None
            if flag == "c":
                code = word[j + 1 :]
                rest = words[i + 1 :]
                if not code and rest:
                    code, rest = rest[0], rest[1:]
                # A `multiprocessing` child is started by a program, not typed.
                if code.startswith("from multiprocessing"):
                    return None
                return "python -c", rest
            if flag in "WX":
                if j == len(word) - 1:
                    i += 1  # its value is the next word
                break
        i += 1
    # Options only, or nothing: the program comes from stdin or the REPL.
    return "python -", []


def _write_quietly(action: str, name: str, who: str, meta: dict) -> None:
    """`_write` that never raises, usable while the apps are still loading."""
    try:
        with warnings.catch_warnings():
            # Writing from `AppConfig.ready` is deliberate: it is the one hook
            # every `django.setup()` passes through.
            warnings.filterwarnings("ignore", message="Accessing the database during app")
            _write(action, name, who, meta)
    except Exception:  # noqa: BLE001
        logger.exception("operator audit write failed command=%s", name)


def record_inline_script(orig_argv: list[str] | None = None) -> None:
    """Audit this process if it is a person's inline script in production."""
    try:
        if not enabled():
            return
        found = inline_script(sys.orig_argv if orig_argv is None else orig_argv)
        if found is None:
            return
        name, rest = found
        who = _operator()
        meta = {
            "command": name,
            "args": redact_args(rest),
            "os_user": who,
            "content_captured": False,
        }
    except Exception:  # noqa: BLE001 - never stop a boot over its audit
        logger.exception("operator audit setup failed")
        return

    started = time.monotonic()
    _write_quietly(SecurityAction.OPS_COMMAND, name, who, {**meta, "phase": "started"})
    _write_quietly(SecurityAction.ALERT_OPS_COMMAND_UNLISTED, name, who, meta)

    def at_exit():
        end = {"duration_seconds": round(time.monotonic() - started, 1), "phase": "exited"}
        _write_quietly(SecurityAction.OPS_COMMAND, name, who, {**meta, **end})

    atexit.register(at_exit)


_installed = False


def install() -> None:
    """Wrap `BaseCommand.run_from_argv` once per process."""
    global _installed  # noqa: PLW0603
    if _installed:
        return
    original = BaseCommand.run_from_argv

    def run_from_argv(self, argv):
        return run_audited(self, list(argv), lambda: original(self, argv))

    run_from_argv.__wrapped__ = original  # type: ignore[attr-defined]
    BaseCommand.run_from_argv = run_from_argv  # type: ignore[method-assign]
    _installed = True
