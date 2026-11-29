from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("origin", "0315_skill_review_audience_mip2676")]

    operations = [
        migrations.AddField(
            model_name="skillinstall",
            name="from_team",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
