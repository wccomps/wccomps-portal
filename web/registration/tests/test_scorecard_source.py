from concurrent.futures import ThreadPoolExecutor
from datetime import date
from queue import Queue
from time import monotonic, sleep

import pytest
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from orange_team.models import OrangeAssignment, OrangeAssignmentResult, OrangeCheck, OrangeCheckCriterion
from orange_team.services import auto_assign_check
from scoring.calculator import compute_standings, get_standing
from scoring.models import (
    InjectScore,
    ScorecardAttempt,
    ScorecardDispatch,
    ScorecardPayload,
    ScoringTemplate,
    ServiceScore,
)
from scoring.scorecard import build_scorecard_context
from scoring.snapshot import SNAPSHOT_VERSION, serialize_scorecard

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
from registration.scorecard_source import (
    LIVE_OWNERSHIP_UNPROVEN,
    ScorecardInputsBusyError,
    live_scorecard_assignments,
    saved_scorecard,
)
from registration.services import (
    SchoolListRow,
    add_to_school_list,
    import_school_list,
    remove_team_school,
    set_team_school,
)
from registration.tests.shown import close_reviewed_event
from team.models import SchoolInfo, Team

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


def _change_school(client, team, target, *, change="rename"):
    info = SchoolInfo.objects.get(team=team)
    return client.post(
        reverse("school_info_edit", args=[team.team_number]),
        {
            "shown_school": info.school_id,
            "shown_key": info.school.name_key,
            "school_name": target.name,
            "change": change,
            "contact_email": info.contact_email,
            "secondary_email": info.secondary_email,
        },
    )


def _delivery_page(client, event, team, school):
    return client.get(reverse("scoring:event_team_scorecard_delivery", args=[event.pk, team.team_number, school.pk]))


def _bulk_mail(client, event):
    url = reverse("scoring:event_scorecard_delivery", args=[event.pk])
    token = client.get(url).context["overview"].roster_token
    return client.post(
        reverse("scoring:queue_scorecard_delivery"), {"event_id": event.pk, "roster_token": token, "confirm": "1"}
    )


def _delivery_action(client, event, team, school, action, source, **extra):
    row = _delivery_page(client, event, team, school).context["row"]
    recipient = next(r for r in row.recipients if r.address == source)
    return client.post(
        reverse("scoring:scorecard_delivery_action", args=[team.team_number]),
        {
            "event_id": event.pk,
            "school_id": school.pk,
            "action": action,
            "token": row.edit_token if action == "edit" else row.token,
            "recipient_id": recipient.id,
            "attempt_id": recipient.latest.pk if recipient.latest else "",
            "source_address": source,
            "confirm": "1",
            **extra,
        },
    )


def _save_result(event, team, school):
    standings = compute_standings()
    standing = get_standing(team.team_number, standings)
    return EventResult.objects.create(
        event=event,
        school=school,
        team_number=team.team_number,
        rank=standing.rank,
        total_score=standing.total_score,
        scorecard=serialize_scorecard(build_scorecard_context(standing, standings)),
        version=SNAPSHOT_VERSION,
        email_ownership_verified=True,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("paused", [False, True], ids=["completed", "paused"])
def test_deliberate_rename_and_reimport_keep_attempts_and_captured_versions(
    event, client, gold_team_user, settings, paused
):
    settings.SCORECARD_DELIVERY_ENABLED = True
    client.force_login(gold_team_user)
    former, team = _slot(1), _slot(2)
    event.open()
    primary, secondary, corrected = "coach@example.edu", "alternate@example.edu", "corrected@example.edu"
    original = set_team_school(former, "Original College", contact_email=primary).school
    target = School.for_name("Renamed College")
    ScoringTemplate.objects.create(service_max=1000)
    ServiceScore.objects.create(team=former, service_points=500)
    _bulk_mail(client, event)
    former_attempt = ScorecardAttempt.objects.get()
    ScorecardAttempt.objects.filter(pk=former_attempt.pk).update(status=ScorecardAttempt.Status.ACCEPTED)
    former_delivery = former_attempt.recipient.delivery
    ServiceScore.objects.filter(team=former).delete()
    replacement = School.for_name("Replacement College")
    replacement_row = SchoolListRow(former.team_number, replacement.name, "new-coach@example.edu")
    original_row = SchoolListRow(team.team_number, original.name, primary, secondary)
    import_school_list(event, [replacement_row, original_row], "gold")
    assert _delivery_page(client, event, former, replacement).context["row"].delivery is None
    assert _delivery_page(client, event, former, original).context["row"].delivery == former_delivery

    ServiceScore.objects.create(team=team, service_points=500)
    saved = _save_result(event, team, original)
    ServiceScore.objects.filter(team=team).delete()  # With only the saved result, Replace is available.

    _bulk_mail(client, event)
    accepted = ScorecardAttempt.objects.get(address=primary, recipient__delivery__team=team)
    unknown = ScorecardAttempt.objects.get(address=secondary)
    ScorecardAttempt.objects.filter(pk=accepted.pk).update(status=ScorecardAttempt.Status.ACCEPTED)
    ScorecardAttempt.objects.filter(pk=unknown.pk).update(status=ScorecardAttempt.Status.UNKNOWN)
    _delivery_action(client, event, team, original, "edit", primary, address=corrected)
    _delivery_action(client, event, team, original, "send_current", corrected, custom_message="Corrected review")
    current = ScorecardAttempt.objects.get(address=corrected)
    assert current.payload_id != accepted.payload_id
    if paused:
        ScorecardAttempt.objects.filter(pk=current.pk).update(status=ScorecardAttempt.Status.PAUSED)
        ScorecardDispatch.objects.filter(event=event).update(paused_at=timezone.now())
    else:
        ScorecardAttempt.objects.filter(pk=current.pk).update(status=ScorecardAttempt.Status.ACCEPTED)
    captures = list(ScorecardPayload.objects.order_by("pk").values())

    assert _change_school(client, team, target).status_code == 302
    renamed_assignment = event.team_assignments.get(team=team)
    assert renamed_assignment.school == target
    renamed_row = SchoolListRow(team.team_number, target.name, primary, secondary)
    import_school_list(event, [replacement_row, renamed_row], "gold")
    assert event.team_assignments.get(team=team).pk != renamed_assignment.pk

    page = _delivery_page(client, event, team, target)
    assert page.status_code == 200
    row = page.context["row"]
    assert row.current_saved and row.available
    assert row.delivery.school_name == "Original College"
    assert row.delivery.payload_id == current.payload_id
    recipients = {r.address: r for r in row.recipients}
    assert not recipients[primary].enabled
    assert recipients[primary].latest.pk == accepted.pk
    assert recipients[secondary].latest.pk == unknown.pk
    assert recipients[secondary].can_reconcile and not recipients[secondary].can_resend
    assert recipients[corrected].latest.pk == current.pk
    assert recipients[corrected].can_cancel == paused
    rebound = saved_scorecard(event, target.pk, team.team_number)
    assert (rebound.pk, rebound.scorecard) == (saved.pk, saved.scorecard)
    assert list(ScorecardPayload.objects.order_by("pk").values()) == captures
    old_row = _delivery_page(client, event, former, target).context["row"]
    assert old_row.delivery == former_delivery
    assert old_row.delivery.team_number == former.team_number
    assert old_row.delivery.school_name == original.name
    assert old_row.recipients[0].latest.pk == former_attempt.pk
    assert _delivery_page(client, event, former, replacement).context["row"].delivery is None
    assert _delivery_page(client, event, former, original).status_code == 404

    if paused:
        client.post(
            reverse("scoring:resume_scorecard_delivery"),
            {"event_id": event.pk, "revision": page.context["overview"].dispatch.revision, "confirm": "1"},
        )
        current.refresh_from_db()
        assert current.status == ScorecardAttempt.Status.QUEUED
        assert current.payload_id == row.delivery.payload_id
        ScorecardAttempt.objects.filter(pk=current.pk).update(status=ScorecardAttempt.Status.ACCEPTED)

    _bulk_mail(client, event)
    assert ScorecardAttempt.objects.count() == 4
    _delivery_action(client, event, team, target, "reconcile_failed", secondary)
    unknown.refresh_from_db()
    assert unknown.reconciliation == ScorecardAttempt.Reconciliation.FAILED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("collision", ["delivery", "saved-result"])
def test_rename_refuses_a_distinct_target_and_preserves_both_school_records(
    event, client, gold_team_user, settings, collision
):
    settings.SCORECARD_DELIVERY_ENABLED = True
    client.force_login(gold_team_user)
    former, team = _slot(1), _slot(2)
    event.open()
    target = _school(former, "Earlier College")
    ScoringTemplate.objects.create(service_max=1000)
    ServiceScore.objects.create(team=former, service_points=500)
    if collision == "delivery":
        _bulk_mail(client, event)
        previous = ScorecardAttempt.objects.get()
    else:
        target_result = _save_result(event, former, target)

    remove_team_school(former)
    original = _school(team, "Current College")
    ServiceScore.objects.create(team=team, service_points=250)
    assert _delivery_page(client, event, team, original).context["row"].delivery is None
    original_result = _save_result(event, team, original)
    response = _change_school(client, team, target)
    assert response.status_code == 200
    assert "separate saved result or scorecard delivery history" in str(response.context["form"].non_field_errors())
    assert SchoolInfo.objects.get(team=team).school == original
    assert event.team_assignments.get(team=team).school == original
    assert saved_scorecard(event, original.pk, team.team_number) == original_result
    if collision == "delivery":
        previous.refresh_from_db()
        assert previous.recipient.delivery.school == target
    else:
        assert saved_scorecard(event, target.pk, former.team_number) == target_result


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("status", [ScorecardAttempt.Status.QUEUED, ScorecardAttempt.Status.PAUSED])
@pytest.mark.parametrize("open_today", [True, False], ids=["next-event-open", "no-open-event"])
def test_rename_cannot_adopt_a_school_with_outstanding_mail_at_an_earlier_event(
    event, client, gold_team_user, settings, status, open_today
):
    settings.SCORECARD_DELIVERY_ENABLED = True
    client.force_login(gold_team_user)
    former, team = _slot(1), _slot(2)
    event.open()
    target = _school(former, "Earlier College")
    original = set_team_school(team, "Current College", contact_email="original-coach@example.edu").school
    ScoringTemplate.objects.create(service_max=1000)
    ServiceScore.objects.create(team=former, service_points=500)
    target_result = _save_result(event, former, target)
    ServiceScore.objects.filter(team=former).delete()
    _bulk_mail(client, event)
    previous = ScorecardAttempt.objects.get()
    ServiceScore.objects.create(team=team, service_points=250)
    original_result = _save_result(event, team, original)
    ServiceScore.objects.filter(team=team).delete()
    if status == ScorecardAttempt.Status.PAUSED:
        ScorecardAttempt.objects.filter(pk=previous.pk).update(status=status)
        ScorecardDispatch.objects.filter(event=event).update(paused_at=timezone.now())
    event.close()
    remove_team_school(former)
    Team.objects.filter(pk=former.pk).update(is_active=False)
    set_team_school(team, original.name, contact_email=previous.address)
    if open_today:
        today = Event.objects.create(
            season=event.season, name="Next event", event_type="qualifier", event_number=2, date=date(2026, 2, 1)
        )
        today.open()
        _school(team, original.name)

    response = _change_school(client, team, target)
    assert response.status_code == 200
    assert "from an earlier event is still outstanding" in str(response.context["form"].non_field_errors())
    assert SchoolInfo.objects.get(team=team).school == original
    previous.refresh_from_db()
    assert previous.status == status
    assert previous.recipient.delivery.school == target
    assert saved_scorecard(event, target.pk, former.team_number) == target_result

    if status == ScorecardAttempt.Status.PAUSED:
        _delivery_action(client, event, former, target, "cancel_paused", previous.address)
        previous.refresh_from_db()
        assert previous.status == ScorecardAttempt.Status.CANCELED
    else:
        ScorecardAttempt.objects.filter(pk=previous.pk).update(status=ScorecardAttempt.Status.FAILED)
    assert _change_school(client, team, target).status_code == 302
    assert SchoolInfo.objects.get(team=team).school == target
    assert saved_scorecard(event, target.pk, former.team_number) == target_result
    assert saved_scorecard(event, original.pk, team.team_number) == original_result
    assert _delivery_page(client, event, former, target).context["row"].delivery == previous.recipient.delivery


@pytest.mark.parametrize("activity", ["untouched", "submitted-zero", "checked", "explicit-zero"])
def test_orange_placeholder_is_not_a_grade_but_rubric_and_submitted_scores_are(event, activity):
    first, second = _slot(1), _slot(2)
    import_school_list(event, [_row(first, "School One")], "gold")
    volunteer = User.objects.create_user("orange-volunteer")
    check = OrangeCheck.objects.create(title="Synthetic service check", max_points=10)
    criterion = OrangeCheckCriterion.objects.create(
        orange_check=check,
        label="Synthetic criterion",
        points=10,
        criterion_type="range" if activity == "explicit-zero" else "checkbox",
    )
    auto_assign_check(check, [volunteer], [second])
    assignment = check.assignments.get(team=second)
    if activity == "submitted-zero":
        assignment.status = "submitted"
        assignment.score = 0
        assignment.save(update_fields=["status", "score"])
    elif activity == "checked":
        assignment.results.get(criterion=criterion).record_grade(met=True, points=None)
    elif activity == "explicit-zero":
        assignment.results.get(criterion=criterion).record_grade(met=None, points=0)

    add_to_school_list(event, [_row(second, "School Two")], "gold")
    assert (event.team_assignments.get(team=second).pk in live_scorecard_assignments(event)) == (
        activity == "untouched"
    )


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
def test_in_flight_grade_refuses_assignment_then_retry_sees_the_grade(event, write_grade):
    first, second = _slot(1), _slot(2)
    import_school_list(event, [_row(first, "School One")], "gold")
    assigning_pid: Queue[int] = Queue()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            write_grade(second)
            assignment = pool.submit(_in_background, lambda: _school(second, "School Two"), assigning_pid)
            with pytest.raises(ScorecardInputsBusyError, match="Team data is temporarily busy"):
                assignment.result(timeout=5)
            assert not event.team_assignments.filter(team=second).exists()
            assert not SchoolInfo.objects.filter(team=second).exists()
        _school(second, "School Two")

    assert event.team_assignments.get(team=second).pk not in live_scorecard_assignments(event)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("commit_grade", [True, False], ids=["commit-grade", "roll-back-grade"])
def test_orange_grader_row_lock_refuses_roster_before_grade_is_written(event, commit_grade):
    first, second = _slot(1), _slot(2)
    import_school_list(event, [_row(first, "School One")], "gold")
    volunteer = User.objects.create_user("orange-volunteer")
    other_check = OrangeCheck.objects.create(title="Another service check", max_points=10)
    auto_assign_check(other_check, [volunteer], [second])
    check = OrangeCheck.objects.create(title="Synthetic service check", max_points=10)
    OrangeCheckCriterion.objects.create(orange_check=check, label="Synthetic range", points=10, criterion_type="range")
    auto_assign_check(check, [volunteer], [second])
    pending = check.assignments.get(team=second)

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        # Autosave acquires this lock and changes status in memory before writing either grade row.
        assignment, moved = OrangeAssignment.objects.locked_for("save", pending.pk)
        assert moved
        roster = pool.submit(_in_background, lambda: _school(second, "School Two"), Queue())
        with pytest.raises(ScorecardInputsBusyError) as busy:
            roster.result(timeout=5)
        assert str(busy.value) == "Team data is temporarily busy. No schools were changed. Try again."
        assert not event.team_assignments.filter(team=second).exists()
        assert not SchoolInfo.objects.filter(team=second).exists()
        assert not School.objects.filter(name="School Two").exists()

        assert assignment.results.get().record_grade(met=None, points=0)
        assignment.score = assignment.calculate_score()
        assignment.save(update_fields=["status", "score"])
        if not commit_grade:
            transaction.set_rollback(True)

    _school(second, "School Two")
    assert (event.team_assignments.get(team=second).pk in live_scorecard_assignments(event)) == (not commit_grade)


@pytest.mark.django_db(transaction=True)
def test_orange_child_grade_writer_can_finish_when_roster_needs_parent_and_child(event):
    first, second = _slot(1), _slot(2)
    import_school_list(event, [_row(first, "School One")], "gold")
    volunteer = User.objects.create_user("orange-volunteer")
    check = OrangeCheck.objects.create(title="Synthetic service check", max_points=10)
    OrangeCheckCriterion.objects.create(orange_check=check, label="Synthetic range", points=10, criterion_type="range")
    auto_assign_check(check, [volunteer], [second])
    assignment = check.assignments.get(team=second)
    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        # Autosave writes the result before saving the parent assignment's status and total.
        OrangeAssignmentResult.objects.filter(assignment=assignment).update(points_awarded=0)
        result = pool.submit(_in_background, lambda: _school(second, "School Two"), Queue())
        with pytest.raises(ScorecardInputsBusyError):
            result.result(timeout=5)
        OrangeAssignment.objects.filter(pk=assignment.pk).update(status="in_progress", score=0)

    _school(second, "School Two")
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
