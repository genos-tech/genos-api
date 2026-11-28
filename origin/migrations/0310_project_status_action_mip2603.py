"""MIP-2603: quick status buttons per project (`ProjectStatusAction`).

A project that already set up its statuses gets the default actions here; the others get them
with their built-in statuses, and are served them computed until then.
"""

import django.db.models.deletion
from django.db import migrations, models

# A copy of `services/project_status_actions.DEFAULT_PAIRS` as of this migration.
DEFAULT_PAIRS = (
    ("Open", "WIP"),
    ("In Review", "WIP"),
    ("Open", "In Review"),
    ("WIP", "Closed"),
    ("Blocked", "WIP"),
    ("Pending", "WIP"),
    ("Closed", "Open"),
    ("Rejected", "Open"),
)


def seed(apps, schema_editor):
    ProjectStatus = apps.get_model("origin", "ProjectStatus")
    ProjectStatusAction = apps.get_model("origin", "ProjectStatusAction")
    by_project: dict = {}
    for row in ProjectStatus.objects.filter(builtin_key__isnull=False).values(
        "status_id", "project_id", "team_id", "builtin_key"
    ):
        by_project.setdefault(row["project_id"], {})[row["builtin_key"]] = row
    ProjectStatusAction.objects.bulk_create(
        [
            ProjectStatusAction(
                team_id=rows[before]["team_id"],
                project_id=project_id,
                before_status_id=rows[before]["status_id"],
                after_status_id=rows[after]["status_id"],
                position=index,
                is_default=True,
            )
            for project_id, rows in by_project.items()
            for index, (before, after) in enumerate(DEFAULT_PAIRS)
            if before in rows and after in rows
        ],
        batch_size=500,
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0309_drop_customuser_phone_number_mip2471"),
    ]

    operations = [
        migrations.CreateModel(
            name="ProjectStatusAction",
            fields=[
                ("action_id", models.BigAutoField(primary_key=True, serialize=False)),
                ("title", models.CharField(blank=True, max_length=24, null=True)),
                ("position", models.IntegerField(default=0)),
                ("enabled", models.BooleanField(default=True)),
                ("is_default", models.BooleanField(default=False)),
                ("ts_created_at", models.DateTimeField(auto_now_add=True)),
                ("ts_updated_at", models.DateTimeField(auto_now=True)),
                (
                    "after_status",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="origin.projectstatus",
                    ),
                ),
                (
                    "before_status",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="origin.projectstatus",
                    ),
                ),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="project_status_actions",
                        to="origin.projectmaster",
                    ),
                ),
                (
                    "team",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="team_project_status_actions",
                        to="origin.teammaster",
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="projectstatusaction",
            constraint=models.UniqueConstraint(
                fields=("project", "before_status", "after_status"),
                name="uniq_project_status_action_pair",
            ),
        ),
        migrations.AddConstraint(
            model_name="projectstatusaction",
            constraint=models.CheckConstraint(
                condition=models.Q(("before_status", models.F("after_status")), _negated=True),
                name="project_status_action_differs",
            ),
        ),
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
