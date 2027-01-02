from django.db import migrations

# The twelve per-action switches 0248 read, and the one it added to them. Spelled out: a migration
# must not change when `services/ai_app_switches.py` does.
EARLIER_KEYS = (
    "ai_app_task_created",
    "ai_app_task_status",
    "ai_app_task_commented",
    "ai_app_comment_deleted",
    "ai_app_milestone_created",
    "ai_app_milestone_status",
    "ai_app_milestone_deleted",
    "ai_app_note_created",
    "ai_app_note_edited",
    "ai_app_note_deleted",
    "ai_app_todo_created",
    "ai_app_todo_deleted",
)
LATER_KEYS = (
    "ai_app_note_commented",
    "ai_app_note_sharing",
    "ai_app_project_members",
    "ai_app_refusal_burst",
    "ai_app_app_connected",
)
NEW_KEY = "ai_app_task_deleted"
# The switches that started on before it (MIP-2009, MIP-2063). The others start off, and the settings
# page stores a switch only when somebody touches it: turning these off is turning everything off.
STARTED_ON = (
    "ai_app_comment_deleted",
    "ai_app_milestone_deleted",
    "ai_app_note_deleted",
    "ai_app_todo_deleted",
    "ai_app_note_sharing",
    "ai_app_project_members",
    "ai_app_refusal_burst",
    "ai_app_app_connected",
)


def carry_the_opt_out(apps, schema_editor):
    """As 0248: a member who switched every AI-app notice off meant "none of it", so "task deleted"
    (MIP-4324) starts off for exactly them: all twelve earlier switches stored off, or every switch
    that started on stored off, and in both none stored on. Anyone else keeps the default for the
    new one (on), and a stored value is never touched."""
    Pref = apps.get_model("origin", "NotificationPreference")
    # In both groups, so the scan reads nobody else.
    candidates = Pref.objects.filter(category_settings__ai_app_note_deleted=False)
    for pref in candidates.iterator():
        settings = dict(pref.category_settings or {})
        if NEW_KEY in settings:
            continue
        if any(settings.get(key) is True for key in EARLIER_KEYS + LATER_KEYS):
            continue
        if any(all(settings.get(k) is False for k in ks) for ks in (EARLIER_KEYS, STARTED_ON)):
            settings[NEW_KEY] = False
            pref.category_settings = settings
            pref.save(update_fields=["category_settings"])


class Migration(migrations.Migration):
    dependencies = [
        ("origin", "0365_note_task_chip_ids_idx"),
    ]

    operations = [
        migrations.RunPython(carry_the_opt_out, migrations.RunPython.noop),
    ]
