from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0316_skill_install_from_team_mip2679"),
    ]

    operations = [
        migrations.AddField(
            model_name="noteversionmaster",
            name="no_fold",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
