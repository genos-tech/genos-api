from rest_framework import serializers

from origin.models.task.task_reminder_models import TaskReminder


class TaskReminderSerializer(serializers.ModelSerializer):
    """A pending task reminder; field names match the message and to-do ones."""

    taskId = serializers.IntegerField(source="task_id", read_only=True)
    remindAt = serializers.DateTimeField(source="remind_at", read_only=True)
    tsCreated = serializers.DateTimeField(source="ts_created_at", read_only=True)

    class Meta:
        model = TaskReminder
        fields = ["id", "taskId", "remindAt", "tsCreated"]
