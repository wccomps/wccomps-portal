from datetime import date

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

BEFORE = ("registration", "0018_merge_closeout_evidence_finalreport")
AFTER = ("registration", "0019_event_roster_state")


@pytest.mark.django_db(transaction=True)
def test_roster_lock_rolls_back_until_scored_slots_have_event_assignments():
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    event = None
    try:
        apps = MigrationExecutor(connection).migrate([BEFORE]).apps
        Event = apps.get_model("registration", "Event")
        EventTeamAssignment = apps.get_model("registration", "EventTeamAssignment")
        School = apps.get_model("registration", "School")
        Season = apps.get_model("registration", "Season")
        Team = apps.get_model("team", "Team")
        Ticket = apps.get_model("ticketing", "Ticket")
        season = Season.objects.create(name="Test season", year=2026)
        event = Event.objects.create(
            season=season, name="Open qualifier", date=date(2026, 10, 3), event_type="qualifier", is_active=True
        )
        closed = Event.objects.create(
            season=season, name="Past invitational", date=date(2026, 9, 12), event_type="invitational"
        )
        slots = {
            n: Team.objects.create(team_number=n, team_name=f"Team {n}", is_active=n in (21, 23)) for n in range(21, 26)
        }
        schools = {n: School.objects.create(name=f"Test School {n}", name_key=f"test school {n}") for n in slots}
        existing = EventTeamAssignment.objects.create(event=event, team=slots[24], school=schools[24])
        EventTeamAssignment.objects.create(event=closed, team=slots[22], school=schools[22])

        detail = apps.get_model("scoring", "ServiceDetail").objects.create(team=slots[21], service_name="dns")
        finding = apps.get_model("scoring", "RedTeamScore").objects.create(points_per_team=0)
        finding.affected_teams.add(slots[22], slots[24])
        charge = Ticket.objects.create(team=slots[23], ticket_number="T-23", is_approved=True, points_charged=-5)
        Ticket.objects.create(team=slots[25], ticket_number="T-25A", is_approved=True, points_charged=0)
        Ticket.objects.create(team=slots[25], ticket_number="T-25B", is_approved=False, points_charged=5)

        with pytest.raises(
            RuntimeError,
            match=rf"Open qualifier \(id {event.pk}\).*without an event assignment: 21, 22, 23\. Restore .*rerun",
        ):
            MigrationExecutor(connection).migrate([AFTER])

        with connection.cursor() as cursor:
            for model, column in ((Event, "roster_state"), (EventTeamAssignment, "prestart_score_evidence")):
                columns = connection.introspection.get_table_description(cursor, model._meta.db_table)
                assert column not in {field.name for field in columns}
        assert list(EventTeamAssignment.objects.filter(event=event).values_list("pk", flat=True)) == [existing.pk]

        for n in (21, 22, 23):
            EventTeamAssignment.objects.create(event=event, team=slots[n], school=schools[n])
        migrated = MigrationExecutor(connection).migrate([AFTER]).apps
        events = migrated.get_model("registration", "Event").objects
        assert events.get(pk=event.pk, is_active=True).roster_state == "legacy"
        assert events.get(pk=closed.pk).roster_state == "setup"
        detail.refresh_from_db()
        assert detail.team_id == slots[21].pk
        assert set(finding.affected_teams.values_list("team_number", flat=True)) == {22, 24}
        charge.refresh_from_db()
        assert charge.is_approved and charge.points_charged == -5

        migrated.get_model("registration", "EventTeamAssignment").objects.create(
            event_id=event.pk, team_id=slots[25].pk, school_id=schools[25].pk
        )
        reviewed = MigrationExecutor(connection).migrate([("registration", "0020_review_score_owners")]).apps
        assignments = reviewed.get_model("registration", "EventTeamAssignment").objects
        assert set(assignments.filter(needs_score_review=True).values_list("event_id", "team_id")) == {
            (event.pk, slot.pk) for slot in slots.values()
        }
    finally:
        if event is not None:
            Event.objects.filter(pk=event.pk).update(is_active=False)
        MigrationExecutor(connection).migrate(latest)
