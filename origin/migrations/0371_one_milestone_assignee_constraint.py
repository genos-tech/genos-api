"""A milestone has one assignee (MIP-4385): the database allows one row per milestone."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("origin", "0370_one_milestone_assignee_data")]

    operations = [
        migrations.AddConstraint(
            model_name="milestoneassignees",
            constraint=models.UniqueConstraint(
                fields=("milestone",), name="one_assignee_per_milestone"
            ),
        )
    ]
