from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0333_huddles_mip3530"),
    ]

    operations = [
        migrations.AddField(
            model_name="huddle",
            name="alone_since",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
