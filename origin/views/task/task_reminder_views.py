"""Reminders on a task or milestone (MIP-3058). Private to the caller."""

from django.utils import dateparse, timezone
from rest_framework import status
from rest_framework.response import Response

from origin.models.task.task_models import TaskMaster
from origin.serializers.task.task_reminder_serializers import TaskReminderSerializer
from origin.services import task_reminders
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import body_object
from origin.views.utils.scope_guards import can_access_task


def _not_found() -> Response:
    # One answer for "no such task" and "not yours to open": task ids are sequential.
    return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)


class TaskReminderView(AuthenticatedAPIView):
    """POST / DELETE /api/v2/task/<task_id>/reminder/

    `remindAt` is an ISO 8601 instant with an offset, computed by the browser.
    A closed task can be reminded about.
    """

    def post(self, request, task_id):
        if not can_access_task(task_id, request.user.id):
            return _not_found()
        task = TaskMaster.objects.filter(task_id=task_id).first()
        if task is None or not task_reminders.may_remind(task, request.user.id):
            return _not_found()
        raw = body_object(request).get("remindAt")
        try:
            remind_at = dateparse.parse_datetime(raw) if isinstance(raw, str) else None
        except ValueError:  # well formed but impossible, e.g. day 40
            remind_at = None
        if remind_at is None or timezone.is_naive(remind_at):
            return Response(
                {"error": "remindAt must be an ISO-8601 datetime with a UTC offset."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            task_reminders.validate_remind_at(remind_at)
        except task_reminders.ReminderWindowError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        reminder = task_reminders.set_reminder(user=request.user, task=task, remind_at=remind_at)
        return Response(
            {"reminder": TaskReminderSerializer(reminder).data},
            status=status.HTTP_201_CREATED,
        )

    def delete(self, request, task_id):
        # Idempotent. Not gated on task access: it only ever cancels the caller's own row.
        task_reminders.cancel_pending(user=request.user, task_id=task_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class TaskReminderListView(AuthenticatedAPIView):
    """GET /api/v2/task/reminders/ — the caller's pending reminders, soonest first."""

    def get(self, request):
        pending = list(task_reminders.pending_for_user(request.user))
        task_reminders.warn_if_overdue(pending)
        return Response(
            {
                "reminders": TaskReminderSerializer(pending, many=True).data,
                "server_time": timezone.now().isoformat(),
            }
        )
