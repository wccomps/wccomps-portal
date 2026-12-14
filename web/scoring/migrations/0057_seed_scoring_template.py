from django.db import migrations


def seed_scoring_template(apps, schema_editor):
    templates = apps.get_model("scoring", "ScoringTemplate").objects.using(schema_editor.connection.alias)
    if not templates.exists():
        templates.create()


class Migration(migrations.Migration):
    dependencies = [("scoring", "0056_orange_adjustment_origin")]
    operations = [
        migrations.AlterModelOptions(
            name="scoringtemplate",
            options={
                "get_latest_by": "pk",
                "verbose_name": "Scoring Template",
                "verbose_name_plural": "Scoring Templates",
            },
        ),
        # A seeded template may have been edited before a rollback.
        migrations.RunPython(seed_scoring_template, migrations.RunPython.noop),
    ]
