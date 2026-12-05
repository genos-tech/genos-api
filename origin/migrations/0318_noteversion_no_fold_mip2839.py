from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0317_test_team_reset_action_mip2699"),
    ]

    operations = [
        migrations.AddField(
            model_name="noteversionmaster",
            name="no_fold",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
