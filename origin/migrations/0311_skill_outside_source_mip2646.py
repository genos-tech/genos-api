"""MIP-2646: `Skill.outside_source_at`, the mark of a copy of an outside author's skill.

Copies made before this are marked from `forked_from`: the source is (or has been) public, is not
official and is somebody else's; then every copy of a marked copy. A source deleted since leaves no
trace to follow."""

from django.db import migrations, models
from django.db.models import F, Q
from django.utils import timezone


def mark_existing_copies(apps, schema_editor):
    Skill = apps.get_model("origin", "Skill")
    now = timezone.now()
    ids = list(
        Skill.objects.filter(
            Q(forked_from__visibility="public") | Q(forked_from__public_from_version_no__gt=0),
            forked_from__is_official=False,
        )
        .exclude(forked_from__owner_id=F("owner_id"))
        .values_list("pk", flat=True)
    )
    while ids:
        Skill.objects.filter(pk__in=ids).update(outside_source_at=now)
        ids = list(
            Skill.objects.filter(
                forked_from_id__in=ids, outside_source_at__isnull=True
            ).values_list("pk", flat=True)
        )


class Migration(migrations.Migration):
    dependencies = [("origin", "0310_drop_customuser_base_country_mip2630")]

    operations = [
        migrations.AddField(
            model_name="skill",
            name="outside_source_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="skillrunconfirmation",
            name="kind",
            field=models.CharField(
                choices=[
                    ("outside", "the first run of one version of an outside author's skill"),
                    ("harmful", "a copy whose source was taken down as harmful"),
                    ("copied", "a copy of an outside author's skill"),
                ],
                max_length=8,
            ),
        ),
        migrations.RunPython(mark_existing_copies, migrations.RunPython.noop),
    ]
