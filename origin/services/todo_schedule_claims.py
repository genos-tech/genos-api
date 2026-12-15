"""Who creates a scheduled to-do's item for a day (MIP-3052).

A schedule is a rule the CLIENT expands: it creates the day's item through the normal to-do path
and moves `last_materialized_date` forward. That cursor is the only record that a day was done,
and the clients read it, create the item and only then write it. Two tabs, browsers or devices
that load the rule before either has written the cursor all see "not done today" and all create
the item, so the person got the same to-do twice.

`claim_day` is the step that was missing: one conditional UPDATE that moves the cursor to `day`
only when it is still before `day`, and says whether this call moved it. The database settles
two claims that arrive together (the second UPDATE waits for the first one's row lock, then finds
the cursor already at `day` and changes nothing), so exactly one client wins and only the winner
creates the item.

`claim_day_and_create_item` creates the day's to-do in the same transaction as the claim, so the
two happen together or not at all. A client that claimed first and created in a second request
could stop between them (a computer going back to sleep, a closed tab), which left the day marked
done with no to-do and nothing to retry it.

Clients from before that still claim and then create. One that fails to create hands the day back
with `release_day`, so the next open creates it.
"""

from datetime import date

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from origin.models.chat.todo_models import ToDoItem, ToDoSchedule
from origin.services.todo_items import get_or_create_group, recompute_group_completion


def claim_day(schedule_id: int, user_id, day: date) -> bool:
    """Move the cursor of `user_id`'s schedule to `day`; True only for the call that moved it.

    False when the rule is paused, is not the caller's, or its cursor is already at `day` or
    later (someone else claimed the day, or a device ahead in time claimed a later one).
    `QuerySet.update` skips `auto_now`, so the updated time is set here.
    """
    moved = (
        ToDoSchedule.objects.filter(schedule_id=schedule_id, user_id=user_id, is_active=True)
        .filter(Q(last_materialized_date__isnull=True) | Q(last_materialized_date__lt=day))
        .update(last_materialized_date=day, ts_updated_at=timezone.now())
    )
    return moved == 1


def claim_day_and_create_item(
    schedule_id: int, user_id, day: date
) -> tuple[bool, ToDoItem | None]:
    """`claim_day`, and in the same transaction the day's to-do: `(claimed, item)`.

    `item` is None when the claim was lost, or when the day already holds a to-do with the
    rule's title (the day is still claimed, so deleting that to-do does not bring it back).
    """
    with transaction.atomic():
        if not claim_day(schedule_id, user_id, day):
            return False, None
        # Read under the claim's row lock: the title and tag the rule has now.
        schedule = ToDoSchedule.objects.select_related("category").get(schedule_id=schedule_id)
        group = get_or_create_group(schedule.team_id, user_id, day)
        if ToDoItem.objects.filter(group=group, title=schedule.title).exists():
            return True, None
        category = schedule.category
        # A tag of another team never goes on a to-do (`_get_team_category`).
        if category is not None and category.team_id != schedule.team_id:
            category = None
        item = ToDoItem.objects.create(group=group, category=category, title=schedule.title)
        recompute_group_completion(group.group_id)
    return True, item


def release_day(schedule_id: int, user_id, day: date, previous: date | None) -> bool:
    """Put the cursor back to `previous`, only while it is still `day` (the caller's own claim).

    A cursor that has moved on since (another device claimed a later day) is left alone.
    """
    put_back = ToDoSchedule.objects.filter(
        schedule_id=schedule_id, user_id=user_id, last_materialized_date=day
    ).update(last_materialized_date=previous, ts_updated_at=timezone.now())
    return put_back == 1
