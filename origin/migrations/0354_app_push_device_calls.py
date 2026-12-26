from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("origin", "0353_apple_revocation"),
    ]

    operations = [
        migrations.AddField(
            model_name="apppushdevice",
            name="calls",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
