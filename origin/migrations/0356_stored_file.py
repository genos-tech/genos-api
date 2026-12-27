import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0355_app_push_device_voip_token"),
    ]

    operations = [
        migrations.CreateModel(
            name="StoredFile",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("path", models.CharField(max_length=500, unique=True)),
                ("size_bytes", models.BigIntegerField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("released_at", models.DateTimeField(blank=True, null=True)),
                (
                    "owner",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("size_bytes__gte", 0)),
                        name="storedfile_size_not_negative",
                    )
                ],
            },
        ),
        migrations.AlterField(
            model_name="opsalert",
            name="kind",
            field=models.CharField(
                choices=[
                    ("security", "Security alert"),
                    ("cron_failed", "Cron failed"),
                    ("cron_missed", "Cron missed"),
                    ("server_errors", "Server errors"),
                    ("cert_expiry", "Certificate expiring"),
                    ("opensearch_capacity", "OpenSearch capacity"),
                    ("huddle_minutes", "Huddle minutes"),
                    ("media_disk", "Uploads disk"),
                ],
                max_length=24,
            ),
        ),
    ]
