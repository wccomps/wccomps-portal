from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def flag_unverified_slots(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    # Migration 0019 recorded the current assignment, not who held the slot during play.
    alias = schema_editor.connection.alias
    roster = (
        apps.get_model("registration", "EventTeamAssignment")
        .objects.using(alias)
        .filter(event__is_active=True, event__results__isnull=True)
    )
    team = models.OuterRef("team_id")
    red = apps.get_model("scoring", "RedTeamScore").objects.filter(affected_teams=team)
    assignments = apps.get_model("orange_team", "OrangeAssignment").objects.filter(team_id=team)
    recorded = assignments.filter(status="pending").filter(
        models.Q(score__isnull=False) | models.Q(results__met=True) | models.Q(results__points_awarded__isnull=False)
    )
    tickets = apps.get_model("ticketing", "Ticket").objects.filter(team_id=team)
    activity = models.Exists(red) | models.Exists(assignments.exclude(status="pending")) | models.Exists(tickets)
    for model in ("ServiceScore", "ServiceDetail", "InjectScore", "OrangeTeamScore", "IncidentReport"):
        activity |= models.Exists(apps.get_model("scoring", model).objects.filter(team_id=team))
    roster.filter(
        models.Q(event__roster_state="legacy") & activity
        | models.Q(event__roster_state__in=["legacy", "frozen"]) & models.Exists(recorded)
    ).update(needs_score_review=True)


class Migration(migrations.Migration):
    dependencies = [
        ("registration", "0019_event_roster_state"),
        ("orange_team", "0012_orangeassignmentresult_points_awarded_and_more"),
    ]
    operations = [
        migrations.AlterField(
            model_name="eventteamassignment",
            name="prestart_score_evidence",
            field=models.BooleanField(db_column="prestart_score_evidence", default=False),
        ),
        migrations.RenameField(
            model_name="eventteamassignment", old_name="prestart_score_evidence", new_name="needs_score_review"
        ),
        migrations.RunPython(flag_unverified_slots, migrations.RunPython.noop),
    ]
