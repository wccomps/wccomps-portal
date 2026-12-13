from django.db import migrations


def retire_flagged_copies(apps, schema_editor):
    # As with the former confirmation, refresh only the copy reused by bulk mail, never an attempt.
    db = schema_editor.connection.alias
    assignments = apps.get_model("registration", "EventTeamAssignment").objects.using(db)
    deliveries = apps.get_model("scoring", "ScorecardDelivery").objects.using(db)
    flagged = assignments.filter(event__is_active=True, needs_score_review=True)
    for event, school, slot in flagged.values_list("event_id", "school_id", "team__team_number"):
        deliveries.filter(dispatch__event_id=event, school_id=school, team_number=slot).update(payload=None)


class Migration(migrations.Migration):
    dependencies = [
        ("registration", "0020_review_score_owners"),
        ("scoring", "0055_scorecard_attempt_message_id"),
    ]

    operations = [
        migrations.RunPython(retire_flagged_copies, migrations.RunPython.noop),
        migrations.RemoveField(model_name="eventteamassignment", name="needs_score_review"),
    ]
