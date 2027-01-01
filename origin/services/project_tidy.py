"""What can be tidied in a project, by fixed rules (MIP-4097). No model, no credits, and nothing is
changed: each finding is a sentence and the tasks it is about.

The rules, each on work that is still open (a task under a finished parent reads as finished):

  * `same`      two tasks that are very likely the same work (never two milestones: there is
                nothing to press for them), by
                `task_duplicates.same_work`, and by the stored meaning values when
                `TIDY_MEANING_MIN_SCORE` is set (`tidy_meaning`). One of the two may have been closed
                in the last `CLOSED_DAYS` days, if the open one was made after that: of two that
                were open together, the closed one was likely closed AS the duplicate. A pair
                somebody called "not the same" is left out, and so are two tasks of which one
                waits for the other, also through a chain of blocker links: one comes after the
                other, so they are two pieces of work.
  * `status`    still open under a finished parent or milestone; Blocked while nothing open blocks
                it; Open while it waits for an open task; still open although every sub-task has
                been finished for `DONE_PARENT_DAYS` days.
  * `dates`     due before it starts; due after its milestone; due before a task it waits for.
  * `quiet`     nothing happened for `QUIET_WIP_DAYS` days (in progress) or `QUIET_DAYS` days (open
                or waiting). A task that starts later is not quiet.
  * `no_place`  no parent and no milestone, in a project that gives at least a third of its tasks one.

A task is in one finding only, the first rule above that names it.

The caller has checked that the reader may open the projects. A task of ANOTHER project (a blocker,
a parent, a sub-task) is never named, only used to stay silent.
"""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import islice
from typing import Any

from django.conf import settings
from django.db.models import Q

from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskDependency, TaskMaster
from origin.services import task_ancestry, tidy_meaning, tidy_pairs
from origin.services.task_duplicates import (
    CLOSED_DAYS,
    MIN_SHARED,
    TitleKey,
    different_jobs,
    same_work,
    title_key,
)
from origin.services.task_organize_suggestions import match_containers
from origin.services.task_status_values import FINISHED_STATUSES

SAME, STATUS, DATES, QUIET, NO_PLACE = "same", "status", "dates", "quiet", "no_place"
RULES = (SAME, STATUS, DATES, QUIET, NO_PLACE)

QUIET_WIP_DAYS = 14
QUIET_DAYS = 30
#: A parent is closed last, and often on purpose a little later.
DONE_PARENT_DAYS = 7
#: The part of a project's open tasks that must have a place before one without is worth a word: a
#: project that uses no parents and no milestones is not untidy.
PLACED_SHARE = 1 / 3
#: Two sub-tasks of different parents often share a short title ("Write the tests"). They are the
#: same work only when the title says more: this many words' worth.
OTHER_PARENT_WORDS = 3.0
#: Open tasks read, newest first, over all the projects of one check.
MAX_OPEN = 5000
#: A word in more titles of a project than this says nothing about which job a title is.
COMMON_WORD = 200
#: Pairs scored in one project, those of the newest tasks first: a bound on the time, not a rule.
MAX_PAIRS = 300_000


def enabled() -> bool:
    return bool(settings.TIDY_REPORT_ENABLED)


@dataclass(frozen=True)
class Row:
    task_id: int
    project_id: int
    milestone_id: int | None
    parent_task_id: int | None
    is_milestone: bool
    status: str
    title: str
    due_date: date | None
    start_date: date | None
    assignee_id: Any
    reporter_id: Any
    priority: str | None
    ts_created_at: datetime
    ts_updated_at: datetime
    last_progress_at: datetime | None
    repeat_id: Any

    @property
    def last_activity(self) -> datetime:
        return max(self.ts_updated_at, self.last_progress_at or self.ts_updated_at)


_FIELDS = tuple(Row.__dataclass_fields__)


def read_row(task_id: int, *, lock: bool = False) -> Row | None:
    """One task as a check reads it, or None for one that is gone."""
    live = TaskMaster.objects.filter(task_id=task_id, is_deleted=False, is_init_task=False)
    if lock:
        live = live.select_for_update(no_key=True)
    values = live.exclude(status="Deleted").values_list(*_FIELDS).first()
    return Row(*values) if values else None


def stamp(row: Row) -> str:
    """What a task looked like when a report read it. A fix is refused when it differs (MIP-4100):
    its status, place, assignee or title changed, or something happened on it or under it."""
    facts = (
        row.status,
        row.parent_task_id,
        row.milestone_id,
        str(row.assignee_id or ""),
        row.title,
        row.last_activity.isoformat(),
    )
    return hashlib.sha256(repr(facts).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Finding:
    rule: str
    #: Which sentence of the rule (`report_words`, `tidy_<code>`), and what fills it.
    code: str
    task: Row
    #: The other task the sentence names: the twin, the parent, the milestone or the blocker.
    other: Row | None = None
    values: dict[str, Any] = field(default_factory=dict)


@dataclass
class Check:
    findings: list[Finding]
    #: Open tasks of the projects that were not read, because there are more than `MAX_OPEN`.
    unread: int = 0


def _rows(
    project_ids: list[int], team_id: str, now: datetime
) -> tuple[list[Row], int, dict[int, datetime]]:
    """The open tasks and the ones closed lately (for `same` only), newest first, how many open ones
    were left out, and when the closed ones were closed. At most three queries."""
    cutoff = now - timedelta(days=CLOSED_DAYS)
    # `is_init_task` marks a form somebody has not submitted: nobody's work yet.
    live = TaskMaster.objects.filter(
        project_id__in=project_ids, team_id=team_id, is_deleted=False, is_init_task=False
    ).exclude(status="Deleted")
    open_q = ~Q(status__in=FINISHED_STATUSES)
    rows = [
        Row(*values)
        # A closed row not touched since the cutoff was closed before it.
        for values in live.filter(open_q | Q(status="Closed", ts_updated_at__gte=cutoff))
        .order_by("-task_id")
        .values_list(*_FIELDS)[: MAX_OPEN + 1]
    ]
    unread = 0
    if len(rows) > MAX_OPEN:
        rows = rows[:MAX_OPEN]
        unread = live.filter(open_q, task_id__lt=rows[-1].task_id).count()
    closed = [r.task_id for r in rows if r.status == "Closed"]
    closed_at = dict(
        TaskActivity.objects.filter(
            task_id__in=closed,
            action_type=TaskActivityActionType.STATUS.value,
            new_value="Closed",
            ts_created_at__gte=cutoff,
        )
        .order_by("ts_created_at")
        .values_list("task_id", "ts_created_at")
    )
    return [r for r in rows if r.status != "Closed" or r.task_id in closed_at], unread, closed_at


def _candidate_pairs(keys: dict[int, TitleKey]) -> Iterable[tuple[int, int]]:
    """Pairs of one project worth scoring, as (newer, older), the newest tasks first: titles that
    share a word that is not in `COMMON_WORD` others, or that read the same."""
    titles = Counter(word for key in keys.values() for word in key.weights)
    by_word: dict[str, list[tuple[int, float]]] = defaultdict(list)
    by_plain: dict[str, list[int]] = defaultdict(list)
    for task_id in sorted(keys, reverse=True):
        key = keys[task_id]
        shared: dict[int, float] = defaultdict(float)
        common = 0.0
        for word, weight in key.weights.items():
            if titles[word] > COMMON_WORD:
                common += weight
                continue
            for other, its in by_word[word]:
                shared[other] += min(weight, its)
            by_word[word].append((task_id, weight))
        # Of many that read the same, the nearest few: each task is in one pair only.
        for other in by_plain[key.plain][-5:] if key.plain else ():
            shared[other] = MIN_SHARED
        by_plain[key.plain].append(task_id)
        for other, words in shared.items():
            if words + common >= MIN_SHARED:
                yield other, task_id


def is_above(high: int, low: int, parents: dict[int, list[int]]) -> bool:
    """`high` is somewhere above `low`. One walk per question and nothing kept: the ancestors of
    every task of one long chain would take memory with the square of its length."""
    seen: set[int] = set()
    level = parents.get(low, [])
    for _depth in range(task_ancestry.MAX_DEPTH):
        if high in level:
            return True
        seen.update(level)
        level = [p for task_id in level for p in parents.get(task_id, ()) if p not in seen]
        if not level:
            return False
    return False


def _related(a: Row, b: Row, parents: dict[int, list[int]]) -> bool:
    """One is somewhere above the other: a milestone and its first task often share a title."""
    return is_above(a.task_id, b.task_id, parents) or is_above(b.task_id, a.task_id, parents)


def parent_links(rows: Iterable[tuple]) -> dict[int, list[int]]:
    """What stands directly above each task, by the links `task_ancestry` walks."""
    rows = list(rows)
    backing = {r[1]: r[0] for r in rows if r[3] and r[1] is not None}
    parents: dict[int, list[int]] = {}
    for task_id, milestone_id, parent_id, is_milestone, _status in rows:
        links = [parent_id, None if is_milestone else backing.get(milestone_id)]
        parents[task_id] = [p for p in links if p is not None]
    return parents


def blocker_links(task_ids: set[int]) -> dict[int, list[int]]:
    """`{blocked: [blockers]}` of every blocker link that touches one of these tasks, finished
    ones too. Both ends count, so a chain may pass through one task of another project."""
    links: dict[int, list[int]] = defaultdict(list)
    for blocked, blocker in TaskDependency.objects.filter(
        Q(blocked_task_id__in=task_ids) | Q(blocker_task_id__in=task_ids),
        blocked_task__is_deleted=False,
        blocker_task__is_deleted=False,
    ).values_list("blocked_task_id", "blocker_task_id"):
        links[blocked].append(blocker)
    return links


def _waits_for(task_id: int, other: int, links: dict[int, list[int]]) -> bool:
    """`task_id` waits for `other`, directly or through others. No depth limit: a chain of work
    can be long, and each task is looked at once."""
    seen, ahead = {task_id}, [task_id]
    while ahead:
        for blocker in links.get(ahead.pop(), ()):
            if blocker == other:
                return True
            if blocker not in seen:
                seen.add(blocker)
                ahead.append(blocker)
    return False


def _same(
    rows: list[Row],
    open_ids: set[int],
    parents: dict[int, list[int]],
    closed_at: dict[int, datetime],
    meaning: float,
    task_ids: set[int],
) -> list[Finding]:
    by_id: dict[int, Row] = {}
    keys: dict[int, TitleKey] = {}
    by_project: dict[int, dict[int, TitleKey]] = defaultdict(dict)
    repeats = set()
    for row in rows:
        # The dates of one repeating task are not duplicates of each other: the newest stands for all.
        if row.repeat_id is not None:
            if row.repeat_id in repeats:
                continue
            repeats.add(row.repeat_id)
        by_id[row.task_id] = row
        keys[row.task_id] = by_project[row.project_id][row.task_id] = title_key(row.title)

    # The meaning of a text says less about which JOB it asks for than its words do, so a pair
    # found only that way comes after every pair of like words.
    scores: dict[tuple[int, int], float] = {}
    for its_keys in by_project.values():
        for new, old in islice(_candidate_pairs(its_keys), MAX_PAIRS):
            if score := same_work(keys[new], keys[old]):
                scores[new, old] = 1 + score
    if meaning:
        for (new, old), score in tidy_meaning.pairs(by_id, min_score=meaning).items():
            if not different_jobs(keys[new], keys[old]):
                scores.setdefault((new, old), score)

    def counts(new: int, old: int) -> bool:
        a, b = by_id[new], by_id[old]
        if a.project_id != b.project_id or a.is_milestone or b.is_milestone:
            return False
        for one, other in ((a, b), (b, a)):
            if one.task_id not in open_ids and (
                other.task_id not in open_ids or other.ts_created_at < closed_at[one.task_id]
            ):
                return False
        if (
            a.parent_task_id
            and b.parent_task_id
            and a.parent_task_id != b.parent_task_id
            and min(keys[new].total, keys[old].total) < OTHER_PARENT_WORDS
        ):
            return False
        return not _related(a, b, parents)

    kept = {pair: score for pair, score in scores.items() if counts(*pair)}
    if kept:
        answered = tidy_pairs.not_same({new for new, _old in kept})
        kept = {pair: s for pair, s in kept.items() if (pair[1], pair[0]) not in answered}
    links = blocker_links(task_ids) if kept else {}
    found, used = [], set()
    for new, old in sorted(kept, key=lambda pair: (-kept[pair], -pair[0], -pair[1])):
        if new in used or old in used:
            continue  # three alike: the third is found when the first two are settled
        if _waits_for(new, old, links) or _waits_for(old, new, links):
            continue  # one comes after the other
        used |= {new, old}
        # The open one is what can be tidied; of two open ones, the newer.
        first, second = (new, old) if new in open_ids else (old, new)
        code = "same" if second in open_ids else "same_closed"
        found.append(Finding(SAME, code, by_id[first], by_id[second]))
    return found


def open_waits(open_ids: set[int]) -> tuple[dict[int, list[int]], set[int]]:
    """`{blocked: [open blockers]}` for these tasks, and which of the blockers are in another
    project. A blocker under a finished parent blocks nothing (`task_blocking`)."""
    edges = list(
        TaskDependency.objects.filter(blocked_task_id__in=open_ids, blocker_task__is_deleted=False)
        .exclude(blocker_task__status__in=(*FINISHED_STATUSES, "Deleted"))
        .values_list("blocked_task_id", "blocker_task_id")
    )
    waits: dict[int, list[int]] = defaultdict(list)
    for blocked, blocker in edges:
        waits[blocked].append(blocker)
    return waits, {blocker for _blocked, blocker in edges} - open_ids


def status_rules(
    rows: list[Row],
    *,
    by_id: dict[int, Row],
    names: dict[int, Row],
    verdicts: dict[int, task_ancestry.Verdict],
    waits: dict[int, list[int]],
    children: dict[int, list[tuple]],
    now: datetime,
) -> list[Finding]:
    found = []
    for row in rows:
        if verdict := verdicts.get(row.task_id):
            if verdict.status != "Deleted" and (above := names.get(verdict.ancestor_id)):
                values = {"status": verdict.status, "below": open_below(children, row.task_id)}
                found.append(Finding(STATUS, "under_finished", row, above, values))
            continue
        waiting = waits.get(row.task_id, [])
        if row.status == "Blocked" and not waiting:
            found.append(Finding(STATUS, "nothing_blocks", row))
            continue
        if row.status == "Open" and waiting:
            if blocker := next((by_id[b] for b in waiting if b in by_id), None):
                found.append(Finding(STATUS, "still_waits", row, blocker))
            continue
        below = [c for c in children.get(row.task_id, ()) if c[4] not in ("Rejected", "Deleted")]
        if (
            below
            and all(c[4] == "Closed" for c in below)
            and row.last_activity < now - timedelta(days=DONE_PARENT_DAYS)
        ):
            found.append(Finding(STATUS, "all_done", row, None, {"n": len(below)}))
    done = {f.task.task_id for f in found if f.code == "all_done"}
    if done:
        # A sub-task moved to another project keeps its parent, and is not among the rows here.
        still = set(
            TaskMaster.objects.filter(parent_task_id__in=done, is_deleted=False, is_init_task=False)
            .exclude(status__in=(*FINISHED_STATUSES, "Deleted"))
            .values_list("parent_task_id", flat=True)
        )
        found = [f for f in found if f.code != "all_done" or f.task.task_id not in still]
    return found


def open_below(children: dict[int, list[tuple]], task_id: int) -> int:
    """How many tasks directly under this one are still open: closing or rejecting it makes them
    read as finished too, so the button asks first."""
    return sum(1 for c in children.get(task_id, ()) if c[4] not in (*FINISHED_STATUSES, "Deleted"))


def children_of(tree: list[tuple]) -> dict[int, list[tuple]]:
    """`{task_id: the tree rows under it}`: its sub-tasks, and for a milestone's own row its tasks."""
    children: dict[int, list[tuple]] = defaultdict(list)
    backing = {r[1]: r[0] for r in tree if r[3] and r[1] is not None}
    for node in tree:
        for parent in {node[2], None if node[3] else backing.get(node[1])} - {None}:
            children[parent].append(node)
    return children


def _dates(
    rows: list[Row],
    *,
    by_id: dict[int, Row],
    waits: dict[int, list[int]],
    milestones: dict[int, Row],
) -> list[Finding]:
    found = []
    for row in rows:
        if row.due_date is None:
            continue
        if row.start_date and row.start_date > row.due_date:
            values = {"start": row.start_date, "due": row.due_date}
            found.append(Finding(DATES, "due_before_start", row, None, values))
            continue
        milestone = None if row.is_milestone else milestones.get(row.milestone_id or 0)
        if milestone and milestone.due_date and row.due_date > milestone.due_date:
            values = {"due": row.due_date, "other_due": milestone.due_date}
            found.append(Finding(DATES, "due_after_milestone", row, milestone, values))
            continue
        late = [
            by_id[b]
            for b in waits.get(row.task_id, ())
            if b in by_id and by_id[b].due_date and by_id[b].due_date > row.due_date
        ]
        if late:
            blocker = max(late, key=lambda b: (b.due_date, b.task_id))
            values = {"due": row.due_date, "other_due": blocker.due_date}
            found.append(Finding(DATES, "due_before_blocker", row, blocker, values))
    return found


def _quiet(
    rows: list[Row], children: dict[int, list[tuple]], *, today: date, now: datetime
) -> list[Finding]:
    found = []
    for row in rows:
        limit = {"WIP": QUIET_WIP_DAYS, "Open": QUIET_DAYS, "Pending": QUIET_DAYS}.get(row.status)
        if limit is None or row.is_milestone or (row.start_date and row.start_date > today):
            continue
        days = (now - row.last_activity).days
        if days >= limit:
            values = {"n": days, "below": open_below(children, row.task_id)}
            found.append(Finding(QUIET, "quiet", row, None, values))
    return found


def _no_place(
    rows: list[Row], children: dict[int, list[tuple]], waits: dict[int, list[int]]
) -> list[Finding]:
    by_project: dict[int, list[Row]] = defaultdict(list)
    milestones: dict[int, list[Row]] = defaultdict(list)
    for row in rows:
        (milestones if row.is_milestone else by_project)[row.project_id].append(row)
    found = []
    for tasks in by_project.values():
        # A task with sub-tasks is a place itself.
        loose = [
            r
            for r in tasks
            if r.parent_task_id is None and r.milestone_id is None and r.task_id not in children
        ]
        if len(loose) <= len(tasks) * (1 - PLACED_SHARE):
            # The place its button offers: a milestone, or a task with open sub-tasks, whose
            # title shares its words. Without one the line has no button.
            containers = {
                r.task_id: r
                for r in by_project[tasks[0].project_id] + milestones[tasks[0].project_id]
                if r.is_milestone
                or any(c[4] not in FINISHED_STATUSES for c in children.get(r.task_id, ()))
            }
            under = match_containers(
                {r.task_id: r.title for r in loose},
                {task_id: r.title for task_id, r in containers.items()},
            )
            for r in loose:
                place = containers.get(under.get(r.task_id, 0))
                # Never under a task it waits for: a sub-task would wait for its own parent.
                if place and place.task_id in waits.get(r.task_id, ()):
                    place = None
                found.append(Finding(NO_PLACE, "no_place", r, place))
    return found


def check(
    project_ids: Iterable[int],
    team_id: str,
    *,
    today: date,
    now: datetime,
    meaning: float | None = None,
) -> Check:
    """Everything that can be tidied in these projects of this team. A fixed number of queries,
    whatever the size of the projects. `meaning` replaces `TIDY_MEANING_MIN_SCORE`."""
    ids = sorted(set(project_ids))
    if not ids:
        return Check([])
    tree = task_ancestry.project_rows(ids, team_id, own_team_only=True)
    rows, unread, closed_at = _rows(ids, team_id, now)
    verdicts = task_ancestry.ancestor_verdicts(tree)
    children = children_of(tree)

    still_open = [r for r in rows if r.status not in FINISHED_STATUSES]
    working = [r for r in still_open if r.task_id not in verdicts]
    working_ids = {r.task_id for r in working}
    by_id = {r.task_id: r for r in working}
    all_waits, elsewhere = open_waits({r.task_id for r in still_open})
    # A blocker that reads as finished blocks nothing; one of another project is still a reason to
    # be Blocked, and is never named.
    waits = {
        blocked: [b for b in blockers if b in working_ids or b in elsewhere]
        for blocked, blockers in all_waits.items()
    }
    under = {verdicts[r.task_id].ancestor_id for r in still_open if r.task_id in verdicts}
    names = {
        values[0]: Row(*values)
        for values in TaskMaster.objects.filter(task_id__in=under).values_list(*_FIELDS)
    }

    # A closed task that reads as rejected cannot be the one kept: "Compare" would refuse it.
    closed = [
        r
        for r in rows
        if r.status == "Closed"
        and (verdicts.get(r.task_id) is None or verdicts[r.task_id].status == "Closed")
    ]
    parts = (
        _same(
            [*working, *closed],
            working_ids,
            parent_links(tree),
            closed_at,
            settings.TIDY_MEANING_MIN_SCORE if meaning is None else meaning,
            {r[0] for r in tree},
        ),
        status_rules(
            still_open,
            by_id=by_id,
            names=names,
            verdicts=verdicts,
            waits=waits,
            children=children,
            now=now,
        ),
        _dates(
            working,
            by_id=by_id,
            waits=waits,
            milestones={r.milestone_id: r for r in working if r.is_milestone and r.milestone_id},
        ),
        _quiet(working, children, today=today, now=now),
        _no_place(working, children, all_waits),
    )
    findings, named = [], set()
    for part in parts:
        for finding in part:
            about = {finding.task.task_id}
            if finding.code == "same":
                about.add(finding.other.task_id)
            if named & about:
                continue
            named |= about
            findings.append(finding)
    return Check(findings, unread)
