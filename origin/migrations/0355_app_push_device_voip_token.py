from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0354_app_push_device_calls"),
    ]

    operations = [
        migrations.AddField(
            model_name="apppushdevice",
            name="voip_token",
            field=models.CharField(blank=True, db_default="", default="", max_length=200),
        ),
    ]
