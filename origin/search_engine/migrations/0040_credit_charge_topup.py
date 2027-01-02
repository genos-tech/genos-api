from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("search_engine", "0039_agentstep_approval_snapshot_json"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="aicreditentry",
            constraint=models.UniqueConstraint(
                condition=models.Q(("entry_type", "charge_topup")),
                fields=("ref_id",),
                name="uq_credit_topup_per_row",
            ),
        ),
    ]
