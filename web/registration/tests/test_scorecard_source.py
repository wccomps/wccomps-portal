from concurrent.futures import ThreadPoolExecutor
from datetime import date
from queue import Queue
from time import monotonic, sleep

import pytest
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from orange_team.models import OrangeAssignment, OrangeCheck
from scoring.models import InjectScore, ServiceScore

from registration.models import (
    Event,
    EventResult,
    EventTeamAssignment,
    RegistrationContact,
    RegistrationEventEnrollment,
    School,
    Season,
    TeamRegistration,
)
from registration.scorecard_source import LIVE_OWNERSHIP_UNPROVEN, live_scorecard_assignments, saved_scorecard
from registration.services import (
    SchoolListRow,
    add_to_school_list,
    import_school_list,
    remove_team_school,
    set_team_school,
)
from registration.tests.shown import close_reviewed_event
from team.models import Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def event():
    season = Season.objects.create(name="Synthetic season", year=2026, is_active=True)
    return Event.objects.create(season=season, name="Synthetic event", event_type="qualifier", date=date(2026, 1, 1))


def _slot(number):
    return Team.objects.create(team_number=number, team_name=f"Team {number}", is_active=True)


def _row(team, name):
    return SchoolListRow(team.team_number, name, "coach@example.edu")


def _school(team, name):
    return set_team_school(team, name, contact_email="coach@example.edu").school


def _grade(team, *, approved=True):
    return InjectScore.objects.create(
        team=team,
        inject_id="synthetic",
        inject_name="Synthetic inject",
        points_awarded=20,
        feedback="Synthetic feedback from the previous school",
        is_approved=approved,
        feedback_approved=approved,
    )


def test_a_clean_imported_slot_keeps_proof_until_a_school_handover(event):
    first, second = _slot(1), _slot(2)
    import_school_list(event, [_row(first, "School One"), _row(second, "School Two")], "gold")
    # Replacing the list atomically changes assignment IDs, but only the unchanged school held its slot continuously.
    import_school_list(event, [_row(first, "School One"), _row(second, "School Three")], "gold")
    _grade(first)
    _grade(second)
    assert live_scorecard_assignments(event) == {event.team_assignments.get(team=first).pk}

    original = event.team_assignments.get(team=first)
    _school(first, "School Four")
    _school(first, original.school.name)
    assert live_scorecard_assignments(event) == set()


@pytest.mark.parametrize("verified", [True, False], ids=["known-owner", "unverified-legacy"])
def test_rename_to_an_existing_school_record_keeps_only_established_proof(event, verified):
    team = _slot(1)
    if verified:
        import_school_list(event, [_row(team, "Original College")], "gold")
    else:
        event.open()
        school = School.for_name("Original College")
        EventTeamAssignment.objects.create(event=event, team=team, school=school)
        _school(team, school.name)
    renamed_school = School.for_name("Renamed College")
    _grade(team)

    set_team_school(team, renamed_school.name, contact_email="coach@example.edu", rename=True)

    assignment = event.team_assignments.get(team=team)
    assert assignment.school_id == renamed_school.pk
    assert live_scorecard_assignments(event) == ({assignment.pk} if verified else set())


def test_late_school_on_a_clean_unused_slot_is_not_blocked_by_another_slots_grade(event):
    first, second, third = _slot(1), _slot(2), _slot(3)
    import_school_list(event, [_row(first, "School One")], "gold")
    pending_grade = _grade(second, approved=False)
    add_to_school_list(event, [_row(second, "School Two"), _row(third, "School Three")], "gold")
    InjectScore.objects.filter(pk=pending_grade.pk).update(is_approved=True, feedback_approved=True)
    _grade(third)

    assert live_scorecard_assignments(event) == set(
        event.team_assignments.exclude(team=second).values_list("pk", flat=True)
    )


@pytest.mark.parametrize("legacy", [False, True], ids=["known-owner", "unverified-legacy"])
def test_remove_and_readd_does_not_turn_a_used_slot_into_a_new_clean_slot(event, legacy):
    first, second = _slot(1), _slot(2)
    import_school_list(event, [_row(first, "School One")], "gold")
    if legacy:
        school = School.for_name("School Two")
        previous = EventTeamAssignment.objects.create(event=event, team=second, school=school)
        # Updating ordinary contact fields must not grandfather historical ownership.
        _school(second, school.name)
        assert previous.pk not in live_scorecard_assignments(event)
    else:
        school = _school(second, "School Two")
        previous = event.team_assignments.get(team=second)
        assert previous.pk in live_scorecard_assignments(event)
    remove_team_school(second)
    _school(second, school.name)
    _grade(second)
    replacement = event.team_assignments.get(team=second)
    assert replacement.pk != previous.pk
    assert replacement.pk not in live_scorecard_assignments(event)


def test_saved_card_is_bound_to_its_event_school_and_slot_even_before_close_out(event):
    first = _slot(1)
    import_school_list(event, [_row(first, "School One")], "gold")
    original = event.team_assignments.get(team=first)
    legacy_verified = EventResult.objects.create(
        event=event,
        school=original.school,
        team_number=first.team_number,
        total_score=10,
        scorecard={"frozen": True},
        email_ownership_verified=True,
    )
    _grade(first)
    replacement = _school(first, "School Two")

    assert saved_scorecard(event, original.school_id, first.team_number) == legacy_verified
    assert saved_scorecard(event, replacement.pk, first.team_number) is None
    with pytest.raises(ValueError, match="no saved scorecard for this team number"):
        saved_scorecard(event, original.school_id, 2)


def test_new_saved_card_does_not_authorize_email_without_explicit_verification(event):
    first = _slot(1)
    import_school_list(event, [_row(first, "School One")], "gold")
    school_id = event.team_assignments.get(team=first).school_id
    EventResult.objects.create(
        event=event, school_id=school_id, team_number=first.team_number, total_score=10, scorecard={"frozen": True}
    )

    with pytest.raises(ValueError, match=LIVE_OWNERSHIP_UNPROVEN):
        saved_scorecard(event, school_id, first.team_number)


@pytest.mark.django_db(transaction=True)
def test_close_out_does_not_make_ambiguous_score_ownership_authoritative_for_email(event):
    first, second = _slot(1), _slot(2)
    import_school_list(event, [_row(first, "School One"), _row(second, "School Two")], "gold")
    known_school = event.team_assignments.get(team=first).school_id
    _grade(first)
    _grade(second)
    replacement = _school(second, "School Three")

    outcome = close_reviewed_event(event, "gold")

    assert outcome.results == 2
    assert saved_scorecard(outcome.event, known_school, first.team_number) is not None
    with pytest.raises(ValueError, match=LIVE_OWNERSHIP_UNPROVEN):
        saved_scorecard(outcome.event, replacement.pk, second.team_number)
    assert outcome.event.results.get(school=replacement).rank is not None


def _orange_grade(team):
    volunteer = User.objects.create_user("orange-volunteer")
    check = OrangeCheck.objects.create(title="Synthetic service check", max_points=10)
    OrangeAssignment.objects.create(team=team, user=volunteer, orange_check=check, status="submitted", score=10)


def _in_background(callback, pid_queue):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            pid_queue.put(cursor.fetchone()[0])
        return callback()
    finally:
        connection.close()


def _wait_for_roster_to_block_on_our_transaction(assignment, pid):
    deadline = monotonic() + 5
    while not assignment.done():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
            if cursor.fetchone()[0]:
                return
        assert monotonic() < deadline, "Assignment did not reach the score writer's transaction"
        sleep(0.005)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("write_grade", [_grade, _orange_grade], ids=["inject", "orange-pregrade"])
def test_assignment_cannot_miss_a_score_write_that_has_not_committed(event, write_grade):
    first, second = _slot(1), _slot(2)
    import_school_list(event, [_row(first, "School One")], "gold")
    assigning_pid: Queue[int] = Queue()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            write_grade(second)
            assignment = pool.submit(_in_background, lambda: _school(second, "School Two"), assigning_pid)
            # This write must be seen after it commits, even for an Orange grade not yet approved into a score.
            _wait_for_roster_to_block_on_our_transaction(assignment, assigning_pid.get(timeout=5))
        assignment.result(timeout=5)

    assert event.team_assignments.get(team=second).pk not in live_scorecard_assignments(event)


@pytest.mark.django_db(transaction=True)
def test_assign_teams_locks_all_selected_slots_before_service_score_tables(event, gold_team_user, monkeypatch):
    monkeypatch.setattr("registration.views.random.shuffle", lambda teams: teams.sort(key=lambda team: team.pk))

    event.open()
    first = Team.objects.create(team_number=1, team_name="Team 01", is_active=False)
    second = Team.objects.create(team_number=2, team_name="Team 02", is_active=False)
    for name in ("School One", "School Two"):
        reg = TeamRegistration.objects.create(school_name=name, status="approved")
        RegistrationContact.objects.create(registration=reg, role="captain", name="Captain", email="cap@example.edu")
        RegistrationEventEnrollment.objects.create(registration=reg, event=event)
    client = Client()
    client.force_login(gold_team_user)
    url = reverse("registration_assign_teams", args=[event.pk])
    assigning_pid: Queue[int] = Queue()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            Team.objects.filter(pk=second.pk).lock()
            assignment = pool.submit(_in_background, lambda: client.post(url), assigning_pid)
            _wait_for_roster_to_block_on_our_transaction(assignment, assigning_pid.get(timeout=5))
            # If Assign Teams locked the tables after locking only the first slot (or no slots), this write times out.
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '1s'")
            ServiceScore.objects.create(team=second, service_points=5)
        response = assignment.result(timeout=5)

    assert response.status_code == 302
    assert live_scorecard_assignments(event) == {event.team_assignments.get(team=first).pk}
    assert event.team_assignments.filter(team=second).exists()
