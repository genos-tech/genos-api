from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("origin", "0314_internal_accounts_mip2653")]

    operations = [
        migrations.AddField(
            model_name="skill",
            name="review_audience",
            field=models.CharField(blank=True, db_default="", default="", max_length=8),
        ),
    ]
