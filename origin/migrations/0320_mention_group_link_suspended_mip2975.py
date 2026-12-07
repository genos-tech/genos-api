from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0319_mention_group_links_mip2939"),
    ]

    operations = [
        migrations.AddField(
            model_name="mentiongrouplink",
            name="suspended_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="mentiongrouplink",
            name="suspended_reason",
            field=models.CharField(blank=True, default="", max_length=32),
        ),
    ]
