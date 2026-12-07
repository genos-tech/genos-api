from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0320_mention_group_link_suspended_mip2975"),
    ]

    operations = [
        migrations.AddField(
            model_name="apikey",
            name="expiry_notice_sent_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
