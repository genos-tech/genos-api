"""A task of a soft-deleted project reads like a missing task (MIP-1590 item 5, flag `AGENT_PARITY_FOLLOWUPS`).

`ProjectMaster.is_deleted` marks a project that is gone (the app's own delete removes the row; the flag survives
on older rows). Its tasks are not reachable any more: `list_tasks` and the summaries filter them out, and with the
follow-ups flag on every single-task read the agent has answers as it does for a task that is not there: the same
class, the same words, one lookup and no log line that tells them apart. This module is the one place that says
which rows those are, for the tools that already hold the task (`in_deleted_project`) and for search results,
which carry only a `project_id` (`drop_deleted_projects`).
"""

from __future__ import annotations

from typing import Any

from django.db.models import Q

from origin.models.project.prj_models import ProjectMaster
from origin.search_engine.agent.parity import followups_on
from origin.services.live_projects import not_in_gone_project, project_is_gone


def in_deleted_project(task: Any) -> bool:
    """Whether `task` (loaded with `select_related("project")`) belongs to a soft-deleted project.
    False while the flag is off, so a caller needs no gate of its own."""
    return bool(
        followups_on()
        and task.project_id is not None
        and (task.project is None or task.project.is_deleted)
    )


def task_is_gone(task: Any) -> bool:
    """Whether a by-id load must answer `task` as a MISSING task: it is soft-deleted, or it is in
    a soft-deleted project (MIP-1621). False while the flag is off, so a caller keeps the answers it
    always gave ("has been deleted", or the load itself). `task` came from a query with
    `select_related("project")`, so this costs no query.

    Call it AFTER the team check and BEFORE the ACL check, and raise `ToolError(f"Task {id} not
    found.")`: the words and the class of the lookup that finds nothing. A refusal that names the
    task ("Not authorized to ...", "has been deleted") says it exists."""
    return bool(followups_on() and (task.is_deleted or in_deleted_project(task)))


def live_tasks_q(prefix: str = "") -> Q:
    """A `Q` for a task QUERY that leaves out the tasks of soft-deleted projects, as `Q()` (no
    filter, no join) while the flag is off. `prefix` names the path to the task, e.g. `"task__"`.
    The list tools add it to the base queryset, so counts, totals and pages are computed on the
    live set; `member_project_ids` alone is not enough because the ACL also admits the assignee and
    the reporter of a task, wherever it is."""
    return not_in_gone_project(prefix) if followups_on() else Q()


def held_or_live_q(user_id: str) -> Q:
    """A task of a live project, or one `user_id` is the assignee or reporter of. With the flag off
    `list_tasks` and the bulk tools reach a soft-deleted project's task only as its holder: a
    membership of such a project opens nothing. Adds nothing while the flag is on (`live_tasks_q`)."""
    return not_in_gone_project() | Q(assignee_id=user_id) | Q(reporter_id=user_id)


def held_or_live(task: Any, user_id: str) -> bool:
    """`held_or_live_q` for a task already loaded with `select_related("project")`."""
    return not project_is_gone(task.project) or str(user_id) in (
        str(task.assignee_id or ""),
        str(task.reporter_id or ""),
    )


def drop_deleted_projects(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`matches` (search hits, each with a `project_id` or None) without the ones that belong to a
    soft-deleted project: one query for all of them, none when no hit names a project. The hit is
    simply absent, as one that was never indexed would be. Unchanged while the flag is off."""
    if not followups_on():
        return matches
    ids = {m["project_id"] for m in matches if isinstance(m.get("project_id"), int)}
    if not ids:
        return matches
    gone = set(
        ProjectMaster.objects.filter(project_id__in=ids, is_deleted=True).values_list(
            "project_id", flat=True
        )
    )
    if not gone:
        return matches
    return [m for m in matches if m.get("project_id") not in gone]
