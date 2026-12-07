"""Gold scorecard delivery views enqueue work and expose event-scoped history without sending mail."""

from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone
from registration.models import Event, EventTeamAssignment, School, Season
from registration.stage import ScorecardsEmailed

from core.tests.roles import role_user
from scoring.models import ScorecardAttempt, ScorecardDispatch, ScoringTemplate, ServiceScore
from scoring.views.export import _deny_external_urls
from team.models import SchoolInfo, Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def roster(client):
    client.force_login(role_user("gold_team"))
    season = Season.objects.create(name="Example season", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Invitational", event_type="invitational", date=date(2026, 1, 10), is_active=True
    )
    ScoringTemplate.objects.create(service_max=Decimal("1000"))
    infos = []
    for number, name, emails in (
        (1, "School One", ("coach@example.edu", "alternate@example.edu")),
        (2, "School Two", ("coach@example.org", "")),
        (3, "School Three", ("", "")),
    ):
        team = Team.objects.create(team_number=number, team_name=f"Team {number:02d}", is_active=True)
        school = School.for_name(name)
        EventTeamAssignment.objects.create(event=event, team=team, school=school)
        infos.append(
            SchoolInfo.objects.create(team=team, school=school, contact_email=emails[0], secondary_email=emails[1])
        )
        ServiceScore.objects.create(team=team, service_points=Decimal(500 - number * 10))
    return event, infos


def _team_url(event, info, name="event_team_scorecard_delivery"):
    return reverse(f"scoring:{name}", args=[event.pk, info.team.team_number, info.school_id])


def _address_post(client, event, info, data):
    return client.post(
        reverse("scoring:scorecard_delivery_action", args=[info.team.team_number]),
        {"event_id": event.pk, "school_id": info.school_id, "confirm": "1", **data},
    )


def _bulk_post(client, event, **data):
    url = reverse("scoring:event_scorecard_delivery", args=[event.pk])
    token = client.get(url).context["overview"].roster_token
    return client.post(
        reverse("scoring:queue_scorecard_delivery"),
        {"event_id": event.pk, "roster_token": token, "confirm": "1", **data},
    )


def test_bulk_queues_only_school_contacts_and_captures_school_content(client, roster, mailoutbox, settings):
    event, (first, _, _) = roster
    settings.ORG_SHORT_NAME = "Example"
    ServiceScore.objects.filter(team=first.team).update(sla_violations=Decimal("-10.00"))
    response = _bulk_post(client, event, custom_message="Review <this> together.")
    assert response.url == reverse("scoring:event_scorecard_delivery", args=[event.pk])
    attempts = list(ScorecardAttempt.objects.select_related("payload", "recipient__delivery"))
    assert {attempt.address for attempt in attempts} == {
        "coach@example.edu",
        "alternate@example.edu",
        "coach@example.org",
    }
    assert len({attempt.task_id for attempt in attempts}) == 2
    for attempt in attempts:
        name = attempt.recipient.delivery.school_name
        assert name in attempt.payload.text_body
        assert name in attempt.payload.pdf_html
        assert "Review <this> together." in attempt.payload.text_body
        assert "Review &lt;this&gt; together." in attempt.payload.html_body
        assert "Example Competition" in attempt.payload.text_body
        if attempt.address == first.contact_email:
            assert "--10" not in attempt.payload.html_body
            assert '<td class="negative">-10.00</td>' in attempt.payload.html_body
    assert not mailoutbox
    _bulk_post(client, event)
    assert ScorecardAttempt.objects.count() == 3


def test_school_without_addresses_can_add_one_without_sending_or_editing_school_contacts(client, roster):
    event, (_, _, info) = roster
    response = client.get(_team_url(event, info))
    assert b"No contact addresses for this school" in response.content
    row = response.context["row"]
    response = _address_post(
        client, event, info, {"token": row.edit_token, "action": "add", "address": "new@example.edu"}
    )
    assert response.url == _team_url(event, info)
    page = client.get(response.url)
    assert b"Send to new@example.edu" in page.content
    assert not ScorecardAttempt.objects.exists()
    info.refresh_from_db()
    assert info.contact_email == ""
    _bulk_post(client, event)
    assert not ScorecardAttempt.objects.filter(address="new@example.edu").exists()


def test_legacy_receipt_is_not_address_evidence_or_permission_to_bulk_resend(client, roster):
    event, (info, _, _) = roster
    ScorecardsEmailed(event.pk, 2, 0, "old-receipt").record("operator")
    page = client.get(_team_url(event, info))
    assert b"No per-address record" in page.content
    assert b"Resend to coach@example.edu" in page.content
    assert b"Accepted by mail relay" not in page.content
    _bulk_post(client, event)
    assert not ScorecardAttempt.objects.exists()


def test_unknown_attempt_needs_exact_audited_reconciliation(client, roster):
    event, (info, _, _) = roster
    _bulk_post(client, event)
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now())
    attempt = ScorecardAttempt.objects.get(address=info.contact_email)
    attempt.status = ScorecardAttempt.Status.UNKNOWN
    attempt.save(update_fields=["status"])
    url = _team_url(event, info)
    page = client.get(url)
    assert b"Record Not Submitted" in page.content
    assert b"Resend to coach@example.edu" not in page.content
    data = {
        "token": page.context["row"].token,
        "action": "reconcile_failed",
        "recipient_id": attempt.recipient_id,
    }
    _address_post(client, event, info, {**data, "attempt_id": attempt.pk + 1})
    attempt.refresh_from_db()
    assert not attempt.reconciled_at
    _address_post(client, event, info, {**data, "attempt_id": attempt.pk})
    attempt.refresh_from_db()
    assert attempt.reconciliation == ScorecardAttempt.Reconciliation.FAILED
    assert attempt.reconciled_at is not None
    assert attempt.reconciled_by == attempt.requested_by
    assert ScorecardAttempt.objects.count() == 3
    assert b"Confirmed not submitted" in client.get(url).content


def test_settled_auth_pause_stops_polling_and_resume_never_requeues_unknown(client, roster):
    event, _ = roster
    _bulk_post(client, event)
    dispatch = ScorecardDispatch.objects.get(event=event)
    dispatch.paused_at = timezone.now()
    dispatch.revision = 1
    dispatch.save(update_fields=["paused_at", "revision"])
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.PAUSED)
    unknown = ScorecardAttempt.objects.get(address="coach@example.org")
    unknown.status = ScorecardAttempt.Status.UNKNOWN
    unknown.save(update_fields=["status"])
    status = client.get(reverse("scoring:scorecard_delivery_status", args=[event.pk]))
    assert b"Resume Delivery" in status.content
    assert b"hx-trigger" not in status.content
    response = client.post(
        reverse("scoring:resume_scorecard_delivery"), {"event_id": event.pk, "revision": 1, "confirm": "1"}
    )
    assert response.url == reverse("scoring:event_scorecard_delivery", args=[event.pk])
    unknown.refresh_from_db()
    assert unknown.status == ScorecardAttempt.Status.UNKNOWN
    assert ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.QUEUED).count() == 2


def test_old_team_link_and_poll_never_expose_replacement_school(client, roster):
    event, (info, _, _) = roster
    _bulk_post(client, event)
    old_url, old_poll = _team_url(event, info), _team_url(event, info, "scorecard_team_delivery_status")
    replacement = School.for_name("Replacement School")
    EventTeamAssignment.objects.filter(event=event, team=info.team).update(school=replacement)
    SchoolInfo.objects.filter(pk=info.pk).update(school=replacement, contact_email="replacement@example.edu")
    history = client.get(old_url)
    assert b"coach@example.edu" in history.content
    assert b"replacement@example.edu" not in history.content
    assert b"Add Address" not in history.content
    assert b"assignment changed" in client.get(old_poll).content
    event.is_active = False
    event.is_finalized = True
    event.save(update_fields=["is_active", "is_finalized"])
    assert b"coach@example.edu" in client.get(old_url).content


def test_status_and_mutations_require_gold(client, roster):
    event, (info, _, _) = roster
    client.force_login(role_user("red_team"))
    assert client.get(_team_url(event, info)).status_code == 403
    assert client.get(_team_url(event, info, "scorecard_team_delivery_status")).status_code == 403
    assert _address_post(client, event, info, {"action": "add", "address": "invalid@example.edu"}).status_code == 403


def test_scorecard_pdf_blocks_file_urls():
    with pytest.raises(ValueError, match="External URL fetching is disabled"):
        _deny_external_urls("file:///etc/passwd")
