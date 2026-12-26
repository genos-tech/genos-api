"""Membership guards — the one place a view asks "may this user see this?".

Until this module there was no permission layer at all: DRF's
`DEFAULT_PERMISSION_CLASSES` is unset (so its fallback is `AllowAny`),
`AuthenticatedAPIView` adds `IsAuthenticated` and nothing else, and every
authorization decision lived inline in a view body. The same membership
query was therefore written by hand a dozen times, three of them subtly
differently, and a number of endpoints simply forgot.

## Why a role resolver is NOT a membership check

`services/member_roles.resolve_team_role` / `resolve_project_role` return
`VIEWER` for a user with no membership row at all — they answer "what can
this member do", not "is this a member". A guard written as

    if resolve_team_role(team, request.user.id) == VIEWER:  # WRONG

therefore admits every stranger. These helpers are the missing half:
establish membership FIRST, then resolve the role for the editor/viewer
decision. Both questions have to be asked, in that order.

## 404, never 403

The team and project guards answer 404, never 403 (the convention
`views/chat/channel_views.py` established):
answering 403 confirms that the id names a real team/project the caller
happens to be outside of, which is itself a disclosure. A caller who is
not a member is told the thing does not exist. The `*_or_response`
variants return that 404 as a `Response`, for views that return one.

## The owner is a member even without a membership row

`TeamMaster.owner` / `ProjectMaster.owner` are the single source of truth
for ownership (see `services/member_roles.py`), and an owner's
`TeamMembers` row is optional — team creation does not always write one.
A bare membership query therefore denies the one person who can never be
denied. The two former `_verify_team_member` copies (in
`chat/channel_views.py` and `common/team_emoji_views.py`) both have this
bug; `note_folder_role.is_team_member` does not. This module follows the
correct one, and both copies now use it.

`ProjectMembers` has **no** `is_deleted` column — removal is a hard
delete — so project queries must not filter on one. `TeamMembers` does.
"""

from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import BooleanField, Exists, ExpressionWrapper, F, OuterRef, Q
from django.db.models.functions import Coalesce
from django.http import Http404
from rest_framework import status
from rest_framework.permissions import BasePermission
from rest_framework.response import Response

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services.live_projects import live_project_ids, not_in_gone_project
from origin.services.security_events import note_refusal

# Deliberately vague, and identical for "no such team" and "not yours".
_TEAM_MISSING = "Team not found."
_PROJECT_MISSING = "Project not found."


# ── predicates ─────────────────────────────────────────────────────────
#
# Every predicate here takes ids that came from a request, so a malformed
# one is ordinary input, not an exceptional condition. `team_id` is a
# UUIDField and `project_id` an integer, and handing either a bad value
# raises out of the ORM's `to_python` — `ValidationError` for the UUID,
# `ValueError` for the integer, neither of them caught by callers. That
# made `?team_id=abc` a 500 on every endpoint the ACL series routed
# through here, which is most of them.
#
# `_no_such` swallows exactly those two and answers False, which is also
# the honest answer: a malformed id names nothing, so nobody is a member
# of it. Doing this once here is worth more than doing it at each of the
# hundred-odd call sites, and it cannot drift.


def _no_such(query, default=False):
    """Run a membership `.exists()`, treating an unparseable id as False.

    `default` is for the few callers that answer with a set of visible
    users rather than a boolean — an empty set is their fail-closed
    answer, and returning `False` there would be a truthiness accident.
    """
    try:
        return query()
    except (DjangoValidationError, ValueError, TypeError):
        return default


def team_standing(team_id, user_id) -> tuple[bool, bool]:
    """`(team_is_live, user_is_member)` for a team and a user, in ONE query.

    Every team-scoped request used to ask three: does the (undeleted) team exist, does this user own
    it, does this user have an active membership row (MIP-2727). The answers are the same; they now
    come from one SELECT, so a request pays one database round trip for the check, not three.

    * `team_is_live`: the team row exists and is not soft-deleted.
    * `user_is_member`: the user owns the team (deleted or not, as before: ownership is the source of
      truth and the `TeamMembers` row is optional) OR has a `TeamMembers` row that is not deleted.
    * An id that names no team, or cannot be parsed, is `(False, False)`: nobody belongs to it.
    """
    if team_id is None:
        return False, False
    if user_id is None:
        # Nobody is a member (and `owner=None` must never match a team whose owner was removed), but
        # the team's own liveness is still answered: the refusal counter depends on it.
        live = _no_such(
            lambda: TeamMaster.objects.filter(team_id=team_id, is_deleted=False).exists()
        )
        return live, False
    row = _no_such(
        lambda: (
            TeamMaster.objects.filter(team_id=team_id)
            .annotate(
                _owned=ExpressionWrapper(Q(owner=user_id), output_field=BooleanField()),
                _member=Exists(
                    TeamMembers.objects.filter(
                        team=OuterRef("pk"), attendee=user_id, is_deleted=False
                    )
                ),
            )
            .values_list("is_deleted", "_owned", "_member")
            .first()
        ),
        default=None,
    )
    if row is None:
        return False, False
    is_deleted, owned, member = row
    return (not is_deleted), bool(owned or member)


def is_team_member(team_id, user_id) -> bool:
    """True if `user_id` owns or actively belongs to `team_id`.

    Mirrors `views/utils/note_folder_role.is_team_member`, which this is
    intended to eventually replace; kept behaviourally identical so the
    two can be unified without changing any note-ACL outcome.
    """
    if team_id is None or user_id is None:
        return False
    return team_standing(team_id, user_id)[1]


def is_live_team_member(team_id, user_id) -> bool:
    """`is_team_member`, in a team that is not deleted: the check for a team's own writes."""
    live, member = team_standing(team_id, user_id)
    return live and member


def on_team_q(team, user_id) -> Q:
    """`is_team_member` as a filter: `user_id` is on `team` (a live `TeamMembers` row, or the
    team's owner). `team` is an id, or an `OuterRef` to one."""
    member = TeamMembers.objects.filter(team_id=team, attendee_id=user_id, is_deleted=False)
    owned = TeamMaster.objects.filter(team_id=team, owner_id=user_id)
    return Q(Exists(member)) | Q(Exists(owned))


def owner_on_project_team_q():
    """An annotation over `ProjectMaster`: its owner is on its team (a live `TeamMembers` row, or
    the team's owner), or it has no team (MIP-2829). For the bulk readers that list a project's
    owner among its readers, so they agree with `is_project_member`."""
    return ExpressionWrapper(
        Q(team__isnull=True)
        | Q(team__owner_id=F("owner_id"))
        | Exists(
            TeamMembers.objects.filter(
                team_id=OuterRef("team_id"), attendee_id=OuterRef("owner_id"), is_deleted=False
            )
        ),
        output_field=BooleanField(),
    )


def is_project_member(project_id, user_id, *, live_only: bool = False) -> bool:
    """True if `user_id` owns or belongs to `project_id`.

    No `is_deleted` filter: `ProjectMembers` has no such column, removal
    is a hard delete (`prj_views.LeaveProjectView`).

    `live_only=True` (MIP-1621) answers False for a soft-deleted project, in the same two
    queries (the project's flag rides the joins they already make): for the endpoints that
    hand out a project's TASKS, which must answer for a gone project as for a missing one.
    The default is unchanged for the ones that act on the project itself (leave, join).
    """
    if project_id is None or user_id is None:
        return False
    # The owner FK counts only while its holder is on the project's team (MIP-2829), in the same
    # one query: a departure hands the project over, and this covers what was not (owners who left
    # before, or a team with no live owner to take it). An owner off the team who still holds a
    # seat (ownership handed to a guest) passes on the member query below.
    owned = ProjectMaster.objects.filter(project_id=project_id, owner=user_id).filter(
        Q(team__isnull=True)
        | Q(team__owner_id=user_id)
        | Exists(
            TeamMembers.objects.filter(
                team_id=OuterRef("team_id"), attendee_id=user_id, is_deleted=False
            )
        )
    )
    member = ProjectMembers.objects.filter(project=project_id, attendee=user_id)
    if live_only:
        owned = owned.filter(is_deleted=False)
        member = member.filter(project__is_deleted=False)
    if _no_such(lambda: owned.exists()):
        return True
    return _no_such(lambda: member.exists())


def is_guest(team_id, user_id) -> bool:
    """Is `user_id` an EXTERNAL collaborator in this team?

    True when they hold at least one `ProjectMembers` row in the team but
    no `TeamMembers` row. That absence *is* the guest model — see the
    `services/member_roles` docstring — so this function is a
    description of the data, not a separate flag that could drift out of
    sync with it.

    Note the deliberate asymmetry: `is_team_member` returning False is
    what denies a guest everything team-wide, and it does so without
    knowing guests exist. This predicate is only for the places that
    need to treat a guest *differently* from a stranger — showing them
    the team shell so the client can boot, for instance — never for
    granting access.
    """
    if team_id is None or user_id is None:
        return False
    if is_team_member(team_id, user_id):
        return False
    return _no_such(lambda: ProjectMembers.objects.filter(team=team_id, attendee=user_id).exists())


def is_team_participant(team_id, user_id) -> bool:
    """Does `user_id` belong to `team_id` in ANY capacity?

    Full member, team owner, guest, or a member of a connected team that
    holds an active share on something this team owns. This answers a
    different question from `is_team_member`, and the difference matters
    at exactly one kind of site: **may these two people be put in a room
    together.**

    `is_team_member` asks "may you act on the team" and correctly denies
    guests everything team-wide. But a guest you share a project with is
    a legitimate person to message, so gating a DM counterparty on
    `is_team_member` would deny it. Gating on nothing — which is what the
    channel-create paths did — lets you open a DM with a stranger in
    another tenant entirely.

    Deliberately not narrowed to "shares a project with the caller".
    Which teammates may message which is a product decision; being able
    to reach across tenants is the security defect, and that is what this
    closes. Note also that a caller must already KNOW the counterparty's
    user id: guests appear in no roster and no people picker, so this is
    not an enumeration surface.

    ## NOT an admission check for an object

    The external clause makes two organizations that already share
    *something* mutually reachable, which is the point — you cannot
    collaborate with someone you may not message. It does NOT say the
    person may join any given channel, project, or folder. Object
    membership always requires a grant on THAT object
    (`external_grants.grant_admitting`). Using this predicate to gate an
    add-to-object path would let one share silently become access to
    everything the host owns.
    """
    return (
        is_team_member(team_id, user_id)
        or is_guest(team_id, user_id)
        or is_external_participant(team_id, user_id)
    )


def are_teams_connected(team_a_id, team_b_id) -> bool:
    """Do these two teams have an ACTIVE `TeamConnection`?

    Thin re-export of `services/team_connection.are_connected` so view
    code has one import for membership questions. Imported inside the
    function because the connection service reaches back into this module
    for `is_team_member`, and a module-level import would close the loop.

    Being connected authorizes *naming* the other team in a grant. It is
    never sufficient for access on its own — that always comes from a
    participation row — so a guard written as "connected, therefore
    allowed" is wrong at every call site.
    """
    from origin.services.team_connection import are_connected

    return are_connected(team_a_id, team_b_id)


def is_external_participant(team_id, user_id) -> bool:
    """Is `user_id` admissible to this team's data from ANOTHER team?

    True when they are not a member of `team_id` themselves, but belong
    to a team holding an active `ExternalGrant` on something `team_id`
    owns. The cross-team sibling of `is_guest`, and like `is_guest` it is
    a description of the data rather than a stored flag.

    Two things it deliberately does NOT mean:

    * Not "has access". Admissibility is the guest team's managers being
      *able* to admit them; access is the participation row they may or
      may not have been given. Only the row grants anything.
    * Not a substitute for `is_team_member`. Use it where an outsider must
      be told apart from a stranger — labelling, or letting a client boot
      into a host team's shell — never to grant.

    Note that an external participant on a shared PROJECT also satisfies
    `is_guest`, because the access they get is an ordinary
    `ProjectMembers` row. That overlap is intended: it is what makes every
    existing guest narrowing apply to them for free.
    """
    if team_id is None or user_id is None:
        return False
    if is_team_member(team_id, user_id):
        return False
    from origin.models.common.team_models import ExternalGrant, ShareStatus

    def _query():
        guest_team_ids = ExternalGrant.objects.filter(
            owner_team_id=team_id, status=ShareStatus.ACTIVE
        ).values_list("guest_team_id", flat=True)
        return any(is_team_member(gt, user_id) for gt in set(guest_team_ids))

    return _no_such(_query)


def has_external_participation(team_id, user_id) -> bool:
    """Do they hold an actual participation row on something this team owns?

    The stricter sibling of `is_external_participant`, which asks only
    whether the guest team's managers COULD admit them. Use this one
    wherever the answer decides what the person may read, because a
    colleague of an admitted person must not inherit their reach.
    """
    if team_id is None or user_id is None:
        return False
    from origin.services.external_grants import host_team_ids_for_user

    return _no_such(lambda: str(team_id) in host_team_ids_for_user(user_id))


def participates_in_team(team_id, user_id) -> bool:
    """May this person read anything at all inside `team_id`?

    The gate for whole-team read surfaces — search, a Genos ask, the MCP
    tool context — where the answer is "let them in, then narrow", never
    "let them in, therefore show them everything". Each of those surfaces
    re-filters by per-object ACL underneath; this only decides whether the
    request is nonsense.

    Three ways in, and the third is why this exists as a function rather
    than an inline `or`: a member, a project guest, and someone a
    cross-team grant admitted to a single chat or note folder. That last
    kind holds no `ProjectMembers` row, so a gate written as "member or
    guest" refused them — leaving a person with an active share unable to
    search the very chat they were invited to.
    """
    return (
        is_team_member(team_id, user_id)
        or is_guest(team_id, user_id)
        or has_external_participation(team_id, user_id)
    )


def guest_project_ids(team_id, user_id) -> list:
    """The projects a guest may see in this team — nothing else exists
    for them. Same shape as `member_project_ids`, narrowed to one team."""
    if not is_guest(team_id, user_id):
        return []
    return member_project_ids(user_id, team_id=team_id)


def external_people_for_member(team_id, user_id) -> dict:
    """The other teams' people this person shares work with, from `team_id`.

    Answers both directions, because the client asks the same question
    either way: it caches one roster per team and renders everyone from
    it. Viewing the team that OWNS a share, the answer is the guest team's
    admitted people; viewing the team that RECEIVED one, it is the host's
    people on that object. Splitting this into two helpers meant one side
    of every shared chat rendered with names and the other with blanks.

    Co-participation on a specific object is the unit — the same rule that
    decides access, and the same one `external_visible_user_ids` uses from
    the outside. Never "everyone in a team that holds a grant": a
    colleague of an admitted person gets no access and is nobody here, and
    a colleague of the ADMITTING person sees nothing either, so sharing
    one project does not put the other company in every desk's directory.

    Returns `{user_id: {"teamId": ..., "teamName": ...}}` rather than a
    set, because the caller's next question is always which team they are
    from: a name with no team beside it reads as one of your own staff,
    which is the misunderstanding this whole feature exists to avoid.
    """
    if team_id is None or user_id is None:
        return {}
    from origin.models.common.team_models import ExternalGrant, ShareStatus
    from origin.services.external_grants import rosters_of_held_objects

    def _query():
        # The cost of this roster must not depend on how many grants there
        # are, so it is built a type at a time rather than a grant at a time.
        # The grants are read once and walked in the order the database
        # returned them, and that order is load-bearing: a person who sits on
        # two grants naming different teams is shown under the FIRST.
        grants = list(
            ExternalGrant.objects.filter(
                Q(owner_team_id=team_id) | Q(guest_team_id=team_id),
                status=ShareStatus.ACTIVE,
            )
        )
        # Co-participation on a specific object is the unit: only the objects
        # this person is on themselves are read, and only their rosters.
        rosters = rosters_of_held_objects(grants, user_id)
        on_object = []
        for grant in grants:
            uids = {str(uid) for uid in rosters.get(grant.id, ())} - {str(user_id)}
            if uids:
                on_object.append((grant, uids))
        if not on_object:
            return {}

        # Which of its two teams each person belongs to, for every grant at
        # once: two queries over all the teams and people involved, then each
        # grant is narrowed to ITS two sides and ITS people in Python. A
        # person on a grant between A and B is not placed in C because some
        # other grant mentions C.
        sides = {
            side
            for grant, _ in on_object
            for side in (str(grant.owner_team_id), str(grant.guest_team_id))
        }
        everyone = set().union(*(uids for _, uids in on_object))
        belongs = {
            (str(tid), str(aid))
            for tid, aid in TeamMembers.objects.filter(
                team_id__in=sides, attendee_id__in=everyone, is_deleted=False
            ).values_list("team_id", "attendee_id")
        }
        # One read of the teams answers both "who owns it" (an owner is a
        # member without a membership row) and "what is it called". No
        # `is_deleted` filter, as before: a deleted team still names its people.
        team_rows = list(
            TeamMaster.objects.filter(team_id__in=sides).values_list(
                "team_id", "owner_id", "team_name"
            )
        )
        belongs |= {(str(tid), str(oid)) for tid, oid, _ in team_rows if oid is not None}
        names = {str(tid): name for tid, _, name in team_rows}

        people: dict = {}
        for grant, uids in on_object:
            pair = (str(grant.owner_team_id), str(grant.guest_team_id))
            for uid in sorted(uids):
                member_of = {tid for tid in pair if (tid, uid) in belongs}
                if not member_of:
                    continue
                # Anyone in the roster being asked about is already in it.
                if str(team_id) in member_of or uid in people:
                    continue
                home = sorted(member_of)[0]
                people[uid] = {"teamId": home, "teamName": names.get(home) or ""}
        return people

    return _no_such(_query, default={})


def reachable_project_ids(user_id, team_id) -> list:
    """Every project this person may open while viewing `team_id`.

    `member_project_ids` answers only for projects filed under the team
    being viewed, which is right until another team shares one: the
    guest's `ProjectMembers` row is written against the HOST team, so a
    team-wide task list scoped that way returns nothing for exactly the
    work they were invited to do. Team-wide lists (the dashboard's
    capacity roll-up, the task-meta tree, assigned-task counts) were all
    empty in a shared project for that reason while the project's own
    list was full.

    Safe to filter tasks on without a `team=` clause beside it: every id
    in here is either filed under `team_id` or is an object this person
    holds a participation row on. A soft-deleted project is not in it (MIP-1621).
    """
    if user_id is None or team_id is None:
        return []
    from origin.models.common.team_models import ExternalGrant
    from origin.services.external_grants import external_objects_for_member

    mine = set(member_project_ids(user_id, team_id=team_id, live_only=True))
    shared = _no_such(
        lambda: set(
            external_objects_for_member(ExternalGrant.ObjectType.PROJECT, team_id, user_id).keys()
        ),
        default=set(),
    )
    # `object_id` is a text column; the project FK is an integer. A shared project that is
    # soft-deleted is not reachable either (MIP-1621); one query, none without a grant.
    return list(mine | set(live_project_ids({int(pid) for pid in shared if str(pid).isdigit()})))


def shared_projects_by_team(user_id, team_id) -> dict[str, list[int]]:
    """The live projects other teams shared with `team_id` that this person is on: the shared part
    of `reachable_project_ids`, by the team that holds each, for a store that keeps rows by team.
    One query when nothing is shared with the team."""
    if user_id is None or team_id is None:
        return {}
    from origin.models.common.team_models import ExternalGrant
    from origin.services.external_grants import external_objects_for_member

    shared = external_objects_for_member(ExternalGrant.ObjectType.PROJECT, team_id, user_id)
    ids = {int(pid) for pid in shared if str(pid).isdigit()}
    if not ids:
        return {}
    rows = (
        ProjectMaster.objects.filter(project_id__in=ids, is_deleted=False, team__is_deleted=False)
        .exclude(team_id=team_id)
        .values_list("team_id", "project_id")
    )
    by_team: dict[str, list[int]] = {}
    for owner_team_id, project_id in rows:
        by_team.setdefault(str(owner_team_id), []).append(project_id)
    return by_team


def shared_projects_open_from(user_id, team_id) -> dict[str, list[int]]:
    """`shared_projects_by_team`, for a person who is a live member of `team_id`: what they can
    open there of another team's projects."""
    projects = shared_projects_by_team(user_id, team_id)
    if not projects:
        return {}
    live, is_member = team_standing(team_id, user_id)
    return projects if live and is_member else {}


def is_open_from_team(user_id, team_id, owner_team_id, project_id) -> bool:
    """Is this project of `owner_team_id` one the person can open in `team_id`, through a share?"""
    projects = shared_projects_open_from(user_id, team_id)
    return project_id in projects.get(str(owner_team_id), ())


def shared_task_notes_q(user_id, team_id) -> Q | None:
    """The notes of other teams' projects (on a task or on none) that the person can open in
    `team_id`, as a filter on `TaskNoteMaster`; None when there is no shared project. A note of a
    deleted task and a note filed under a third team are not among them."""
    condition = None
    for owner_team_id, project_ids in shared_projects_open_from(user_id, team_id).items():
        on_shared_task = Q(task__project__in=project_ids, task__is_deleted=False)
        one = Q(team=owner_team_id, project__in=project_ids) & (
            Q(task__isnull=True) | on_shared_task
        )
        condition = one if condition is None else condition | one
    return condition


def _in_shared_folders(note_ids, user_id, team_id) -> list[int]:
    """Those of the given personal notes that lie in a team folder another team shared with
    `team_id`, at any depth, and that the person reaches there."""
    from origin.views.note.team_note_folder_views import _external_reach
    from origin.views.utils.note_folder_role import effective_folder_ids

    if not note_ids or team_standing(team_id, user_id) != (True, True):
        return []
    shared = {
        folder_id
        for _host, _roots, _folders, reach in _external_reach(user_id, team_id)
        for folder_id in reach
    }
    if not shared:
        return []
    return [note for note, folder in effective_folder_ids(note_ids).items() if folder in shared]


def team_note_rows(rows, user_id, team_id):
    """Of one person's stars or opened notes (`rows`: `team`, `note_type`, `note_id`) those that
    belong in `team_id`: the ones filed under it, and the ones on a note of a project or a team
    folder shared with it, which are filed under the team that owns it."""
    from origin.models.note.task_note_models import TaskNoteMaster

    condition = Q(team=team_id)
    shared = shared_task_notes_q(user_id, team_id)
    if shared is not None:
        notes = TaskNoteMaster.objects.filter(shared).values("note_id")
        condition |= Q(note_type=2, note_id__in=notes)
    # Asked first: most people have none, and pay for no more than this.
    elsewhere = rows.filter(note_type=1).exclude(team=team_id).values_list("note_id", flat=True)
    in_folders = _in_shared_folders(list(elsewhere), user_id, team_id)
    if in_folders:
        condition |= Q(note_type=1, note_id__in=in_folders)
    return rows.filter(condition)


def guest_visible_user_ids(team_id, user_id) -> set:
    """Everyone a guest may see in this team: the members of the projects
    they were invited to, plus themselves.

    This is the answer to "who exists?" for an external collaborator. It
    is deliberately a *positive* list rather than a filter over the team
    roster, because the roster is the thing being withheld — a guest who
    can enumerate the team is the exact failure §4.1 of the readiness
    plan warns about.

    Returns an empty set for anyone who is not a guest, so a caller that
    forgets to branch fails closed rather than open.
    """
    project_ids = guest_project_ids(team_id, user_id)
    if not project_ids:
        return set()
    visible = {
        str(uid)
        for uid in ProjectMembers.objects.filter(project_id__in=project_ids).values_list(
            "attendee_id", flat=True
        )
        if uid
    }
    # Project owners need not hold a ProjectMembers row.
    visible |= {
        str(uid)
        for uid in ProjectMaster.objects.filter(project_id__in=project_ids).values_list(
            "owner_id", flat=True
        )
        if uid
    }
    visible.add(str(user_id))
    return visible


def external_visible_user_ids(team_id, user_id) -> set:
    """Everyone an external participant may see in a host team.

    The cross-team counterpart of `guest_visible_user_ids`, and needed for
    the same reason: the host's roster is withheld, so visibility has to
    be assembled from the objects the person actually shares. A channel or
    note-folder share leaves no `ProjectMembers` row, so
    `guest_visible_user_ids` returns nothing for those people and the host
    team would render with an empty roster — not even themselves in it,
    which breaks any client lookup keyed on "find me in this team".

    Only co-participants of objects they are already in, whose identities
    that object's own member list discloses anyway. Never the roster.
    """
    if team_id is None or user_id is None:
        return set()
    from origin.models.common.team_models import ExternalGrant, ShareStatus
    from origin.services.external_grants import rosters_of_held_objects

    def _query():
        grants = list(
            ExternalGrant.objects.filter(owner_team_id=team_id, status=ShareStatus.ACTIVE)
        )
        guest_teams = {grant.guest_team_id for grant in grants}
        if not guest_teams:
            return set()
        # `is_team_member(guest_team, user)` for every guest team in two
        # queries instead of two per grant: the team's owner (who needs no
        # membership row), or an active membership row.
        mine = {
            str(tid)
            for tid in TeamMaster.objects.filter(
                team_id__in=guest_teams, owner=user_id
            ).values_list("team_id", flat=True)
        } | {
            str(tid)
            for tid in TeamMembers.objects.filter(
                team_id__in=guest_teams, attendee=user_id, is_deleted=False
            ).values_list("team_id", flat=True)
        }
        # Only channels and note folders are read here; projects already
        # resolve through `guest_visible_user_ids` — an external project
        # member holds a real `ProjectMembers` row. Only grants to a team the
        # caller belongs to are read at all, so an unreadable id on someone
        # else's grant cannot take this caller's answer down.
        held = [
            grant
            for grant in grants
            if str(grant.guest_team_id) in mine
            and grant.object_type
            in (ExternalGrant.ObjectType.CHANNEL, ExternalGrant.ObjectType.NOTE_FOLDER)
        ]
        rosters = rosters_of_held_objects(held, user_id)
        visible = set()
        for grant in held:
            ids = {str(uid) for uid in rosters.get(grant.id, ()) if uid}
            # The rosters only come back for objects the caller is on; the
            # check stays so the rule reads as it always did.
            if str(user_id) in ids:
                visible |= ids
        return visible

    return _no_such(_query, default=set())


def shell_visible_user_ids(team_ids, user_id) -> dict:
    """`guest_visible_user_ids | external_visible_user_ids` for many teams at once.

    Returns `{str(team_id): set of user ids}` with an entry for every id asked about. The rules are
    those two functions' (a test compares them team by team); only the query count differs: it no
    longer grows with the number of teams (MIP-2748, `getMyTeams` on every page load).
    """
    visible: dict = {str(tid): set() for tid in team_ids}
    if not visible or user_id is None:
        return visible
    from origin.models.common.team_models import ExternalGrant, ShareStatus
    from origin.services.external_grants import rosters_of_held_objects

    ids = list(visible)

    def teams_of_user(among) -> set:
        """Those of `among` the user owns or actively belongs to (`team_standing`), in one
        query."""
        member = TeamMembers.objects.filter(team=OuterRef("pk"), attendee=user_id, is_deleted=False)
        return {
            str(tid)
            for tid in TeamMaster.objects.filter(team_id__in=among)
            .filter(Q(owner=user_id) | Exists(member))
            .values_list("team_id", flat=True)
        }

    # The guest half: the people on the projects a guest was invited to.
    def guest_projects() -> dict:
        member_of = teams_of_user(ids)
        rows = ProjectMembers.objects.filter(attendee=user_id, team_id__in=ids).values_list(
            "team_id", "project_id"
        )
        projects: dict = {}  # project id → team
        for tid, pid in rows:
            if str(tid) not in member_of:
                projects[pid] = str(tid)
        guest_of = set(projects.values())
        if guest_of:
            for tid, pid in ProjectMaster.objects.filter(
                owner=user_id, is_deleted=False, team_id__in=guest_of
            ).values_list("team_id", "project_id"):
                projects[pid] = str(tid)
        return projects

    projects = _no_such(guest_projects, default={})
    if projects:
        for pid, uid in ProjectMembers.objects.filter(project_id__in=projects).values_list(
            "project_id", "attendee_id"
        ):
            if uid:
                visible[projects[pid]].add(str(uid))
        # Project owners need not hold a ProjectMembers row.
        for pid, uid in ProjectMaster.objects.filter(project_id__in=projects).values_list(
            "project_id", "owner_id"
        ):
            if uid:
                visible[projects[pid]].add(str(uid))
        for tid in set(projects.values()):
            visible[tid].add(str(user_id))

    # The external half: co-participants of the shared channels and note folders held.
    def external() -> None:
        grants = list(
            ExternalGrant.objects.filter(owner_team_id__in=ids, status=ShareStatus.ACTIVE)
        )
        if not grants:
            return
        mine = teams_of_user({grant.guest_team_id for grant in grants})
        held = [
            grant
            for grant in grants
            if str(grant.guest_team_id) in mine
            and grant.object_type
            in (ExternalGrant.ObjectType.CHANNEL, ExternalGrant.ObjectType.NOTE_FOLDER)
        ]
        rosters = rosters_of_held_objects(held, user_id)
        for grant in held:
            people = {str(uid) for uid in rosters.get(grant.id, ()) if uid}
            if str(user_id) in people:
                visible.setdefault(str(grant.owner_team_id), set()).update(people)

    try:
        external()
    except (DjangoValidationError, ValueError, TypeError):
        # One team's unreadable grant must not take the others' answer down: ask team by team.
        for tid in ids:
            visible[tid] |= external_visible_user_ids(tid, user_id)
    return visible


def can_access_task(
    task_id, user_id, *, include_deleted: bool = False, include_gone_project: bool = False
) -> bool:
    """May `user_id` see (and therefore edit) this task?

    The project's members and its owner, plus the assignee and the reporter WHILE THEY ARE
    STILL ON THE TASK'S TEAM (MIP-1592): a holder passes when they are on the project (member
    row or owner) OR on the team (a live `TeamMembers` row, or the team's owner:
    `member_removal.active_team_member_ids`). The team half is what stops someone who was
    removed from the team, or whose account was deleted, from opening by id what search no
    longer shows them (MIP-1371). The project half is independent of it, so a guest or a
    shared-project participant (a `ProjectMembers` row and no team row) keeps the task, and so
    do the team owner (no rows at all), the system user and the demo users (team rows). The
    team asked about is the PROJECT's (what the search ACL asks), else the task's own
    (`TaskMaster.team`, the only team a task with no project has); a task with neither
    refuses its holders.

    Close to `search_engine/agent/acl.task_acl_user_ids`, which decides whether the task
    appears in search, and never narrower than it for a member of a project (the project's
    owner is on both since MIP-1591; a project owner who has left the team is on neither since
    MIP-2829). It still differs in one case, pinned by `tests/test_task_collaborator_cleanup.py`,
    on purpose: in a task with no project, a holder who left (search applies no team test without
    a project, so it is the wider one there). Making it follow would change which tasks search
    returns.

    Note this is the READ audience and the WRITE audience at once. Task
    editing has always been open to anyone who can see the task; adding
    a role tier on top is a product decision, not a security fix, and
    isn't made here.

    A soft-deleted task (`is_deleted`) is refused like a missing one (MIP-1572): its
    deleted state is the owner's answer that nobody works on it any more, and a refusal
    that differs from a missing task's would say which ids once existed. A caller that
    really has to reach a deleted row says so with `include_deleted=True` at the call
    site, and the reason sits next to it. The check rides on the one query this makes, and
    so does the team test, so a current holder costs one query as it always did. A person
    refused here is refused exactly as a task that does not exist.

    A task of a soft-deleted PROJECT is refused the same way (MIP-1621), and `include_deleted`
    does not bring it back: the project is as gone as the task, and nothing restores either.
    `include_gone_project=True` is for the one caller whose answer is model-visible and gated
    behind a flag (`manage_milestone._already_gone`); no app path passes it.
    """
    if task_id is None or user_id is None:
        return False
    from origin.models.task.task_models import TaskMaster

    try:
        rows = TaskMaster.objects.filter(task_id=task_id)
        if not include_deleted:
            rows = rows.filter(is_deleted=False)
        if not include_gone_project:
            rows = rows.filter(not_in_gone_project())
        team = Coalesce("project__team_id", "team_id")
        row = (
            rows.annotate(_team=team)
            .annotate(
                _holder_on_team=Exists(
                    TeamMembers.objects.filter(
                        team_id=OuterRef("_team"), attendee_id=user_id, is_deleted=False
                    )
                )
                | Exists(TeamMaster.objects.filter(team_id=OuterRef("_team"), owner_id=user_id))
            )
            .values("project_id", "assignee_id", "reporter_id", "_holder_on_team")
            .first()
        )
    except (DjangoValidationError, ValueError, TypeError):
        return False
    if row is None:
        return False
    if row["_holder_on_team"] and str(user_id) in {
        str(row["assignee_id"]),
        str(row["reporter_id"]),
    }:
        return True
    return is_project_member(row["project_id"], user_id)


def is_task_of_team(task_id, team_id, **filters) -> bool:
    """Is `task_id` a live task of `team_id`: its project's team, else (a task in no project) its
    own. `filters` narrow it further (`project_id=...`). A soft-deleted task, or one of a
    soft-deleted project, counts for no team (as `can_access_task` refuses it)."""
    from origin.models.task.task_models import TaskMaster

    team = Coalesce("project__team_id", "team_id")
    live = TaskMaster.objects.filter(
        not_in_gone_project(), task_id=task_id, is_deleted=False, **filters
    )
    return live.annotate(_team=team).filter(_team=team_id).exists()


def can_name_task(task_id, user_id, team_id, **filters) -> bool:
    """May `user_id` link something of team `team_id` to `task_id`, so that others read its
    display id there: a task of that team (`is_task_of_team`) which they can open
    (`can_access_task`)."""
    return is_task_of_team(task_id, team_id, **filters) and can_access_task(task_id, user_id)


def readable_tasks_q(user_id, prefix: str = "") -> Q:
    """`can_access_task` as a `Q` for a query over many tasks (`prefix` names the path to the
    task, e.g. `"source_task__"`), so a page is filtered in the database and not after its slice.

    It does NOT test `is_deleted`: a caller that must leave deleted tasks out filters that
    itself. `tests/test_task_progress_source_access.py` pins it equal to `can_access_task`."""
    member_teams = TeamMembers.objects.filter(attendee_id=user_id, is_deleted=False).values(
        "team_id"
    )
    owned_teams = TeamMaster.objects.filter(owner_id=user_id).values("team_id")
    on_projects = ProjectMembers.objects.filter(attendee_id=user_id).values("project_id")

    def q(**terms):
        return Q(**{f"{prefix}{key}": value for key, value in terms.items()})

    on_team = Q()
    for teams in (member_teams, owned_teams):
        # The project's team, else the task's own (a task in no project).
        on_team |= q(project__team_id__in=teams) | q(
            project__team_id__isnull=True, team_id__in=teams
        )
    # The project's owner only while on its team (MIP-2829, as `is_project_member`); an owner with
    # a seat passes on `on_projects`.
    owner_on_team = (
        q(project__team_id__in=member_teams)
        | q(project__team_id__in=owned_teams)
        | q(project__team_id__isnull=True)
    )
    on_project = q(project_id__in=on_projects) | (q(project__owner_id=user_id) & owner_on_team)
    holder = q(assignee_id=user_id) | q(reporter_id=user_id)
    return not_in_gone_project(prefix) & (on_project | (holder & on_team))


def _project_readers_and_team(project_id, wanted):
    """`(ids among wanted on the project (member or owner), the project's team id)`: two queries
    however many ids; `(set(), None)` for no project or a malformed id."""
    if project_id is None:
        return set(), None

    def _query():
        found = {
            str(pk)
            for pk in ProjectMembers.objects.filter(
                project=project_id, attendee__in=wanted
            ).values_list("attendee_id", flat=True)
        }
        owner, team, owner_on_team = ProjectMaster.objects.filter(project_id=project_id).annotate(
            _owner_on_team=owner_on_project_team_q()
        ).values_list("owner_id", "team_id", "_owner_on_team").first() or (None, None, False)
        # The owner only while on the project's team (MIP-2829, as `is_project_member`).
        if owner is not None and str(owner) in wanted and owner_on_team:
            found.add(str(owner))
        return found, team

    return _no_such(_query, default=(set(), None))


def active_team_pairs(people, team_ids) -> set[tuple[str, str]]:
    """The `(person, team)` pairs among `people` x `team_ids` where the person is on the team: a
    live `TeamMembers` row or the team's owner (`member_removal.active_team_member_ids` for many
    people and many teams), as strings. Two queries however many of either; the batch form of
    the team half of `can_access_task`."""
    who = {str(p) for p in people if p}
    teams = {str(t) for t in team_ids if t}
    if not who or not teams:
        return set()

    def _query():
        live = {
            (str(a), str(t))
            for a, t in TeamMembers.objects.filter(
                team_id__in=teams, attendee_id__in=who, is_deleted=False
            ).values_list("attendee_id", "team_id")
        }
        owned = {
            (str(o), str(t))
            for o, t in TeamMaster.objects.filter(team_id__in=teams, owner_id__in=who).values_list(
                "owner_id", "team_id"
            )
        }
        return live | owned

    return _no_such(_query, default=set())


def project_reader_ids(project_id, candidates) -> set:
    """The ids among `candidates` that are a member or the owner of `project_id`, as canonical
    strings: `is_project_member` for many people at once, two queries however many.

    The project half of `can_access_task`'s rule, for callers that judge the holders of the
    task (assignee, reporter) themselves, per task (the cleanup of collaborators in
    `task_collaborator_revoke`).
    """
    wanted = {str(c) for c in candidates if c}
    if not wanted or project_id is None:
        return set()
    return _project_readers_and_team(project_id, wanted)[0]


def task_reader_ids(project_id, assignee_id, reporter_id, candidates, *, team_id) -> set:
    """The ids among `candidates` that `can_access_task` would say yes to, for a task in
    `project_id` held by `assignee_id` / `reporter_id`, as canonical strings.

    The batch form of the rule above, for fan-outs and write gates that ask about a handful
    of people at once: at most four queries however many candidates, never one per person.
    `tests/test_task_collaborator_read_rule.py` pins it equal to `can_access_task` for every kind of
    person. `team_id` is the task's own team, used for a task in no project (a task in a project
    asks the project's team, as `can_access_task` does); it is required so that no caller can
    forget it and silently refuse every holder. It is NOT `acl.task_acl_user_ids`: see
    `can_access_task` for what still differs. It takes the people of a task, not its id, so it
    cannot see `is_deleted`: a caller holding a task row decides that.
    """
    wanted = {str(c) for c in candidates if c}
    if not wanted:
        return set()
    on_project, project_team = _project_readers_and_team(project_id, wanted)
    holders = (wanted & {str(assignee_id), str(reporter_id)}) - on_project
    team = project_team or team_id
    if holders and team is not None:
        from origin.services.member_removal import active_team_member_ids

        return on_project | active_team_member_ids(team, holders)
    return on_project


def team_ids_for_user(user_id) -> list:
    """Every team `user_id` owns or actively belongs to.

    The team-level counterpart of `member_project_ids`. Used where a
    request arrives with no team context at all and one has to be
    derived from a user.
    """
    if user_id is None:
        return []
    # One UNION (it also drops duplicates), not a query per table.
    member = TeamMembers.objects.filter(attendee=user_id, is_deleted=False).order_by()
    owned = TeamMaster.objects.filter(owner=user_id, is_deleted=False).order_by()
    return list(
        member.values_list("team_id", flat=True).union(owned.values_list("team_id", flat=True))
    )


def member_project_ids(user_id, team_id=None, *, live_only: bool = False) -> list:
    """Project ids `user_id` may see, optionally narrowed to one team.

    The canonical way to scope a team-wide task/note query down to the
    caller. `task_views.TaskMetaView` already derives exactly this list
    inline; endpoints that return "every task in the team" should filter
    through this instead.

    The owned half has always left a soft-deleted project out; the member half did not, so
    the agent tools add `project__is_deleted=False` to their own queries. `live_only=True`
    (MIP-1621) leaves a soft-deleted project out of the member half too, in the same query.
    """
    if user_id is None:
        return []
    qs = ProjectMembers.objects.filter(attendee=user_id)
    if live_only:
        qs = qs.filter(project__is_deleted=False)
    if team_id is not None:
        qs = qs.filter(team=team_id)
    owned = ProjectMaster.objects.filter(owner=user_id, is_deleted=False)
    if team_id is not None:
        owned = owned.filter(team=team_id)
    return list(
        {
            *qs.values_list("project_id", flat=True),
            *owned.values_list("project_id", flat=True),
        }
    )


# ── raising guards (preferred for new code) ────────────────────────────


def require_project_member(user, project_id) -> ProjectMaster:
    """Return the `ProjectMaster` iff `user` belongs to it, else 404."""
    if project_id is None:
        raise Http404(_PROJECT_MISSING)
    user_id = getattr(user, "id", None)
    project = ProjectMaster.objects.filter(project_id=project_id, is_deleted=False).first()
    if project is None or not is_project_member(project_id, user_id):
        raise Http404(_PROJECT_MISSING)
    return project


# ── Response-returning guards (for the v2 views that don't raise) ──────


def require_team_member_or_response(user, team_id):
    """`None` when allowed, else a 404 `Response`.

    Allowed: a live team the user owns or belongs to. Shaped for the walrus idiom
    the v2 views already use for quota checks:

        if res := require_team_member_or_response(request.user, team_id):
            return res
    """
    exists, is_member = team_standing(team_id, getattr(user, "id", None))
    if not is_member:
        # The team is real and the caller is outside it: a refusal, not a
        # typo. The answer stays the same 404 (a 403 would confirm the id),
        # but it counts toward the refusal burst (MIP-744).
        if exists:
            note_refusal()
        return Response({"error": _TEAM_MISSING}, status=status.HTTP_404_NOT_FOUND)
    if not exists:
        return Response({"error": _TEAM_MISSING}, status=status.HTTP_404_NOT_FOUND)
    return None


def participates_in_live_team(team_id, user_id) -> bool:
    """`participates_in_team`, in a team that is not deleted."""
    live, is_member = team_standing(team_id, user_id)
    # A member is answered by the one query; only the others are asked whether they are a guest.
    return live and (is_member or participates_in_team(team_id, user_id))


def require_team_participant_or_response(user, team_id):
    """As `require_team_member_or_response`, for the writes a guest may make too
    (`participates_in_team`): the same 404 for a team that is unknown, deleted or not theirs."""
    if participates_in_live_team(team_id, getattr(user, "id", None)):
        return None
    if team_standing(team_id, None)[0]:
        note_refusal()
    return Response({"error": _TEAM_MISSING}, status=status.HTTP_404_NOT_FOUND)


def require_project_member_or_response(user, project_id):
    """`None` when allowed, else a 404 `Response`."""
    exists = _no_such(
        lambda: ProjectMaster.objects.filter(project_id=project_id, is_deleted=False).exists()
    )
    if not is_project_member(project_id, getattr(user, "id", None)):
        if exists:
            note_refusal()
        return Response({"error": _PROJECT_MISSING}, status=status.HTTP_404_NOT_FOUND)
    if not exists:
        return Response({"error": _PROJECT_MISSING}, status=status.HTTP_404_NOT_FOUND)
    return None


# ── DRF permission classes (for new views) ─────────────────────────────
#
# The first `BasePermission` subclasses in this codebase. They read the
# scope id from the query string or body, which is how every existing
# endpoint receives it — there is no team middleware and no teamId
# header. New views should prefer these; existing views are being
# migrated to the function guards above, which is a smaller diff.


def _scope_id(request, *names):
    for name in names:
        val = request.query_params.get(name) or (
            request.data.get(name) if hasattr(request.data, "get") else None
        )
        if val:
            return val
    return None


class IsTeamMember(BasePermission):
    """Caller must own or belong to the `team_id` named in the request."""

    message = _TEAM_MISSING

    def has_permission(self, request, view) -> bool:
        return is_team_member(
            _scope_id(request, "team_id", "teamId"), getattr(request.user, "id", None)
        )


class IsProjectMember(BasePermission):
    """Caller must own or belong to the `project_id` named in the request."""

    message = _PROJECT_MISSING

    def has_permission(self, request, view) -> bool:
        return is_project_member(
            _scope_id(request, "project_id", "projectId"),
            getattr(request.user, "id", None),
        )
