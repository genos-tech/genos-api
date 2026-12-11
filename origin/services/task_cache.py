"""Project-tasks response cache.

GetProjectTasksView returns every non-init TaskMaster row for a
(team, project) on every project switch in the sidebar — a hot path that
read-locks a chunk of the tasks table and ships up to ~1 MB of JSON.

We cache the serialized response in Redis keyed by (team, project). Each entry
carries the project's change-feed version (`ChangeVersion`, in the database) and
is served only while that version is current: a delete sent while Redis is
unreachable is silently lost (`IGNORE_EXCEPTIONS`), and Redis then comes back
with the old entry (MIP-3034). So correctness depends on the
`invalidate_project_tasks_cache(...)` helper, which also bumps the version,
being called from every code path that mutates a task row. A post_save / post_delete signal in
`origin.signals.task_signals` catches every ORM `.save()` / `.delete()`;
view-level callers exist for queryset `.update(...)` / `.delete()` paths
that bypass the signal layer (the milestone bulk updates in particular).
"""

from django.core.cache import cache

from origin.services import change_feed

# 5 minutes. Long enough to survive a burst of project hops; short enough
# that a forgotten invalidation site can't keep a stale row visible for
# more than a few minutes.
PROJECT_TASKS_CACHE_TTL = 300


def _project_tasks_cache_key(team_id, project_id) -> str:
    # Canonical forms so callers can pass ints / strings / UUID objects
    # interchangeably — the view receives query-string strings, the mutation
    # paths usually hold a UUID and an int. An upper-case team id from a client
    # used to land on its own entry that no write ever cleared (MIP-970).
    # Anything that does not parse falls back to its string form.
    team = change_feed.norm_team(team_id)
    project = change_feed.norm_project(project_id)
    # `v2`: the entry is `(version, rows)`, not the bare rows an older instance reads.
    return f"tasks:project:v2:{team if team is not None else team_id}:{project if project is not None else project_id}"


def project_tasks_version(project_id) -> int:
    """The project's change-feed version (one primary-key query; 0 = never bumped).

    Read it BEFORE the rows are queried, and pass the same value to the setter: a
    write that lands in between then leaves the entry behind the current version."""
    key = change_feed.tasks_project_key(project_id)
    return change_feed.read_versions([key]).get(key, 0) if key else 0


def get_cached_project_tasks(team_id, project_id, version: int):
    entry = cache.get(_project_tasks_cache_key(team_id, project_id))
    if entry is None or entry[0] != version:
        return None
    return entry[1]


def set_cached_project_tasks(team_id, project_id, response_data, version: int) -> None:
    cache.set(
        _project_tasks_cache_key(team_id, project_id),
        (version, response_data),
        timeout=PROJECT_TASKS_CACHE_TTL,
    )


def clear_project_tasks_cache(team_id, project_id) -> None:
    """Delete the cached response only. The change feed's post-commit flush
    calls this (before it bumps the version) so a read that raced the write's
    own in-transaction delete cannot leave the OLD payload behind a new token."""
    cache.delete(_project_tasks_cache_key(team_id, project_id))


def invalidate_project_tasks_cache(team_id, project_id) -> None:
    """Every task write funnels through here (signals, services, views, agent
    tools), so it is also where the change feed hears about it."""
    change_feed.bump_tasks(team_id, project_id)
    if team_id is None or project_id is None:
        return
    clear_project_tasks_cache(team_id, project_id)


def invalidate_for_task(task) -> None:
    """Convenience wrapper for the common case where the caller has a
    TaskMaster instance and just wants the right cache entry cleared."""
    if task is None:
        return
    invalidate_project_tasks_cache(
        getattr(task, "team_id", None),
        getattr(task, "project_id", None),
    )
