from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("origin", "0342_direct_chat_host_left_at")]

    operations = [
        migrations.AddField(
            model_name="pushsubscription",
            name="session_family",
            field=models.CharField(blank=True, db_default="", default="", max_length=64),
        ),
    ]
