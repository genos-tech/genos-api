"""Would a new "blocker blocks blocked" edge close a loop of waiting tasks?

One rule for both writers of single edges: the app's `TaskDependencyView.post` and the
`update_task_dependencies` tool (MIP-3157).
"""

from __future__ import annotations

from collections.abc import Collection

from origin.models.task.task_models import TaskDependency


def path_along_blocks(
    team_id,
    start: int,
    goal: int,
    *,
    adding: Collection[tuple[int, int]] = (),
    removing: Collection[tuple[int, int]] = (),
    cache: dict[int, list[int]] | None = None,
) -> list[int] | None:
    """Task ids `start -> … -> goal`, each blocking the next, or None when there is no such chain.

    A new edge (goal blocks start) closes a loop exactly when this finds one. `adding` and
    `removing` are (blocker, blocked) pairs of a batch not yet written, so the walk reads the
    graph as it will be.

    A link to or from a deleted task is not followed: the app hides it, it holds nothing up,
    and nobody could remove it to make room for the new one.

    Breadth-first, one query per level. A task is expanded once, so a loop that is already
    saved ends the walk instead of repeating it. Pass one `cache` dict to several calls for
    the same team, and each task's saved links are read once.
    """
    cache = {} if cache is None else cache
    # `parent` doubles as the visited set and lets the chain be read back.
    parent: dict[int, int | None] = {start: None}
    frontier = {start}
    while frontier and goal not in parent:
        unread = frontier - cache.keys()
        if unread:
            cache.update((task_id, []) for task_id in unread)
            rows = (
                TaskDependency.objects.filter(team_id=team_id, blocker_task_id__in=unread)
                .exclude(blocker_task__is_deleted=True)
                .exclude(blocked_task__is_deleted=True)
                .values_list("blocker_task_id", "blocked_task_id")
            )
            for blocker, blocked in rows:
                cache[blocker].append(blocked)
        edges = [(b, child) for b in frontier for child in cache[b] if (b, child) not in removing]
        edges += [edge for edge in adding if edge[0] in frontier]
        frontier = set()
        for blocker, blocked in edges:
            if blocked not in parent:
                parent[blocked] = blocker
                frontier.add(blocked)
    if goal not in parent:
        return None
    chain = [goal]
    while (up := parent[chain[-1]]) is not None:
        chain.append(up)
    chain.reverse()
    return chain
