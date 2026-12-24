import re
from datetime import date as date_cls
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Count, Exists, Max, OuterRef, Q
from django.shortcuts import get_object_or_404
from django.utils import dateparse, timezone
from rest_framework import status
from rest_framework.response import Response

from origin.models.chat.todo_models import ToDoCategory, ToDoGroup, ToDoItem, ToDoSchedule
from origin.serializers.chat.todo_serializers import (
    ToDoCategorySerializer,
    ToDoGroupSerializer,
    ToDoItemReminderSerializer,
    ToDoItemSerializer,
    ToDoScheduleSerializer,
    ToDoWindowGroupSerializer,
)
from origin.services import todo_items, todo_reminders
from origin.services.create_correlation import KIND_TODO, create_once
from origin.services.todo_schedule_claims import (
    claim_day,
    claim_day_and_create_item,
    release_day,
)
from origin.services.user_time import user_today, user_zone
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import as_int, body_object, validate_request_data
from origin.views.utils.scope_guards import require_team_participant_or_response

# Default look-back when no `from` is supplied — matches the prior 365-day
# window the old GET /todo/ used.
DEFAULT_LOOKBACK_DAYS = 365

# One "Load more" step of completed to-dos, in days.
DONE_PAGE_DAYS = 30
# The most single days a caller can ask to have whole (days a link points at).
MAX_WHOLE_DAYS = 31


def _parse_date(value, default=None):
    if not value:
        return default
    if isinstance(value, date_cls) and not isinstance(value, datetime):
        return value
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


# The group helpers moved to `services.todo_items` so the agent tools share
# them; the names stay here for the views below.
_recompute_group_completion = todo_items.recompute_group_completion

# Read off the columns, so the check and the database cannot disagree.
_ITEM_TITLE_MAX = ToDoItem._meta.get_field("title").max_length
_SCHEDULE_TITLE_MAX = ToDoSchedule._meta.get_field("title").max_length


def _refuse_long_title(title, limit):
    """A 400 naming `title` if it does not fit its column, else None. Call it on the stripped
    value, before the first write."""
    if len(title) > limit:
        return Response(
            {"error": f"title must be {limit} characters or fewer."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return None


def _viewer(request):
    """Serializer context naming the reader, so a to-do's `via` is reduced for anyone but its
    owner (`ToDoItemSerializer.get_via`)."""
    return {"viewer_id": request.user.id}


def _get_owned_item(request, item_id):
    """The to-do, or None when it isn't the caller's.

    A to-do carries no `user` column — ownership is its group's — so every
    per-item endpoint has to make this walk. Module-level rather than a
    method because the reminder views need the same check.
    """
    item = get_object_or_404(ToDoItem, item_id=item_id)
    if item.group.user_id != request.user.id:
        return None
    return item


_get_or_create_group = todo_items.get_or_create_group


def _get_owned_schedule(request, schedule_id):
    """The schedule `schedule_id` if it is the caller's, else None (a 404 if it does not exist)."""
    schedule = get_object_or_404(ToDoSchedule, schedule_id=schedule_id)
    if schedule.user_id != request.user.id:
        return None
    return schedule


def _get_team_category(category_id, user_id, team_id):
    """The caller's category `category_id` IN `team_id`, or None.

    A category is per user AND team (`uniq_todo_category_per_user`) and the app
    lists them by team (`ToDoCategoryListView`), so an id from another of the
    caller's teams is one the app can never have offered. Checking only the
    user let a person in two teams hang team A's tag on a team B to-do by id.

    A to-do or schedule with no team (its team was deleted: SET_NULL) takes no
    category. Said out loud because the ORM would not: `filter(team_id=None)`
    is `IS NULL`, which would match a legacy category that has no team either.
    Neither is in anyone's list, so neither is reachable from the app.
    """
    if team_id is None:
        return None
    return ToDoCategory.objects.filter(
        category_id=category_id, user_id=user_id, team_id=team_id
    ).first()


def _full_since(request, today):
    """The day the caller wants every group from, `False` if neither parameter was sent, or
    `None` if the one sent is not usable. `full_since` wins over `recent_days`."""
    raw_since = request.GET.get("full_since")
    if raw_since is not None:
        return _parse_date(raw_since)
    raw_days = request.GET.get("recent_days")
    if raw_days is None:
        return False
    if not (raw_days.isdigit() and 1 <= int(raw_days) <= DEFAULT_LOOKBACK_DAYS):
        return None
    return today - timedelta(days=int(raw_days))


def _done_window(request, today):
    """`(done_since, whole_days)` of a `done_days` / `done_since` read, `False` if neither was
    sent, or `None` if what was sent is not usable. `done_since` wins over `done_days`."""
    raw_since = request.GET.get("done_since")
    raw_days = request.GET.get("done_days")
    if raw_since is None and raw_days is None:
        return False
    if any(p in request.GET for p in ("recent_days", "full_since", "from", "to")):
        return None
    if raw_since is not None:
        since = _parse_date(raw_since)
    elif raw_days.isdigit() and 1 <= int(raw_days) <= DEFAULT_LOOKBACK_DAYS:
        # N days counting today.
        since = today - timedelta(days=int(raw_days) - 1)
    else:
        return None
    raw_whole = request.GET.get("whole_days")
    whole = [_parse_date(d) for d in raw_whole.split(",")] if raw_whole else []
    if since is None or None in whole or len(whole) > MAX_WHOLE_DAYS:
        return None
    return since, set(whole)


def _split_held_back(group, today_start):
    """Split an older day into what is sent and what waits for "Load more".

    A to-do and its sub-items stay together: the family is sent if any of them is open or was
    completed today. Returns the items to send and the count held back, by category."""
    items = list(group.items.all())
    live = {
        item.parent_item_id or item.item_id
        for item in items
        if not item.is_completed
        or (item.ts_completed_at is not None and item.ts_completed_at >= today_start)
    }
    kept, by_category = [], {}
    for item in items:
        if (item.parent_item_id or item.item_id) in live:
            kept.append(item)
        else:
            key = "none" if item.category_id is None else str(item.category_id)
            by_category[key] = by_category.get(key, 0) + 1
    return kept, by_category


def _done_window_response(request, team_id, today, done_since, whole_days):
    """Every open to-do of any day, whole days from `done_since` on (and `whole_days`), and a
    count of the completed ones left out."""
    today_start = datetime.combine(today, datetime.min.time(), user_zone(request.user))
    mine = ToDoGroup.objects.filter(team_id=team_id, user_id=request.user.id)
    live = ToDoItem.objects.filter(group=OuterRef("pk")).filter(
        Q(is_completed=False) | Q(ts_completed_at__gte=today_start)
    )
    groups = list(
        mine.filter(Q(local_date__gte=done_since) | Q(local_date__in=whole_days) | Q(Exists(live)))
        .prefetch_related("items", "items__category")
        .order_by("-local_date")
    )

    held_items, held_groups, newest_held = 0, 0, None
    partial_ids = []
    for group in groups:
        if group.local_date >= done_since or group.local_date in whole_days:
            group.sent_items, group.held_back = list(group.items.all()), {}
            continue
        partial_ids.append(group.group_id)
        group.sent_items, group.held_back = _split_held_back(group, today_start)
        count = sum(group.held_back.values())
        if count:
            held_items += count
            held_groups += 1
            newest_held = max(newest_held or group.local_date, group.local_date)

    unsent = (
        ToDoItem.objects.filter(
            group__team_id=team_id,
            group__user_id=request.user.id,
            group__local_date__lt=done_since,
        )
        .exclude(group__local_date__in=whole_days)
        .exclude(group_id__in=partial_ids)
        .aggregate(
            items=Count("item_id"),
            groups=Count("group_id", distinct=True),
            newest=Max("group__local_date"),
        )
    )
    if unsent["newest"] is not None:
        newest_held = max(newest_held or unsent["newest"], unsent["newest"])
    # The next page starts at the newest day that still has something, so a click always
    # shows more, however long the gap before it.
    next_since = newest_held and newest_held - timedelta(days=DONE_PAGE_DAYS - 1)

    return Response(
        {
            "groups": ToDoWindowGroupSerializer(groups, many=True, context=_viewer(request)).data,
            "doneSince": done_since.isoformat(),
            "nextDoneSince": next_since and next_since.isoformat(),
            "older": {
                "items": held_items + unsent["items"],
                "groups": held_groups + unsent["groups"],
            },
        },
        status=status.HTTP_200_OK,
    )


class ToDoGroupListView(AuthenticatedAPIView):
    """GET /api/v2/todo/groups/?team_id=&from=&to=  → list groups with items.

    With `recent_days=N` or `full_since=YYYY-MM-DD` (MIP-2842) the answer holds every group from
    that day on, plus older ones with an open item or an item completed since then, and says how
    much was left out: `{groups, fullSince, from, older: {groups, items}}`. Without either it is
    the bare list of the whole window, as before.

    With `done_days=N` or `done_since=YYYY-MM-DD` (plus optional `whole_days=D1,D2`) there are no
    date bounds: every open item of any day, every day from `done_since` on, and a count of the
    older completed ones: `{groups, doneSince, nextDoneSince, older}`.
    """

    def get(self, request):
        team_id = request.GET.get("team_id")
        if res := validate_request_data({"team_id": team_id}):
            return res

        # Todo groups are keyed by the CLIENT's local date, so the range
        # bounds have to be the caller's date too — that mismatch is what
        # the `+1 day` slack below was working around.
        today = user_today(request.user)

        done_window = _done_window(request, today)
        if done_window is None:
            return Response(
                {
                    "error": "done_since and whole_days must be dates and done_days a number "
                    "from 1 to 365, without from, to, recent_days or full_since."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if done_window:
            return _done_window_response(request, team_id, today, *done_window)

        date_from = _parse_date(
            request.GET.get("from"), today - timedelta(days=DEFAULT_LOOKBACK_DAYS)
        )
        # Default the upper bound to today+1, not today. The server runs in
        # UTC but groups are keyed by the *client's* local date, which can be
        # up to one calendar day ahead of UTC (max offset is +14:00). A user
        # in e.g. UTC+9 who creates "today's" group in their early-morning
        # hours produces a local_date equal to the server's tomorrow;
        # clamping `to` to the server's localdate() would hide that
        # just-created group until UTC caught up, making it vanish on the
        # next fetch. One day of slack covers every real timezone.
        date_to = _parse_date(request.GET.get("to"), today + timedelta(days=1))
        if date_from is None or date_to is None:
            return Response(
                {"error": "from and to must be dates (YYYY-MM-DD)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        full_since = _full_since(request, today)
        if full_since is None:
            return Response(
                {"error": "full_since must be a date and recent_days a number from 1 to 365."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        window = ToDoGroup.objects.filter(
            team_id=team_id,
            user_id=request.user.id,
            local_date__gte=date_from,
            local_date__lte=date_to,
        )
        groups = window
        if full_since:
            # An item finished lately keeps its old day, so "completed today" stays whole.
            cutoff = datetime.combine(full_since, datetime.min.time(), user_zone(request.user))
            live = ToDoItem.objects.filter(group=OuterRef("pk")).filter(
                Q(is_completed=False) | Q(ts_completed_at__gte=cutoff)
            )
            kept = Q(local_date__gte=full_since) | Q(Exists(live))
            groups = window.filter(kept)

        data = ToDoGroupSerializer(
            groups.prefetch_related("items", "items__category").order_by("-local_date"),
            many=True,
            context=_viewer(request),
        ).data
        if not full_since:
            return Response(data, status=status.HTTP_200_OK)

        older = window.exclude(kept).aggregate(
            groups=Count("group_id", distinct=True), items=Count("items")
        )
        return Response(
            {
                "groups": data,
                "fullSince": full_since.isoformat(),
                "from": date_from.isoformat(),
                "older": older,
            },
            status=status.HTTP_200_OK,
        )


def _replay_item(request, item_id):
    """The to-do an earlier create with this id made, if it is still the caller's."""
    item = ToDoItem.objects.filter(item_id=item_id, group__user_id=request.user.id).first()
    if item is None:
        return None
    return Response(
        ToDoItemSerializer(item, context=_viewer(request)).data, status=status.HTTP_201_CREATED
    )


class ToDoItemListView(AuthenticatedAPIView):
    """POST /api/v2/todo/items/  → create an item (creates the group lazily).

    Subitems: pass `parent_item_id` to attach the new item as a child of
    an existing item. Enforced constraints:
      * Parent must belong to the same group (same user + local_date).
      * Parent must itself be a top-level item (no grandchildren).
      * Child inherits the parent's category — any `category_id` in the
        request body is ignored when `parent_item_id` is set.

    With `correlation_id` (a UUID) the same request can be sent again: the answer is the item the
    first one made (`services/create_correlation`).
    """

    def post(self, request):
        return create_once(request, KIND_TODO, replay=_replay_item, create=self._create)

    def _create(self, request, correlation):
        team_id = request.data.get("team_id")
        local_date = _parse_date(request.data.get("local_date"))
        title = (request.data.get("title") or "").strip()
        if res := validate_request_data(
            {"team_id": team_id, "local_date": local_date, "title": title}
        ):
            return res
        if res := require_team_participant_or_response(request.user, team_id):
            return res
        if res := _refuse_long_title(title, _ITEM_TITLE_MAX):
            return res

        category_id = request.data.get("category_id")
        parent_item_id = request.data.get("parent_item_id")
        notes = request.data.get("notes")
        sort_order = request.data.get("sort_order", 0)

        def refuse(error):
            # A `Response` returned inside the block would commit the day
            # created for this item (MIP-2576).
            transaction.set_rollback(True)
            return Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            correlation.take()
            group = _get_or_create_group(team_id, request.user.id, local_date)

            parent_item = None
            if parent_item_id is not None:
                parent_item = ToDoItem.objects.filter(item_id=parent_item_id, group=group).first()
                if parent_item is None:
                    return refuse("parent_item_id not found in this group.")
                if parent_item.parent_item_id is not None:
                    return refuse("Only one level of nesting is supported.")

            # Children inherit the parent's category; ignore any
            # `category_id` the client sent for a child item.
            if parent_item is not None:
                category = parent_item.category
            else:
                category = None
                if category_id is not None:
                    category = _get_team_category(category_id, request.user.id, group.team_id)
                    if category is None:
                        return refuse("category_id not found for this user.")

            item = ToDoItem.objects.create(
                group=group,
                category=category,
                parent_item=parent_item,
                title=title,
                notes=notes,
                sort_order=sort_order,
            )
            _recompute_group_completion(group.group_id)
            correlation.done(item.item_id, group.team_id)

        return Response(
            ToDoItemSerializer(item, context=_viewer(request)).data, status=status.HTTP_201_CREATED
        )


class ToDoItemDetailView(AuthenticatedAPIView):
    """GET / PATCH / DELETE /api/v2/todo/items/<item_id>/.

    GET answers the to-do with the `localDate` of its day, for a link to one whose day the
    caller has not loaded.

    `local_date` re-homes the to-do into another day — "move this to
    tomorrow", for the leftovers of a day you didn't finish. It's the one
    field here that changes which GROUP the row belongs to rather than the
    row's own content, so it's handled apart from the others below, and only
    somebody who takes part in the to-do's live team may send it.
    """

    def get(self, request, item_id):
        item = _get_owned_item(request, item_id)
        if item is None:
            return Response({"error": "forbidden"}, status=status.HTTP_403_FORBIDDEN)
        data = ToDoItemSerializer(item, context=_viewer(request)).data
        return Response(
            {**data, "localDate": item.group.local_date.isoformat()}, status=status.HTTP_200_OK
        )

    def patch(self, request, item_id):
        item = _get_owned_item(request, item_id)
        if item is None:
            return Response({"error": "forbidden"}, status=status.HTTP_403_FORBIDDEN)

        # Resolved before the transaction so a bad date is a 400 that changed
        # nothing, not a rollback of half-applied sibling fields.
        move_to = None
        if "local_date" in request.data:
            # A move makes that day in the to-do's team, so it asks what a create there asks.
            if res := require_team_participant_or_response(request.user, item.group.team_id):
                return res
            try:
                todo_items.check_can_move(item)
            except todo_items.TodoItemError as exc:
                return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            move_to = _parse_date(request.data.get("local_date"))
            if move_to is None:
                return Response(
                    {"error": "local_date must be an ISO date (YYYY-MM-DD)."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Same for the category, and the same reason: `Response(...)` returned
        # inside `transaction.atomic()` COMMITS (only an exception rolls back),
        # so a 400 from there left whatever had already been written — the
        # reminder `apply_completion` cancels the moment it sees
        # `is_completed` (MIP-908).
        category_change = "category_id" in request.data
        new_category = None
        if category_change:
            try:
                todo_items.check_can_set_category(item)
            except todo_items.TodoItemError as exc:
                return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            cat_id = request.data.get("category_id")
            if cat_id is not None:
                new_category = _get_team_category(cat_id, request.user.id, item.group.team_id)
                if new_category is None:
                    return Response(
                        {"error": "category_id not found for this user."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        if "title" in request.data:
            title = (request.data.get("title") or "").strip()
            if res := _refuse_long_title(title, _ITEM_TITLE_MAX):
                return res

        with transaction.atomic():
            if "title" in request.data:
                item.title = title
            if "notes" in request.data:
                item.notes = request.data.get("notes")
            if "sort_order" in request.data:
                item.sort_order = int(request.data.get("sort_order") or 0)
            if "is_completed" in request.data:
                # Finishing the to-do retires any pending reminder.
                todo_items.apply_completion(item, bool(request.data.get("is_completed")))
            if category_change:
                item.category = new_category
            # Re-home into the target day, creating that group on demand
            # exactly as item creation does; the children follow and both
            # days' completion flags are recomputed.
            saved = todo_items.save_item(item, move_to=move_to)
            # Propagate tag change to children of a top-level item.
            if category_change:
                todo_items.cascade_category(item)

        item.refresh_from_db()
        # A moved row's search chunk is indexed under a date it is no longer
        # on, and so are its children's.
        saved.purge_stale_chunks()
        return Response(
            ToDoItemSerializer(item, context=_viewer(request)).data, status=status.HTTP_200_OK
        )

    def delete(self, request, item_id):
        item = _get_owned_item(request, item_id)
        if item is None:
            return Response({"error": "forbidden"}, status=status.HTTP_403_FORBIDDEN)
        # A hard delete: sub-items and every pending reminder go with it.
        todo_items.delete_item(item)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ToDoItemReminderView(AuthenticatedAPIView):
    """POST   /api/v2/todo/items/<item_id>/reminder/   remind me at T
    DELETE /api/v2/todo/items/<item_id>/reminder/   cancel

    POST body: `{"remindAt": "<ISO-8601 instant>"}` — camelCase, unlike the
    rest of the to-do surface, because this is the same body the message
    reminder endpoint takes and the client sends it from shared code.

    `remindAt` is an absolute instant computed by the CLIENT, presets
    included ("tomorrow 9am" is 9am wherever the user is, and the browser is
    the only party that reliably knows that). The server's job is to refuse
    instants it cannot honour: the past, and beyond a year.
    """

    def post(self, request, item_id):
        item = _get_owned_item(request, item_id)
        if item is None:
            return Response({"error": "forbidden"}, status=status.HTTP_403_FORBIDDEN)
        # A reminder about something already ticked off would be retired
        # unfired anyway (`_retire_if_moot`), so refuse it here rather than
        # accept a promise we know we will not keep. The UI doesn't offer
        # the option on a completed row — this is for anything else.
        if item.is_completed:
            return Response(
                {"error": todo_reminders.ALREADY_COMPLETED},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw = body_object(request).get("remindAt")
        remind_at = dateparse.parse_datetime(raw) if isinstance(raw, str) else None
        if remind_at is None:
            return Response(
                {"error": "remindAt must be an ISO-8601 datetime."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if timezone.is_naive(remind_at):
            # A naive instant is ambiguous, and guessing costs the user the
            # one thing this feature sells: arriving at the right moment.
            return Response(
                {"error": "remindAt must carry a UTC offset."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            todo_reminders.validate_remind_at(remind_at)
        except todo_reminders.ReminderWindowError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        reminder = todo_reminders.set_reminder(item=item, remind_at=remind_at)
        return Response(
            {"reminder": ToDoItemReminderSerializer(reminder).data},
            status=status.HTTP_201_CREATED,
        )

    def delete(self, request, item_id):
        # Idempotent — cancelling a reminder that isn't there is not an
        # error, and the client drops its own copy optimistically.
        item = _get_owned_item(request, item_id)
        if item is None:
            return Response({"error": "forbidden"}, status=status.HTTP_403_FORBIDDEN)
        todo_reminders.cancel_pending(item=item)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ToDoItemReminderListView(AuthenticatedAPIView):
    """GET /api/v2/todo/reminders/

    The requesting user's pending to-do reminders, soonest first. Read at
    boot so a row can say "reminder set for …" — nothing in the to-do
    payload implies it, and a reminder you can't see is one you set twice.
    """

    def get(self, request):
        pending = list(todo_reminders.pending_for_user(request.user))
        # Nothing else can tell us the dispatcher is dead: an unfired
        # reminder produces no push, no inbox item and no log line. See
        # `reminder_window.warn_if_overdue`.
        todo_reminders.warn_if_overdue(pending)
        return Response(
            {
                "reminders": ToDoItemReminderSerializer(pending, many=True).data,
                "server_time": timezone.now().isoformat(),
            }
        )


_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_TEXT_COLORS = {"black", "white"}
_CATEGORY_NAME_MAX = ToDoCategory._meta.get_field("name").max_length


def _clean_category_colors(data):
    """Validate the `color` / `text_color` keys of a category write.

    Returns `({model_field: value}, None)` for the keys that were sent, or
    `(None, error_message)`. `color` is a `#rrggbb` hex (the tag palette's
    presets); `text_color` is `black` / `white` (what `TagColorOption`
    carries) or a hex. Both are optional: an absent key is left alone, so
    the agent's by-name create keeps the model default.
    """
    out = {}
    if "color" in data:
        color = data.get("color")
        if not isinstance(color, str) or not _HEX_COLOR.match(color.strip()):
            return None, "color must be a hex value like #1dc200."
        out["color"] = color.strip().lower()
    if "text_color" in data:
        text_color = data.get("text_color")
        text_color = text_color.strip().lower() if isinstance(text_color, str) else None
        if text_color not in _TEXT_COLORS and not (text_color and _HEX_COLOR.match(text_color)):
            return None, "text_color must be 'black', 'white' or a hex value."
        out["text_color"] = text_color
    return out, None


class ToDoCategoryListView(AuthenticatedAPIView):
    """GET (list) / POST (create) /api/v2/todo/categories/."""

    def get(self, request):
        team_id = request.GET.get("team_id")
        if res := validate_request_data({"team_id": team_id}):
            return res
        categories = ToDoCategory.objects.filter(team_id=team_id, user_id=request.user.id).order_by(
            "sort_order", "category_id"
        )
        return Response(
            ToDoCategorySerializer(categories, many=True).data, status=status.HTTP_200_OK
        )

    def post(self, request):
        team_id = request.data.get("team_id")
        name = (request.data.get("name") or "").strip()
        if res := validate_request_data({"team_id": team_id, "name": name}):
            return res
        if res := require_team_participant_or_response(request.user, team_id):
            return res

        if len(name) > _CATEGORY_NAME_MAX:
            return Response(
                {"error": f"name must be at most {_CATEGORY_NAME_MAX} characters."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        colors, error = _clean_category_colors(request.data)
        if error:
            return Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)

        # get_or_create: a tag that already has this name is returned as it
        # is (its colour is changed with PATCH, not by re-creating it).
        category, _ = ToDoCategory.objects.get_or_create(
            team_id=team_id,
            user_id=request.user.id,
            name=name,
            defaults={"sort_order": request.data.get("sort_order", 0), **colors},
        )
        return Response(ToDoCategorySerializer(category).data, status=status.HTTP_201_CREATED)


class ToDoCategoryDetailView(AuthenticatedAPIView):
    """PATCH / DELETE /api/v2/todo/categories/<category_id>/."""

    def _get_owned(self, request, category_id):
        category = get_object_or_404(ToDoCategory, category_id=category_id)
        if category.user_id != request.user.id:
            return None
        return category

    def patch(self, request, category_id):
        category = self._get_owned(request, category_id)
        if category is None:
            return Response({"error": "forbidden"}, status=status.HTTP_403_FORBIDDEN)
        colors, error = _clean_category_colors(request.data)
        if error:
            return Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)
        if "name" in request.data:
            raw_name = request.data.get("name") or ""
            name = raw_name.strip() if isinstance(raw_name, str) else ""
            if not name or len(name) > _CATEGORY_NAME_MAX:
                return Response(
                    {"error": f"name is required, at most {_CATEGORY_NAME_MAX} characters."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # Renaming onto another tag's name would hit
            # `uniq_todo_category_per_user` and surface as a 500.
            if (
                ToDoCategory.objects.filter(
                    team_id=category.team_id, user_id=category.user_id, name=name
                )
                .exclude(category_id=category.category_id)
                .exists()
            ):
                return Response(
                    {"error": "You already have a tag with that name."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            category.name = name
        for field, value in colors.items():
            setattr(category, field, value)
        if "sort_order" in request.data:
            sort_order = as_int(request.data.get("sort_order") or 0)
            if sort_order is None:
                return Response(
                    {"error": "sort_order must be an integer."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            category.sort_order = sort_order
        category.save()
        return Response(ToDoCategorySerializer(category).data, status=status.HTTP_200_OK)

    def delete(self, request, category_id):
        category = self._get_owned(request, category_id)
        if category is None:
            return Response({"error": "forbidden"}, status=status.HTTP_403_FORBIDDEN)
        category.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ToDoScheduleListView(AuthenticatedAPIView):
    """GET (list) / POST (create) /api/v2/todo/schedules/.

    A schedule is a recurring rule (an RRULE string) that the CLIENT
    expands into daily items — the server only stores the rule and the
    `last_materialized_date` cursor the client advances via PATCH.
    """

    def get(self, request):
        team_id = request.GET.get("team_id")
        if res := validate_request_data({"team_id": team_id}):
            return res
        # List active AND inactive so the modal can show paused rules.
        schedules = ToDoSchedule.objects.filter(team_id=team_id, user_id=request.user.id).order_by(
            "-ts_created_at"
        )
        return Response(
            ToDoScheduleSerializer(schedules, many=True).data, status=status.HTTP_200_OK
        )

    def post(self, request):
        team_id = request.data.get("team_id")
        title = (request.data.get("title") or "").strip()
        rrule = (request.data.get("rrule") or "").strip()
        start_date = _parse_date(request.data.get("start_date"))
        if res := validate_request_data(
            {"team_id": team_id, "title": title, "rrule": rrule, "start_date": start_date}
        ):
            return res
        if res := require_team_participant_or_response(request.user, team_id):
            return res
        if res := _refuse_long_title(title, _SCHEDULE_TITLE_MAX):
            return res

        category = None
        category_id = request.data.get("category_id")
        if category_id is not None:
            category = _get_team_category(category_id, request.user.id, team_id)
            if category is None:
                return Response(
                    {"error": "category_id not found for this user."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        schedule = ToDoSchedule.objects.create(
            team_id=team_id,
            user_id=request.user.id,
            title=title,
            rrule=rrule,
            start_date=start_date,
            category=category,
            is_active=bool(request.data.get("is_active", True)),
        )
        return Response(ToDoScheduleSerializer(schedule).data, status=status.HTTP_201_CREATED)


class ToDoScheduleDetailView(AuthenticatedAPIView):
    """PATCH / DELETE /api/v2/todo/schedules/<schedule_id>/."""

    def _get_owned(self, request, schedule_id):
        return _get_owned_schedule(request, schedule_id)

    def patch(self, request, schedule_id):
        schedule = self._get_owned(request, schedule_id)
        if schedule is None:
            return Response({"error": "forbidden"}, status=status.HTTP_403_FORBIDDEN)

        if "title" in request.data:
            schedule.title = (request.data.get("title") or "").strip()
            if res := _refuse_long_title(schedule.title, _SCHEDULE_TITLE_MAX):
                return res
        if "rrule" in request.data:
            schedule.rrule = (request.data.get("rrule") or "").strip()
        if "start_date" in request.data:
            parsed = _parse_date(request.data.get("start_date"))
            if parsed is None:
                return Response(
                    {"error": "invalid start_date."}, status=status.HTTP_400_BAD_REQUEST
                )
            schedule.start_date = parsed
        if "is_active" in request.data:
            schedule.is_active = bool(request.data.get("is_active"))
        if "last_materialized_date" in request.data:
            # Nullable on purpose: null resets the cursor (re-arm the
            # rule for today). Any non-null value must parse.
            raw = request.data.get("last_materialized_date")
            if raw is None:
                schedule.last_materialized_date = None
            else:
                parsed = _parse_date(raw)
                if parsed is None:
                    return Response(
                        {"error": "invalid last_materialized_date."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                schedule.last_materialized_date = parsed
        if "category_id" in request.data:
            cat_id = request.data.get("category_id")
            if cat_id is None:
                schedule.category = None
            else:
                category = _get_team_category(cat_id, request.user.id, schedule.team_id)
                if category is None:
                    return Response(
                        {"error": "category_id not found for this user."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                schedule.category = category
        schedule.save()
        return Response(ToDoScheduleSerializer(schedule).data, status=status.HTTP_200_OK)

    def delete(self, request, schedule_id):
        schedule = self._get_owned(request, schedule_id)
        if schedule is None:
            return Response({"error": "forbidden"}, status=status.HTTP_403_FORBIDDEN)
        schedule.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# A claim names the day the CLIENT is on. Any real device's date is within a day of the server's
# UTC date (zones run from UTC-12 to UTC+14), so a date further out than this is a mistake, and
# one far in the future would lock the rule: its cursor would stay ahead of every real day.
CLAIM_DAY_SLACK = timedelta(days=2)


class ToDoScheduleClaimView(AuthenticatedAPIView):
    """POST / DELETE /api/v2/todo/schedules/<schedule_id>/claim/  (MIP-3052).

    A client claims a scheduled to-do's day; only one call gets `claimed: true` (see
    `todo_schedule_claims`). With `create_item: true` the server creates the to-do in the same
    transaction and returns it (`item` is null when the claim was lost or the day already has
    it). Without it, an older client creates the to-do itself after winning.

    POST   {"date": "YYYY-MM-DD", "create_item"?: bool}
                                        -> {"claimed": bool, "schedule": {...}, "item"?: {...}|null}
    DELETE {"date": "YYYY-MM-DD", "previous": date|null} -> {"released": bool, "schedule": {...}}
        The winner's way back when creating the item failed: the cursor returns to `previous`,
        only while it is still `date`.

    Either way `schedule` is the rule as it is now, so a client that lost can adopt its cursor.
    """

    def _get_owned(self, request, schedule_id):
        return _get_owned_schedule(request, schedule_id)

    @staticmethod
    def _day(raw):
        """The claimed day, or None when it is missing, not a date, or not near today."""
        day = _parse_date(raw)
        if day is None or abs(day - timezone.now().date()) > CLAIM_DAY_SLACK:
            return None
        return day

    def post(self, request, schedule_id):
        schedule = self._get_owned(request, schedule_id)
        if schedule is None:
            return Response({"error": "forbidden"}, status=status.HTTP_403_FORBIDDEN)
        day = self._day(request.data.get("date"))
        if day is None:
            return Response({"error": "invalid date."}, status=status.HTTP_400_BAD_REQUEST)

        create_item = request.data.get("create_item") is True
        if create_item:
            # The to-do goes into the schedule's team.
            if res := require_team_participant_or_response(request.user, schedule.team_id):
                return res
            claimed, item = claim_day_and_create_item(schedule.schedule_id, request.user.id, day)
        else:
            claimed = claim_day(schedule.schedule_id, request.user.id, day)
        schedule.refresh_from_db()
        body = {"claimed": claimed, "schedule": ToDoScheduleSerializer(schedule).data}
        if create_item:
            body["item"] = item and ToDoItemSerializer(item, context=_viewer(request)).data
        return Response(body, status=status.HTTP_200_OK)

    def delete(self, request, schedule_id):
        schedule = self._get_owned(request, schedule_id)
        if schedule is None:
            return Response({"error": "forbidden"}, status=status.HTTP_403_FORBIDDEN)
        day = self._day(request.data.get("date"))
        previous_raw = request.data.get("previous")
        previous = _parse_date(previous_raw)
        if day is None or (previous_raw is not None and previous is None):
            return Response({"error": "invalid date."}, status=status.HTTP_400_BAD_REQUEST)
        if previous is not None and previous >= day:
            return Response(
                {"error": "previous must be before date."}, status=status.HTTP_400_BAD_REQUEST
            )

        released = release_day(schedule.schedule_id, request.user.id, day, previous)
        schedule.refresh_from_db()
        return Response(
            {"released": released, "schedule": ToDoScheduleSerializer(schedule).data},
            status=status.HTTP_200_OK,
        )
