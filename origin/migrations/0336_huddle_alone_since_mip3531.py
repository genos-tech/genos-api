from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0335_phone_signed_out_action_mip3538"),
    ]

    operations = [
        migrations.AddField(
            model_name="huddle",
            name="alone_since",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
