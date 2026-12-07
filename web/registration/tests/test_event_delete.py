"""Events with live assignments, finalized results, or delivery attempts are retained with their season."""

from datetime import date

import pytest
from django.contrib.messages import get_messages
from django.db.models.deletion import ProtectedError
from django.test import Client
from django.urls import reverse
from scoring.models import ScorecardAttempt, ScorecardDelivery, ScorecardDispatch, ScorecardPayload, ScorecardRecipient

from registration.models import Event, EventResult, EventTeamAssignment, School, Season
from registration.services import cancel_event, set_team_school
from team.models import Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def season():
    return Season.objects.create(name="2026", year=2026, is_active=True)


@pytest.fixture
def gold_client(gold_team_user):
    client = Client()
    client.force_login(gold_team_user)
    return client


def _event(season, **fields):
    return Event.objects.create(season=season, name="Inv", event_type="invitational", date=date(2026, 10, 3), **fields)


def _assigned(season):
    event = _event(season)
    team = Team.objects.create(team_number=1, team_name="Team 01")
    EventTeamAssignment.objects.create(event=event, team=team, school=School.for_name("Example University"))
    return event


def _with_result(season):
    event = _event(season)
    EventResult.objects.create(
        event=event, school=School.for_name("Example University"), team_number=1, total_score=0, scorecard={}
    )
    return event


def _delivery(event, assignment):
    return ScorecardDelivery.objects.create(
        dispatch=ScorecardDispatch.objects.create(event=event),
        team=assignment.team,
        school=assignment.school,
        assignment_id=assignment.pk,
        team_number=assignment.team.team_number,
        school_name=assignment.school.name,
    )


def _with_attempt(season):
    event = _event(season, is_active=True)
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    set_team_school(team, "Example University", contact_email="coach@example.edu")
    delivery = _delivery(event, event.team_assignments.get())
    recipient = ScorecardRecipient.objects.create(
        delivery=delivery, address="coach@example.edu", address_key="coach@example.edu"
    )
    payload = ScorecardPayload.objects.create(
        delivery=delivery, subject="Scorecard", text_body="Your scorecard", html_body="<p>Your scorecard</p>"
    )
    attempt = ScorecardAttempt.objects.create(
        recipient=recipient,
        payload=payload,
        address=recipient.address,
        address_key=recipient.address_key,
        requested_by="gold",
        status=ScorecardAttempt.Status.UNKNOWN,
    )

    event = cancel_event(event, "gold")

    attempt.refresh_from_db()
    assert attempt.status == ScorecardAttempt.Status.UNKNOWN
    assert not event.is_active and not event.is_finalized
    assert not event.team_assignments.exists()
    return event


KEPT = {
    "open": (lambda season: _event(season, is_active=True), "is open"),
    "finalized": (lambda season: _event(season, is_finalized=True), "has finalized results"),
    "results": (_with_result, "has finalized results"),
    "assignments": (_assigned, "has schools assigned to teams"),
    "attempts": (_with_attempt, "has scorecard delivery attempts"),
}


@pytest.mark.parametrize("kind", KEPT)
def test_a_kept_event_is_not_deleted_and_says_why(gold_client, season, kind):
    make, reason = KEPT[kind]
    event = make(season)
    url = reverse("registration_event_delete", args=[event.pk])

    page = gold_client.get(url).content.decode()
    response = gold_client.post(url)

    assert reason in page
    assert Event.objects.filter(pk=event.pk).exists()
    assert response.status_code == 302
    assert any(reason in str(m) for m in get_messages(response.wsgi_request))


@pytest.mark.parametrize("has_draft", [False, True])
def test_an_unused_event_is_deleted(gold_client, season, has_draft):
    event = _assigned(season) if has_draft else _event(season)
    if has_draft:
        _delivery(event, event.team_assignments.get())
        event.team_assignments.all().delete()

    gold_client.post(reverse("registration_event_delete", args=[event.pk]))

    assert not Event.objects.filter(pk=event.pk).exists()


@pytest.mark.parametrize("kind", KEPT)
def test_a_season_holding_a_kept_event_is_not_deleted_and_says_why(gold_client, season, kind):
    make, reason = KEPT[kind]
    make(season)
    url = reverse("registration_season_delete", args=[season.pk])

    page = gold_client.get(url).content.decode()
    response = gold_client.post(url)

    assert reason in page
    assert Season.objects.filter(pk=season.pk).exists()
    assert response.status_code == 302
    assert any(reason in str(m) for m in get_messages(response.wsgi_request))


def test_a_season_with_only_unused_events_is_deleted(gold_client, season):
    _event(season)

    gold_client.post(reverse("registration_season_delete", args=[season.pk]))

    assert not Season.objects.filter(pk=season.pk).exists()
    assert not Event.objects.exists()


@pytest.mark.parametrize("through_season", [False, True])
def test_database_model_deletion_cannot_cascade_through_retained_attempts(season, through_season):
    event = _with_attempt(season)
    target = season if through_season else event

    with pytest.raises(ProtectedError):
        target.delete()

    assert ScorecardAttempt.objects.filter(recipient__delivery__dispatch__event_id=event.pk).exists()


@pytest.fixture
def admin_client(admin_user):
    client = Client()
    client.force_login(admin_user)
    return client


@pytest.mark.parametrize("kind", KEPT)
def test_the_admin_cannot_delete_a_kept_event_or_its_season(admin_client, season, kind):
    event = KEPT[kind][0](season)

    event_response = admin_client.post(reverse("admin:registration_event_delete", args=[event.pk]), {"post": "yes"})
    season_response = admin_client.post(reverse("admin:registration_season_delete", args=[season.pk]), {"post": "yes"})

    assert event_response.status_code == 403
    assert season_response.status_code == 403
    assert Event.objects.filter(pk=event.pk).exists()


@pytest.mark.parametrize("kind", KEPT)
def test_the_admin_bulk_delete_keeps_a_kept_event_and_its_season(admin_client, season, kind):
    event = KEPT[kind][0](season)

    for model, pk in (("event", event.pk), ("season", season.pk)):
        admin_client.post(
            reverse(f"admin:registration_{model}_changelist"),
            {"action": "delete_selected", "_selected_action": [pk], "post": "yes"},
        )

    assert Event.objects.filter(pk=event.pk).exists()
    assert Season.objects.filter(pk=season.pk).exists()


def test_the_admin_deletes_an_unused_event(admin_client, season):
    event = _event(season)

    admin_client.post(reverse("admin:registration_event_delete", args=[event.pk]), {"post": "yes"})

    assert not Event.objects.filter(pk=event.pk).exists()
