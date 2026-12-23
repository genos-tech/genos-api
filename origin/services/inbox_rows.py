"""Changing Inbox rows in bulk (MIP-3439).

`QuerySet.update()` runs neither `auto_now` nor signals. An open app syncs the Inbox by
`ts_updated_at` and is told to by `inbox.changed`, so a bulk change made without both stayed on
the server: the app went on counting a row the server held as read. A bulk change of what a card
shows (read, status) goes through here.
"""

from django.db.models import QuerySet
from django.utils import timezone

from origin.services import realtime_push


def update_inbox_rows(rows: QuerySet, **changes) -> int:
    """`rows.update(**changes)`, moving `ts_updated_at` and telling each receiver's open app.
    Returns how many rows changed."""
    # Read before the update (the filter may no longer match afterwards), and update only
    # those rows, so none is changed without its receiver being told.
    matched = list(rows.values_list("pk", "receiver_id", "team_id"))
    if not matched:
        return 0
    updated = rows.filter(pk__in=[pk for pk, _, _ in matched]).update(
        ts_updated_at=timezone.now(), **changes
    )
    if updated:
        for receiver_id, team_id in {(receiver, team) for _, receiver, team in matched}:
            if receiver_id is not None:
                realtime_push.push_inbox_changed(receiver_id, team_id)
    return updated
