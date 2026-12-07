from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def lock_existing_open_event(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    event = apps.get_model("registration", "Event")
    event.objects.using(schema_editor.connection.alias).filter(is_active=True).update(roster_state="legacy")


class Migration(migrations.Migration):
    dependencies = [
        ("registration", "0018_merge_closeout_evidence_finalreport"),
    ]

    operations = [
        migrations.AddField(
            model_name="event",
            name="roster_state",
            field=models.CharField(
                choices=[("setup", "Setup"), ("frozen", "Frozen"), ("legacy", "Legacy")],
                default="setup",
                max_length=6,
            ),
        ),
        migrations.AddField(
            model_name="eventteamassignment",
            name="prestart_score_evidence",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(lock_existing_open_event, migrations.RunPython.noop),
    ]
