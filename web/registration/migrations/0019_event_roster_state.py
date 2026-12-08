from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def lock_existing_open_event(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    events = apps.get_model("registration", "Event").objects.using(alias).filter(is_active=True)
    event = events.order_by("pk").values_list("pk", "name").first()
    if event is None:
        return
    event_id, name = event

    team = models.OuterRef("pk")
    assignments = apps.get_model("registration", "EventTeamAssignment").objects.using(alias)
    assigned = models.Exists(assignments.filter(event_id=event_id, team_id=team))

    # Match Close Out's scored_teams at this migration, including scores on inactive slots.
    tickets = apps.get_model("ticketing", "Ticket").objects.using(alias)
    red_scores = apps.get_model("scoring", "RedTeamScore").objects.using(alias)
    scored = models.Exists(tickets.filter(team_id=team, is_approved=True).exclude(points_charged=0)) | models.Exists(
        red_scores.filter(affected_teams=team)
    )
    for model in ("ServiceScore", "ServiceDetail", "InjectScore", "OrangeTeamScore", "IncidentReport"):
        rows = apps.get_model("scoring", model).objects.using(alias)
        scored |= models.Exists(rows.filter(team_id=team))

    teams = apps.get_model("team", "Team").objects.using(alias)
    missing = list(teams.filter(scored, ~assigned).order_by("team_number").values_list("team_number", flat=True))
    if missing:
        slots = ", ".join(map(str, missing))
        raise RuntimeError(
            f"{name} (id {event_id}) has scored team slots without an event assignment: {slots}. "
            "Restore the missing assignments from the verified event roster, then rerun the migration."
        )

    events.filter(pk=event_id).update(roster_state="legacy")


class Migration(migrations.Migration):
    dependencies = [
        ("registration", "0018_merge_closeout_evidence_finalreport"),
        ("scoring", "0025_rename_redteamfinding_to_redteamscore"),
        ("ticketing", "0014_rename_ticket_approval_fields"),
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
