from django.db import migrations


def seed_scoring_template(apps, schema_editor):
    templates = apps.get_model("scoring", "ScoringTemplate").objects.using(schema_editor.connection.alias)
    if not templates.exists():
        templates.create()


class Migration(migrations.Migration):
    dependencies = [("scoring", "0056_orange_adjustment_origin")]
    # A seeded template may have been edited before a rollback.
    operations = [migrations.RunPython(seed_scoring_template, migrations.RunPython.noop)]
