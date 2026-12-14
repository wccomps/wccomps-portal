"""The school list lock is taken by the registration services' writes (Close Out, Clear leftover data and the
event and season deletes among them), Event.open and Event.close, the start of a first packet send and the resend
checks, each before it reads the open event."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from packets.models import Packet, PacketDistribution
from packets.services import PacketDistributionService, begin_distribution
from scoring.models import InjectScore, ServiceScore

from core.models import UserGroups
from core.tests.detached import join_detached_runs
from registration.models import Event, EventRosterLockedError, Season
from registration.services import (
    ImportBlockedError,
    SchoolListRow,
    add_to_school_list,
    clear_school_list,
    close_out_capture,
    close_out_event,
    import_school_list,
    remove_team_school,
    set_team_school,
)
from registration.tests.shown import new_event
from team.models import Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def team():
    return Team.objects.create(team_number=1, team_name="Team 01")


def _event(open_=True):
    season = Season.objects.create(name="2026", year=2026, is_active=True)
    return Event.objects.create(
        season=season, name="Invitational", event_type="invitational", date=date(2026, 10, 3), is_active=open_
    )


def _assert_locks_before_reading_the_open_event(queries):
    sql = [query["sql"] for query in queries.captured_queries]
    lock = next(i for i, q in enumerate(sql) if "pg_advisory_xact_lock" in q)
    check = next(i for i, q in enumerate(sql) if '"registration_event"."is_active"' in q)
    assert lock < check


@pytest.mark.parametrize("with_event", [True, False])
def test_setting_a_school_takes_the_lock(team, with_event):
    if with_event:
        _event()
    with CaptureQueriesContext(connection) as queries:
        set_team_school(team, "Example University", contact_email="c@example.edu")

    _assert_locks_before_reading_the_open_event(queries)


def test_removing_a_school_takes_the_lock(team):
    _event()
    set_team_school(team, "Example University", contact_email="c@example.edu")

    with CaptureQueriesContext(connection) as queries:
        remove_team_school(team)

    _assert_locks_before_reading_the_open_event(queries)


def test_removing_a_school_locks_the_team_before_checking_for_linked_members(team):
    """A link takes the team row's lock, so a member linking meanwhile is seen, not left on a team with no school."""
    _event()
    set_team_school(team, "Example University", contact_email="c@example.edu")

    with CaptureQueriesContext(connection) as queries:
        remove_team_school(team)

    sql = [query["sql"] for query in queries.captured_queries]
    lock = next(i for i, q in enumerate(sql) if 'FROM "team_team"' in q and "FOR NO KEY UPDATE" in q)
    check = next(i for i, q in enumerate(sql) if 'FROM "team_discordlink"' in q)
    assert lock < check


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("replace_list", [False, True], ids=["school-edit", "replace-import"])
def test_scoring_write_already_in_flight_refuses_handover(team, replace_list):
    event = _event()
    original = set_team_school(team, "Example University", contact_email="c@example.edu").info

    def replace_school():
        try:
            if replace_list:
                import_school_list(event, [SchoolListRow(team.team_number, "Other College", "o@example.edu")], "gold")
            else:
                set_team_school(team, "Other College", contact_email="o@example.edu")
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        InjectScore.objects.create(team=team, inject_id="1", inject_name="Memo", points_awarded=5)
        refusal = ImportBlockedError if replace_list else EventRosterLockedError
        with pytest.raises(refusal, match="Scoring data is being saved"):
            pool.submit(replace_school).result(timeout=5)

    assert event.team_assignments.get(team=team).school_id == original.school_id
    assert InjectScore.objects.filter(team=team, points_awarded=5).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("random_assignment", [False, True], ids=["single-add", "random-registration"])
def test_adding_schools_refuses_an_in_flight_score_write(team, random_assignment):
    from orange_team.models import OrangeAssignment, OrangeCheck

    from registration.models import RegistrationContact, RegistrationEventEnrollment, TeamRegistration
    from team.models import SchoolInfo

    event = _event()
    gold = User.objects.create(username="gold")
    UserGroups.objects.update_or_create(user=gold, defaults={"groups": ["WCComps_GoldTeam"], "authentik_id": "g"})
    client = Client()
    client.force_login(gold)
    if random_assignment:
        registration = TeamRegistration.objects.create(school_name="Example University", status="approved")
        RegistrationContact.objects.create(
            registration=registration, role="captain", name="Captain", email="coach@example.edu", phone="555"
        )
        RegistrationEventEnrollment.objects.create(registration=registration, event=event)
        url, data = reverse("registration_assign_teams", args=[event.pk]), {}
    else:
        url = reverse("school_info_add")
        data = {"school_name": "Example University", "contact_email": "coach@example.edu"}

    check = OrangeCheck.objects.create(title="Example check")

    def post():
        try:
            return client.post(url, data, follow=True)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        assignment = OrangeAssignment.objects.create(orange_check=check, team=team, user=gold, status="submitted")
        response = pool.submit(post).result(timeout=5)

    assert response.status_code == 200
    assert b"Scoring data is being saved" in response.content
    assert not event.team_assignments.exists()
    assert not SchoolInfo.objects.exists()
    assert OrangeAssignment.objects.get(pk=assignment.pk).status == "submitted"


def test_clearing_the_list_takes_the_lock_with_no_event_or_season(team):
    set_team_school(team, "Example University", contact_email="c@example.edu")

    with CaptureQueriesContext(connection) as queries:
        clear_school_list()

    _assert_locks_before_reading_the_open_event(queries)


def test_the_import_takes_the_lock_before_checking_the_event(team):
    event = _event(open_=False)

    with CaptureQueriesContext(connection) as queries:
        import_school_list(
            event, [SchoolListRow(team_number=1, school_name="Example University", contact_email="c@e.edu")], "gold"
        )

    _assert_locks_before_reading_the_open_event(queries)
    assert event.team_assignments.get().team == team


def test_starting_a_packet_send_takes_the_lock():
    _event()
    packet = Packet.objects.create(
        title="Packet", file_data=b"x", filename="p.pdf", mime_type="application/pdf", file_size=1, uploaded_by="gold"
    )

    with CaptureQueriesContext(connection) as queries:
        begin_distribution(packet)

    _assert_locks_before_reading_the_open_event(queries)


def test_starting_a_packet_send_creates_its_distributions_under_the_lock(team):
    _event()
    set_team_school(team, "Example University", contact_email="c@example.edu")
    Team.objects.filter(pk=team.pk).update(is_active=True)
    packet = Packet.objects.create(
        title="Packet", file_data=b"x", filename="p.pdf", mime_type="application/pdf", file_size=1, uploaded_by="gold"
    )

    with CaptureQueriesContext(connection) as queries:
        distributions = begin_distribution(packet)

    assert [dist.team for dist in distributions] == [team]
    assert list(PacketDistribution.objects.values_list("pk", flat=True)) == [distributions[0].pk]
    sql = [query["sql"] for query in queries.captured_queries]
    lock = next(i for i, q in enumerate(sql) if "pg_advisory_xact_lock" in q)
    create = next(i for i, q in enumerate(sql) if q.startswith('INSERT INTO "packets_packetdistribution"'))
    assert lock < create


def test_opening_an_event_takes_the_lock():
    event = _event(open_=False)

    with CaptureQueriesContext(connection) as queries:
        event.open()

    _assert_locks_before_reading_the_open_event(queries)


def test_closing_an_event_takes_the_lock():
    event = _event()

    with CaptureQueriesContext(connection) as queries:
        event.close()

    sql = [query["sql"] for query in queries.captured_queries]
    lock = next(i for i, q in enumerate(sql) if "pg_advisory_xact_lock" in q)
    write = next(i for i, q in enumerate(sql) if q.startswith('UPDATE "registration_event"'))
    assert lock < write
    event.refresh_from_db()
    assert not event.is_active


@pytest.mark.django_db(transaction=True)  # close_out_event must be the outermost transaction
def test_closing_out_takes_the_lock_before_reading_the_open_event(team):
    event = _event()
    set_team_school(team, "Example University", contact_email="c@example.edu")
    ServiceScore.objects.create(team=team, service_points=1)
    preview = close_out_capture(event).preview(event)

    with CaptureQueriesContext(connection) as queries:
        close_out_event(event, "gold", preview=preview, roster_reviewed=True)

    _assert_locks_before_reading_the_open_event(queries)


@pytest.mark.django_db(transaction=True)  # close_out_event must be the outermost transaction
def test_opening_an_event_for_the_current_schools_takes_the_lock(team):
    Season.objects.create(name="2026", year=2026, is_active=True)
    set_team_school(team, "Example University", contact_email="c@example.edu")

    ServiceScore.objects.create(team=team, service_points=1)
    preview = close_out_capture(None).preview(None)

    with CaptureQueriesContext(connection) as queries:
        close_out_event(
            new_event("Invitational", date(2026, 10, 3), "invitational"), "gold", preview=preview, roster_reviewed=True
        )

    _assert_locks_before_reading_the_open_event(queries)


def _sent_packet(team):
    event = _event()
    set_team_school(team, "Example University", contact_email="c@example.edu")
    packet = Packet.objects.create(
        title="Packet",
        file_data=b"x",
        filename="p.pdf",
        mime_type="application/pdf",
        file_size=1,
        uploaded_by="gold",
        status="completed",
        event=event,
    )
    PacketDistribution.objects.create(packet=packet, team=team, email_status="failed")
    return packet


@patch.object(PacketDistributionService, "send_packet_email")
def test_resending_to_a_team_takes_the_lock_before_its_check_and_contact_write(_send, team):
    packet = _sent_packet(team)

    with CaptureQueriesContext(connection) as queries:
        PacketDistributionService().resend_to_team(packet, team, "new@example.edu")

    _assert_locks_before_reading_the_open_event(queries)
    sql = [query["sql"] for query in queries.captured_queries]
    lock = next(i for i, q in enumerate(sql) if "pg_advisory_xact_lock" in q)
    contact_write = next(i for i, q in enumerate(sql) if q.startswith('UPDATE "team_schoolinfo"'))
    assert lock < contact_write


@patch.object(PacketDistributionService, "send_packet_email")
def test_resending_failed_emails_takes_the_lock(_send, team):
    packet = _sent_packet(team)

    with CaptureQueriesContext(connection) as queries:
        list(PacketDistributionService().stream_resend(packet, "failed"))

    _assert_locks_before_reading_the_open_event(queries)


@pytest.mark.django_db(transaction=True)
@patch("packets.services.enable_team_account")
def test_the_admin_retry_takes_the_lock(_enable, team):
    packet = _sent_packet(team)
    school_info = team.school_info
    school_info.password = "test-password"
    school_info.save(update_fields=["password"])
    admin = User.objects.create(username="admin")
    UserGroups.objects.update_or_create(user=admin, defaults={"groups": ["WCComps_Discord_Admin"], "authentik_id": "x"})
    client = Client()
    client.force_login(admin)

    with CaptureQueriesContext(connection) as queries:
        client.post(
            reverse("admin:packets_packetdistribution_changelist"),
            {"action": "retry_failed_emails", "_selected_action": [packet.distributions.get().pk]},
        )
    join_detached_runs()

    _assert_locks_before_reading_the_open_event(queries)
    assert [message.to for message in mail.outbox] == [["c@example.edu"]]


def test_adding_schools_takes_the_lock(team):
    event = _event()

    with CaptureQueriesContext(connection) as queries:
        add_to_school_list(event, [SchoolListRow(1, "Example University", "c@example.edu")], "gold")

    _assert_locks_before_reading_the_open_event(queries)


@patch.object(PacketDistributionService, "send_packet_email")
def test_sending_to_new_teams_creates_their_distributions_under_the_lock(_send, team):
    packet = _sent_packet(team)
    set_team_school(
        Team.objects.create(team_number=2, team_name="Team 02"), "School Two", contact_email="c@example.edu"
    )

    with CaptureQueriesContext(connection) as queries:
        list(PacketDistributionService().stream_send_to_new_teams(packet))

    _assert_locks_before_reading_the_open_event(queries)
    sql = [query["sql"] for query in queries.captured_queries]
    lock = next(i for i, q in enumerate(sql) if "pg_advisory_xact_lock" in q)
    status_read = 'SELECT "packets_packet"."id", "packets_packet"."status"'
    status = next(i for i, q in enumerate(sql) if q.startswith(status_read))
    create = next(i for i, q in enumerate(sql) if q.startswith('INSERT INTO "packets_packetdistribution"'))
    assert lock < status < create


def test_assign_teams_takes_the_lock_and_skips_non_free_teams(team):
    from registration.models import RegistrationContact, RegistrationEventEnrollment, TeamRegistration

    event = _event()
    # Team 1 has a leftover ticket counter, so free_teams(event) excludes it; Team 2 is free.
    Team.objects.filter(pk=team.pk).update(ticket_counter=3)
    team2 = Team.objects.create(team_number=2, team_name="Team 02")
    reg = TeamRegistration.objects.create(school_name="Cal Poly", status="approved")
    RegistrationContact.objects.create(
        registration=reg, role="captain", name="Cap", email="cap@calpoly.edu", phone="555"
    )
    RegistrationEventEnrollment.objects.create(registration=reg, event=event)

    gold = User.objects.create(username="gold")
    UserGroups.objects.update_or_create(user=gold, defaults={"groups": ["WCComps_GoldTeam"], "authentik_id": "g"})
    client = Client()
    client.force_login(gold)

    with CaptureQueriesContext(connection) as queries:
        response = client.post(reverse("registration_assign_teams", args=[event.id]))

    assert response.status_code == 302
    _assert_locks_before_reading_the_open_event(queries)
    assert event.team_assignments.get().team == team2
