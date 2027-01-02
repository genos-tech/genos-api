import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """Asks from comments on notes and on task descriptions (MIP-4343): new columns, and `task`
    and `comment_id` may be empty for them. No row changes."""

    dependencies = [
        ('origin', '0367_task_ai_ask_mip4335'),
    ]

    operations = [
        migrations.AlterField(
            model_name='taskaiask',
            name='task',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='ai_asks', to='origin.taskmaster'),
        ),
        migrations.AlterField(
            model_name='taskaiask',
            name='comment_id',
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='taskaiask',
            name='surface',
            field=models.CharField(blank=True, db_default='', default='', max_length=12),
        ),
        migrations.AddField(
            model_name='taskaiask',
            name='note_type',
            field=models.SmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='taskaiask',
            name='note_id',
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='taskaiask',
            name='thread_ref',
            field=models.CharField(blank=True, db_default='', default='', max_length=64),
        ),
        migrations.AddField(
            model_name='taskaiask',
            name='comment_ref',
            field=models.CharField(blank=True, db_default='', default='', max_length=64),
        ),
        migrations.AddField(
            model_name='taskaiask',
            name='done_comment_ref',
            field=models.CharField(blank=True, db_default='', default='', max_length=64),
        ),
        migrations.AddConstraint(
            model_name='taskaiask',
            constraint=models.UniqueConstraint(condition=models.Q(('surface', 'note')), fields=('note_type', 'note_id', 'comment_ref'), name='unique_note_ai_ask'),
        ),
        migrations.AddConstraint(
            model_name='taskaiask',
            constraint=models.UniqueConstraint(condition=models.Q(('surface', 'task_body')), fields=('task', 'comment_ref'), name='unique_task_body_ai_ask'),
        ),
        migrations.AddIndex(
            model_name='taskaiask',
            index=models.Index(condition=models.Q(('surface', 'note')), fields=['note_type', 'note_id'], name='note_ai_ask'),
        ),
    ]
