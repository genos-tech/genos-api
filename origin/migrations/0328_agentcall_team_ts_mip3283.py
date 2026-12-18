from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0327_note_tags_mip3276"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="agentcall",
            index=models.Index(fields=["team", "-ts"], name="agentcall_team_ts"),
        ),
    ]
