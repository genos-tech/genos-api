# MIP-4196: when an AI app was given a person's answer. Four columns on the small question table,
# each nullable or with a database default, so the code being replaced can still insert rows.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0361_service_notice_delivery"),
    ]

    operations = [
        migrations.AddField(
            model_name="taskquestion",
            name="picked_up_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="taskquestion",
            name="picked_up_app",
            field=models.CharField(blank=True, db_default="", default="", max_length=16),
        ),
        migrations.AddField(
            model_name="taskquestion",
            name="asked_session",
            field=models.CharField(blank=True, db_default="", default="", max_length=32),
        ),
        migrations.AddField(
            model_name="taskquestion",
            name="session_got_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
