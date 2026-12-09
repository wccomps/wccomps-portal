"""Gold scorecard delivery views enqueue work and expose event-scoped history without sending mail."""

from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone
from registration.models import Event, Season
from registration.services import EventKeptError, cancel_event, delete_event, set_team_school
from registration.tests.shown import legacy_bulk_receipt

from core.models import AuditLog
from core.tests.roles import role_user
from scoring.models import ScorecardAttempt, ScorecardDispatch, ScoringExclusion, ScoringTemplate, ServiceScore
from scoring.scorecard_pdf import render_pdf
from team.models import SchoolInfo, Team

pytestmark = pytest.mark.django_db(transaction=True)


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
        infos.append(set_team_school(team, name, contact_email=emails[0], secondary_email=emails[1]))
        ServiceScore.objects.create(team=team, service_points=Decimal(500 - number * 10))
    event.roster_state = Event.RosterState.FROZEN
    event.save(update_fields=["roster_state"])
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


def test_reload_after_contact_correction_offers_new_default_not_the_unedited_old_one(client, roster):
    event, (info, _, _) = roster
    url = _team_url(event, info)
    page = client.get(url)
    row = page.context["row"]
    _address_post(client, event, info, {"token": row.edit_token, "action": "add", "address": "entered@example.edu"})
    before = client.get(url).context["row"]
    SchoolInfo.objects.filter(pk=info.pk).update(secondary_email="corrected@example.edu")

    _address_post(
        client, event, info, {"token": before.token, "action": "send", "source_address": info.secondary_email}
    )
    assert not ScorecardAttempt.objects.exists()
    after = client.get(url)
    assert b"Send to entered@example.edu" in after.content
    assert b"Send to corrected@example.edu" in after.content
    assert b"Send to alternate@example.edu" not in after.content
    _bulk_post(client, event)
    assert set(
        ScorecardAttempt.objects.filter(recipient__delivery__school_id=info.school_id).values_list("address", flat=True)
    ) == {info.contact_email, "corrected@example.edu"}


def test_earlier_sends_show_each_events_team_totals_without_marking_addresses_sent(client, roster):
    event, _ = roster
    other = Event.objects.create(season=event.season, name="Qualifier", event_type="qualifier", date=date(2025, 12, 1))
    legacy_bulk_receipt(other, 17, 4, "other")
    legacy_bulk_receipt(event, 2, 0, "first")
    legacy_bulk_receipt(event, 1, 1, "second")

    page = client.get(reverse("scoring:event_scorecard_delivery", args=[event.pk]))
    assert b"2 reported sent, 0 reported failed" in page.content
    assert b"1 reported sent, 1 reported failed" in page.content
    assert b"17 reported sent" not in page.content
    assert b"No per-address record" in page.content
    assert b"Accepted by mail relay" not in page.content

    archive_url = reverse("scoring:event_scorecard_delivery", args=[other.pk])
    assert archive_url.encode() in client.get(reverse("scoring:email_scorecards")).content
    assert b"17 reported sent, 4 reported failed" in client.get(archive_url).content
    with pytest.raises(EventKeptError, match="earlier scorecard delivery receipts"):
        delete_event(other)


def test_legacy_receipt_is_not_address_evidence_or_permission_to_bulk_resend(client, roster):
    event, (info, _, _) = roster
    legacy_bulk_receipt(event, 2, 0, "old-receipt")
    page = client.get(_team_url(event, info))
    assert b"No per-address record" in page.content
    assert b"Send Current Scorecard to coach@example.edu" in page.content
    assert b"Resend Captured Scorecard" not in page.content
    assert b"Accepted by mail relay" not in page.content
    _bulk_post(client, event)
    assert not ScorecardAttempt.objects.exists()
    post_data = {"action": "send_current", "source_address": info.contact_email, "token": page.context["row"].token}
    _address_post(client, event, info, {**post_data, "confirm": ""})
    assert not ScorecardAttempt.objects.exists()
    _address_post(client, event, info, post_data)
    attempt = ScorecardAttempt.objects.get()
    assert attempt.address == info.contact_email
    assert attempt.status == ScorecardAttempt.Status.QUEUED


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        (
            Event.RosterState.SETUP,
            "Live scorecard mail requires a roster frozen at Start and no earlier scoring evidence for this team.",
        ),
        (
            Event.RosterState.LEGACY,
            "The school roster for earlier scores is unverified. Only saved school scorecards can be sent.",
        ),
    ],
)
def test_unproven_live_scores_cannot_be_sent_but_addresses_remain_editable(client, roster, state, reason):
    event, (info, _, _) = roster
    Event.objects.filter(pk=event.pk).update(roster_state=state)
    url = _team_url(event, info)
    page = client.get(url)
    assert reason.encode() in page.content
    assert b"Send to coach@example.edu" not in page.content
    assert b"Add Address" in page.content
    response = _address_post(
        client,
        event,
        info,
        {"action": "send", "source_address": info.contact_email, "token": page.context["row"].token},
    )
    assert reason.encode() in client.get(response.url).content
    _bulk_post(client, event, confirm_legacy="1")
    response = _address_post(
        client,
        event,
        info,
        {"action": "add", "address": "updated@example.edu", "token": page.context["row"].edit_token},
    )
    assert b"updated@example.edu" in client.get(response.url).content
    assert not ScorecardAttempt.objects.exists()


def test_unknown_attempt_needs_exact_audited_reconciliation(client, roster):
    event, (info, _, _) = roster
    _bulk_post(client, event)
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now())
    attempt = ScorecardAttempt.objects.get(address=info.contact_email)
    attempt.status = ScorecardAttempt.Status.UNKNOWN
    attempt.detail = "Relay outcome unknown <check records>"
    attempt.save(update_fields=["status", "detail"])
    url = _team_url(event, info)
    page = client.get(url)
    assert b"Record Not Accepted" in page.content
    assert b"Resend Captured Scorecard to coach@example.edu" not in page.content
    assert b"Send Current Scorecard to coach@example.edu" not in page.content
    assert b"Resend Captured Scorecard to alternate@example.edu" in page.content
    assert b"Relay outcome unknown &lt;check records&gt;" in page.content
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
    assert b"Confirmed not accepted" in client.get(url).content


def test_unranked_team_cannot_send_from_a_valid_address_review(client, roster):
    event, (info, _, _) = roster
    ScoringExclusion.objects.create(team=info.team)
    page = client.get(_team_url(event, info))
    assert b"This team is not ranked." in page.content
    overview = client.get(reverse("scoring:scorecard_delivery_status", args=[event.pk]))
    assert b"This team is not ranked." in overview.content
    assert b"Send to coach@example.edu" not in page.content
    _address_post(
        client,
        event,
        info,
        {"action": "send", "source_address": info.contact_email, "token": page.context["row"].token},
    )
    _bulk_post(client, event)
    assert not ScorecardAttempt.objects.filter(recipient__delivery__school_id=info.school_id).exists()


def test_rollout_switch_blocks_reviewed_posts_and_displays_settled_pause(client, roster, settings):
    event, (info, _, _) = roster
    team_url = _team_url(event, info)
    token = client.get(team_url).context["row"].token
    settings.SCORECARD_DELIVERY_ENABLED = False
    disabled_notice = b"Queuing new scorecards and resuming paused mail are disabled."
    queued_notice = b"Already queued mail may still be sent."
    page = client.get(team_url)
    assert disabled_notice in page.content
    assert queued_notice in page.content
    assert b"Send to coach@example.edu" not in page.content
    _address_post(client, event, info, {"action": "send", "source_address": info.contact_email, "token": token})
    _bulk_post(client, event)
    assert not ScorecardAttempt.objects.exists()

    settings.SCORECARD_DELIVERY_ENABLED = True
    _bulk_post(client, event)
    ScorecardDispatch.objects.filter(event=event).update(paused_at=timezone.now(), revision=1)
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.PAUSED)
    settings.SCORECARD_DELIVERY_ENABLED = False
    status = client.get(reverse("scoring:scorecard_delivery_status", args=[event.pk]))
    assert disabled_notice in status.content
    assert queued_notice in status.content
    assert b"Resume Delivery" not in status.content
    assert b"hx-trigger" not in status.content
    assert b"Cancel Paused Delivery to coach@example.edu" in client.get(team_url).content
    client.post(reverse("scoring:resume_scorecard_delivery"), {"event_id": event.pk, "revision": 1, "confirm": "1"})
    assert ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.PAUSED).count() == 3

    event.close()
    landing = client.get(reverse("scoring:email_scorecards"))
    assert disabled_notice in landing.content
    assert queued_notice in landing.content
    assert b"this closed event" not in landing.content


def test_paused_dispatch_keeps_polling_only_the_team_with_a_submission_in_progress(client, roster):
    event, (first, second, _) = roster
    _bulk_post(client, event)
    ScorecardDispatch.objects.filter(event=event).update(paused_at=timezone.now())
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.PAUSED)
    ScorecardAttempt.objects.filter(address=first.contact_email).update(status=ScorecardAttempt.Status.SENDING)

    overview_url = reverse("scoring:scorecard_delivery_status", args=[event.pk])
    overview = client.get(overview_url)
    assert f'hx-get="{overview_url}"'.encode() in overview.content
    assert b'hx-trigger="load delay:2s"' in overview.content
    assert b"Wait for in-progress submissions to settle before resuming." in overview.content
    assert b"Scorecard delivery in progress." not in overview.content

    first_url = _team_url(event, first, "scorecard_team_delivery_status")
    first_status = client.get(first_url)
    assert f'hx-get="{first_url}"'.encode() in first_status.content
    assert b'hx-trigger="load delay:2s"' in first_status.content
    assert b"Delivery in progress." in first_status.content
    assert b"Mail is paused." in first_status.content
    second_status = client.get(_team_url(event, second, "scorecard_team_delivery_status"))
    assert b"hx-trigger" not in second_status.content
    assert b"Delivery in progress." not in second_status.content


def test_settled_pause_requires_conflicting_address_cancellation_and_never_requeues_unknown(client, roster):
    event, (info, second, _) = roster
    _bulk_post(client, event)
    dispatch = ScorecardDispatch.objects.get(event=event)
    dispatch.paused_at = timezone.now()
    dispatch.revision = 1
    dispatch.save(update_fields=["paused_at", "revision"])
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.PAUSED)
    unknown = ScorecardAttempt.objects.get(address="coach@example.org")
    unknown.status = ScorecardAttempt.Status.UNKNOWN
    unknown.save(update_fields=["status"])
    status_url = reverse("scoring:scorecard_delivery_status", args=[event.pk])
    resume_url = reverse("scoring:resume_scorecard_delivery")
    resume_data = {"event_id": event.pk, "revision": 1, "confirm": "1"}
    status = client.get(status_url)
    assert b"Resume Delivery" in status.content
    assert b"hx-trigger" not in status.content
    assert b"Wait for in-progress submissions" not in status.content

    SchoolInfo.objects.filter(pk=info.pk).update(contact_email="changed@example.edu")
    SchoolInfo.objects.filter(pk=second.pk).update(contact_email=info.contact_email)
    client.post(resume_url, resume_data)
    assert not ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.QUEUED).exists()
    assert b"Cancel paused attempts with a school contact conflict" in client.get(status_url).content

    attempt = ScorecardAttempt.objects.get(address=info.contact_email)
    page = client.get(_team_url(event, info))
    assert b"Address conflicts with another school contact" in page.content
    assert b"Cancel Paused Delivery to coach@example.edu" in page.content
    cancel_data = {
        "token": page.context["row"].token,
        "action": "cancel_paused",
        "recipient_id": attempt.recipient_id,
        "attempt_id": attempt.pk,
    }
    _address_post(client, event, info, {**cancel_data, "attempt_id": unknown.pk})
    _address_post(client, event, info, {**cancel_data, "confirm": ""})
    attempt.refresh_from_db()
    assert attempt.status == ScorecardAttempt.Status.PAUSED
    _address_post(client, event, info, cancel_data)
    attempt.refresh_from_db()
    assert attempt.status == ScorecardAttempt.Status.CANCELED
    assert attempt.reconciled_at
    assert attempt.reconciled_by == attempt.requested_by
    assert b"Canceled while paused" in client.get(_team_url(event, info)).content

    client.post(resume_url, {**resume_data, "revision": 0})
    assert not ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.QUEUED).exists()
    client.post(resume_url, resume_data)
    unknown.refresh_from_db()
    assert unknown.status == ScorecardAttempt.Status.UNKNOWN
    resumed = ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.QUEUED).values_list("address", flat=True)
    assert list(resumed) == [info.secondary_email]


def test_event_with_only_earlier_receipts_keeps_its_link_and_cannot_be_deleted(client, roster):
    event, (info, _, _) = roster
    dispatch = ScorecardDispatch.objects.create(event=event, legacy=True)
    card = dispatch.deliveries.create(
        team=info.team, team_number=info.team.team_number, school=info.school, school_name=info.school.name
    )
    recipient = card.recipients.create(address=info.contact_email, address_key=info.contact_email)
    AuditLog.objects.create(
        action="legacy_scorecard_delivered",
        target_entity="scorecard_recipient",
        target_id=recipient.pk,
        admin_user="test operator",
        details={"event": event.pk},
    )
    event.team_assignments.all().delete()
    event.is_active = False
    event.save(update_fields=["is_active"])

    url = reverse("scoring:event_scorecard_delivery", args=[event.pk])
    assert url.encode() in client.get(reverse("scoring:email_scorecards")).content
    assert b"Delivered (earlier mail)" in client.get(url).content
    with pytest.raises(EventKeptError, match="earlier scorecard delivery receipts"):
        delete_event(event)


def test_landing_links_canceled_event_with_attempts(client, roster):
    event, (info, _, _) = roster
    _bulk_post(client, event)
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now())
    ServiceScore.objects.all().delete()
    cancel_event(event, "gold")
    unused = Event.objects.create(
        season=event.season, name="Unplayed Event", event_type=event.event_type, date=date(2026, 1, 17)
    )
    history_url = reverse("scoring:event_scorecard_delivery", args=[event.pk])
    landing = client.get(reverse("scoring:email_scorecards"))
    assert history_url.encode() in landing.content
    assert reverse("scoring:event_scorecard_delivery", args=[unused.pk]).encode() not in landing.content
    history = client.get(history_url)
    assert _team_url(event, info).encode() in history.content
    assert b"Accepted by mail relay" in history.content


def test_resend_refuses_transferred_address_but_keeps_the_right_addresses_card(client, roster):
    event, (first, second, _) = roster
    url = _team_url(event, first)
    _bulk_post(client, event)
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now())
    old = ScorecardAttempt.objects.get(address=first.contact_email)
    secondary = ScorecardAttempt.objects.get(address=first.secondary_email)
    SchoolInfo.objects.filter(pk=first.pk).update(contact_email="coach-change@example.edu")
    SchoolInfo.objects.filter(pk=second.pk).update(contact_email=first.contact_email)

    page = client.get(url)
    assert b"Address conflicts with another school contact. Excluded from new delivery." in page.content
    assert b"Resend Captured Scorecard to coach@example.edu" not in page.content
    assert b"Resend Captured Scorecard to alternate@example.edu" in page.content
    data = {"token": page.context["row"].token, "action": "resend"}
    _address_post(client, event, first, {**data, "recipient_id": old.recipient_id, "attempt_id": old.pk})
    _address_post(client, event, first, {**data, "recipient_id": secondary.recipient_id, "attempt_id": secondary.pk})
    resent = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert (resent.address, resent.payload_id) == (first.secondary_email, secondary.payload_id)


@pytest.mark.parametrize("action", ["bulk", "add"])
def test_stale_team_submission_after_close_returns_to_event_without_sending(client, roster, action):
    event, (old, _, _) = roster
    _bulk_post(client, event)
    page = client.get(_team_url(event, old))
    event.close()
    count = ScorecardAttempt.objects.count()
    if action == "bulk":
        response = client.post(
            reverse("scoring:queue_team_scorecard_delivery", args=[old.team.team_number]),
            {
                "event_id": event.pk,
                "school_id": old.school_id,
                "roster_token": page.context["overview"].roster_token,
                "confirm": "1",
            },
        )
    else:
        response = _address_post(
            client, event, old, {"token": page.context["row"].edit_token, "action": "add", "address": "new@example.edu"}
        )
    assert response.url == reverse("scoring:event_scorecard_delivery", args=[event.pk])
    follow = client.get(response.url)
    assert follow.status_code == 200
    assert b"Reopen the team from Scorecard Delivery" in follow.content
    assert ScorecardAttempt.objects.count() == count


def test_archived_team_link_and_poll_never_expose_the_next_events_school(client, roster):
    event, (info, _, _) = roster
    _bulk_post(client, event)
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now())
    attempt = ScorecardAttempt.objects.get(address=info.contact_email)
    old_url, old_poll = _team_url(event, info), _team_url(event, info, "scorecard_team_delivery_status")
    stale = client.get(old_url).context["row"].token
    event.close()
    Event.objects.create(
        season=event.season, name="Next event", event_type=event.event_type, date=date(2026, 2, 5), is_active=True
    )
    set_team_school(info.team, "Replacement School", contact_email="replacement@example.edu")
    history = client.get(old_url)
    assert b"coach@example.edu" in history.content
    assert b"replacement@example.edu" not in history.content
    assert b"Add Address" not in history.content
    poll = client.get(old_poll)
    assert b"coach@example.edu" in poll.content
    assert b"replacement@example.edu" not in poll.content
    assert b"Add Address" not in poll.content
    _address_post(
        client,
        event,
        info,
        {
            "token": stale,
            "action": "send_current",
            "recipient_id": attempt.recipient_id,
            "attempt_id": attempt.pk,
        },
    )
    assert ScorecardAttempt.objects.count() == 3


def test_status_and_mutations_require_gold(client, roster):
    event, (info, _, _) = roster
    client.force_login(role_user("red_team"))
    assert client.get(_team_url(event, info)).status_code == 403
    assert client.get(_team_url(event, info, "scorecard_team_delivery_status")).status_code == 403
    assert _address_post(client, event, info, {"action": "add", "address": "invalid@example.edu"}).status_code == 403


def test_scorecard_pdf_blocks_file_urls_without_logging_them(caplog):
    url = "file:///unused-private-fixture.png"
    with pytest.raises(ValueError, match="External resources are disabled") as error:
        render_pdf(f'<p>Example</p><img src="{url}">')
    assert url not in str(error.value)
    assert url not in caplog.text
