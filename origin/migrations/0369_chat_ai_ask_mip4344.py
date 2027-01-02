from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("origin", "0368_task_ai_ask_surfaces_mip4343")]

    operations = [
        migrations.AddField(
            model_name="taskaiask",
            name="done_text",
            field=models.CharField(blank=True, db_default="", default="", max_length=500),
        ),
        migrations.AddConstraint(
            model_name="taskaiask",
            constraint=models.UniqueConstraint(
                condition=models.Q(("surface", "chat")),
                fields=("comment_ref",),
                name="unique_chat_ai_ask",
            ),
        ),
        migrations.AddIndex(
            model_name="taskaiask",
            index=models.Index(
                condition=models.Q(("surface", "chat")),
                fields=["thread_ref", "asker"],
                name="chat_ai_ask",
            ),
        ),
    ]
