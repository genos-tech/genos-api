"""A milestone has one assignee (MIP-4385): move any other person to its Collaborators.

Production had no milestone with two or more on 2027-01-02, so this does nothing there. It is
here so the constraint of the next migration can never fail on a database that has some. The
oldest row stays the assignee, as the task row has shown; the others become Collaborators of
the milestone's own task if they may be one (they can open it), and their rows are removed.
"""

from django.db import migrations
from django.db.models import Count
from django.utils import timezone


def keep_one_assignee(apps, schema_editor):
    MilestoneAssignees = apps.get_model("origin", "MilestoneAssignees")
    TaskMaster = apps.get_model("origin", "TaskMaster")
    several = (
        MilestoneAssignees.objects.values("milestone_id")
        .annotate(people=Count("id"))
        .filter(people__gt=1)
        .values_list("milestone_id", flat=True)
    )
    for milestone_id in list(several):
        rows = list(
            MilestoneAssignees.objects.filter(milestone_id=milestone_id)
            .select_related("milestone", "user")
            .order_by("ts_created_at", "id")
        )
        kept, extras = rows[0], rows[1:]
        milestone = kept.milestone
        if not milestone.is_deleted:
            task_id = milestone.task_id
            if task_id is None:
                # A milestone from before every milestone had a task of its own.
                from origin.models.task.milestone_models import (  # noqa: PLC0415
                    MilestoneMaster,
                )
                from origin.services.milestone_service import ensure_backing_task  # noqa: PLC0415

                live = MilestoneMaster.objects.get(milestone_id=milestone_id)
                task_id = ensure_backing_task(live).task_id
            from origin.views.utils.scope_guards import task_reader_ids  # noqa: PLC0415

            candidates = [row.user_id for row in extras if not row.user.is_deleted]
            readers = task_reader_ids(
                milestone.project_id,
                kept.user_id,
                milestone.reporter_id,
                candidates,
                team_id=milestone.team_id,
            )
            task = TaskMaster.objects.get(task_id=task_id)
            task.collaborators.add(*[pk for pk in candidates if str(pk) in readers])
            task.collaborators.remove(kept.user_id)
            # So a browser that syncs "rows changed since" hears of it.
            TaskMaster.objects.filter(task_id=task_id).update(ts_updated_at=timezone.now())
        MilestoneAssignees.objects.filter(pk__in=[row.pk for row in extras]).delete()


class Migration(migrations.Migration):
    dependencies = [("origin", "0369_chat_ai_ask_mip4344")]

    operations = [migrations.RunPython(keep_one_assignee, migrations.RunPython.noop)]
