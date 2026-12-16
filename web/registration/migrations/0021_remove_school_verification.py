from django.db import migrations, models


def retire_flagged_copies(apps, schema_editor):
    # Clear the bulk-mail pointer without changing payloads referenced by existing attempts.
    db = schema_editor.connection.alias
    assignments = apps.get_model("registration", "EventTeamAssignment").objects.using(db)
    deliveries = apps.get_model("scoring", "ScorecardDelivery").objects.using(db)
    flagged = assignments.filter(
        event__is_active=True,
        needs_score_review=True,
        event__scorecard_dispatch=models.OuterRef("dispatch_id"),
        school_id=models.OuterRef("school_id"),
        team__team_number=models.OuterRef("team_number"),
    )
    deliveries.filter(models.Exists(flagged)).update(payload=None)


class Migration(migrations.Migration):
    dependencies = [
        ("registration", "0020_review_score_owners"),
        ("scoring", "0055_scorecard_attempt_message_id"),
    ]

    operations = [
        migrations.RunPython(retire_flagged_copies, migrations.RunPython.noop),
        migrations.RemoveField(model_name="eventteamassignment", name="needs_score_review"),
    ]
