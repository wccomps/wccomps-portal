from django.db import migrations, models


def mark_unclassified_links(apps, schema_editor):
    scores = apps.get_model("scoring", "OrangeTeamScore").objects.using(schema_editor.connection.alias)
    # A deleted assignee may have taken the assignment with them, leaving its published score.
    scores.filter(orange_check__isnull=False).update(independent_adjustment=False)


class Migration(migrations.Migration):
    dependencies = [("scoring", "0055_scorecard_attempt_message_id")]

    operations = [
        migrations.AddField(
            model_name="orangeteamscore",
            name="independent_adjustment",
            field=models.BooleanField(
                default=True, help_text="Confirm this score is separate from a new assignment for this team and check."
            ),
        ),
        migrations.RunPython(mark_unclassified_links, migrations.RunPython.noop),
    ]
