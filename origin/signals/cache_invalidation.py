"""Cache invalidation signal handlers.

Wires `post_save` / `post_delete` on the small set of models that back the
read-mostly endpoints cached in `views/`. The cache keys here MUST stay in sync
with the `cache.set(...)` keys in the corresponding views (grep for `cache_key =`
to find them).

Stale-on-write semantics: a write triggers a synchronous `cache.delete(...)` so
the next read repopulates. `IGNORE_EXCEPTIONS=True` in `settings.CACHES` means
a Redis outage downgrades this to a no-op instead of cascading 500s — keys
will just expire on their natural TTL (60s).
"""

from __future__ import annotations

from django.core.cache import cache
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services.project_list_cache import project_list_keys

# NOTE: the legacy DM/GM/MDM-member cache-invalidation receivers were
# removed with the v3 cutover. They invalidated `dm:ids` / `gm:ids` /
# `mdm:ids` / `mdm:members` keys that no view sets or reads anymore (the
# legacy chat REST that populated them is gone), so they were dead no-ops
# keeping the legacy chat models alive. v3 channel membership lives in
# `ChannelMember`; if a cached v3 surface needs invalidation later, add a
# `ChannelMember` receiver here.


def _clear_now_and_after_commit(keys: list[str]) -> None:
    """Delete `keys` now, and again once the surrounding transaction commits.

    A read between the first delete and the commit still sees the old rows and can
    cache them again; the second delete clears that copy. Harmless on a rollback.
    """
    if not keys:
        return
    cache.delete_many(keys)
    transaction.on_commit(lambda: cache.delete_many(keys), robust=True)


@receiver(post_save, sender=TeamMaster)
def _invalidate_team_master(sender, instance, **kwargs):
    """A team write invalidates `my_teams` for every one of its members.

    The `TeamMembers` receiver below covers roster changes, but OWNERSHIP
    does not live on a member row — it lives in `TeamMaster.owner`. So a
    transfer fired no invalidation at all and the team profile modal,
    which reloads `getMyTeams` every time it opens, kept showing the
    PREVIOUS owner for the rest of the 60s TTL. That reads as a transfer
    that silently failed, on the one screen where you go to check.

    It covers renames and avatar changes for the same reason: the cached
    payload embeds `teamName` and the image path too.

    Cheap enough to do unconditionally — team rows are written on rename,
    avatar change and transfer, not in any hot path.
    """
    team_id = getattr(instance, "team_id", None)
    if team_id is None:
        return
    attendee_ids = TeamMembers.objects.filter(team_id=team_id).values_list("attendee_id", flat=True)
    keys = [f"team:my_teams:{uid}" for uid in attendee_ids if uid]
    # The owner's own row can be missing from TeamMembers in old data.
    if getattr(instance, "owner_id", None):
        keys.append(f"team:my_teams:{instance.owner_id}")
    # A transfer saves the team inside a transaction, often with no membership write after it.
    _clear_now_and_after_commit(keys)


@receiver(post_save, sender=TeamMembers)
@receiver(post_delete, sender=TeamMembers)
def _invalidate_team_members(sender, instance, **kwargs):
    """A membership write invalidates the roster for EVERY team member.

    `team:member_info:{team}:{attendee}` is per-member, so only the
    changed row's key needs clearing there.

    `team:my_teams:{attendee}` is not: its payload embeds the whole
    `teamMembers` roster, so one member joining, leaving, or changing
    their `member_role` makes every OTHER member's cached copy stale
    too. Clearing only the changed attendee's key left everyone else
    reading a stale roster for the rest of the 60s TTL — visible as a
    role edit that appears not to take, and (pre-existing) a new joiner
    who doesn't show up. Fan out across the team, mirroring
    `_invalidate_project_list`.
    """
    attendee_id = getattr(instance, "attendee_id", None)
    team_id = getattr(instance, "team_id", None)
    keys: list[str] = []
    if attendee_id is not None and team_id is not None:
        # Two variants per member — the trailing flag is whether the caller
        # is the member themselves (they see their own location even with
        # sharing off), so clear both.
        keys += [
            f"team:member_info:{team_id}:{attendee_id}:0",
            f"team:member_info:{team_id}:{attendee_id}:1",
        ]
    if team_id is None:
        if attendee_id is not None:
            keys.append(f"team:my_teams:{attendee_id}")
        _clear_now_and_after_commit(keys)
        return
    attendee_ids = set(
        TeamMembers.objects.filter(team_id=team_id).values_list("attendee_id", flat=True)
    )
    if attendee_id is not None:
        # A post_delete instance is already gone from the query above.
        attendee_ids.add(attendee_id)
    keys += [f"team:my_teams:{uid}" for uid in attendee_ids if uid]
    _clear_now_and_after_commit(keys)


@receiver(post_save, sender=ProjectMembers)
@receiver(post_delete, sender=ProjectMembers)
def _invalidate_project_members(sender, instance, **kwargs):
    team_id = getattr(instance, "team_id", None)
    attendee_id = getattr(instance, "attendee_id", None)
    if team_id is not None and attendee_id is not None:
        cache.delete_many(project_list_keys(team_id, attendee_id))


@receiver(post_save, sender=ProjectMaster)
@receiver(post_delete, sender=ProjectMaster)
def _invalidate_project_list(sender, instance, **kwargs):
    """Project created / renamed / deleted — wipe the team's cached lists.

    `ProjectsView` caches `project:list:{team}:{attendee}` for 60s, and the
    receiver above only fires on `ProjectMembers` writes. That covers a member
    joining or leaving, but NOT the project itself changing — and crucially not
    a DELETE: `ProjectMembers.project` is `SET_NULL`, which Django implements as
    a bulk UPDATE, so deleting a project fires no ProjectMembers signal at all.

    The result was a deleted project reappearing on the next load and living on
    for the rest of the TTL: the list came from cache while every other endpoint
    read the DB, so selecting the ghost project 404'd
    (`/milestone/list/`, `/sprint/list/` → "Project not found.").

    The cache is keyed per VIEWER, so one project write has to clear every team
    member's entry — a project appearing/vanishing changes what they all see.
    Enumerated rather than `delete_pattern`d (which the receiver below uses):
    it's exact, and it works on any cache backend instead of only Redis.
    """
    team_id = getattr(instance, "team_id", None)
    if team_id is None:
        return
    attendee_ids = TeamMembers.objects.filter(team_id=team_id).values_list("attendee_id", flat=True)
    keys = [
        key
        for attendee_id in attendee_ids
        if attendee_id
        for key in project_list_keys(team_id, attendee_id)
    ]
    if keys:
        cache.delete_many(keys)


@receiver(post_save, sender=CustomUser)
def _invalidate_user_profile(sender, instance, **kwargs):
    """Profile update — wipe every `team:member_info:*:{user_id}:*` entry.

    A profile edit (e.g. toggling location sharing) changes what this member's
    row discloses, so both the self-view and other-view cache variants across
    every team must go. The trailing `:*` covers the self-ness flag the key now
    carries.

    Uses django-redis's `delete_pattern` (a SCAN-based op). Falls back to a
    no-op if the cache backend doesn't implement it (e.g. LocMemCache during
    tests). The 60-second natural TTL backstops correctness.
    """
    user_id = getattr(instance, "id", None)
    if user_id is None:
        return
    delete_pattern = getattr(cache, "delete_pattern", None)
    if callable(delete_pattern):
        try:
            delete_pattern(f"team:member_info:*:{user_id}:*")
        except Exception:
            pass
