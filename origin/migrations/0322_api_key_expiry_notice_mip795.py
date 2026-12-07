from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0321_passkeys_mip2980"),
    ]

    operations = [
        migrations.AddField(
            model_name="apikey",
            name="expiry_notice_sent_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
