"""Gold scorecard delivery views enqueue work and expose event-scoped history without sending mail."""

import re
from datetime import date
from decimal import Decimal
from html import unescape

import pytest
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from registration.models import Event, Season
from registration.services import EventKeptError, cancel_event, delete_event, set_team_school
from registration.tests.shown import legacy_bulk_receipt

from core.models import AuditLog, QueuedTask
from core.queued_tasks import SendScorecardTeam
from core.tests.roles import role_user
from scoring.calculator import compute_standings, get_standing
from scoring.models import ScorecardAttempt, ScorecardDispatch, ScoringExclusion, ScoringTemplate, ServiceScore
from scoring.scorecard import build_scorecard_context
from scoring.scorecard_pdf import render_pdf
from scoring.snapshot import serialize_scorecard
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


def _event_url(event):
    return reverse("scoring:event_scorecard_delivery", args=[event.pk])


def _team_url(event, info):
    return reverse("scoring:event_team_scorecard_delivery", args=[event.pk, info.team.team_number, info.school_id])


def _team_fragment(info):
    return f"team-{info.team.team_number}-school-{info.school_id}"


def _team_row(content, info):
    fragment = _team_fragment(info)
    (row,) = re.findall(rb'<tr\b[^>]*\bid="' + fragment.encode() + rb'"[^>]*>.*?</tr>', content, re.DOTALL)
    return row


def _visible_school_header(row):
    header = row.split(b"</th>", 1)[0]
    return re.sub(rb"<details\b[^>]*>.*?</details>", b"", header, flags=re.DOTALL)


def _hidden_fields(markup):
    return {
        name.decode(): unescape(value.decode())
        for name, value in re.findall(rb'<input\s+type="hidden"\s+name="([^"]+)"\s+value="([^"]*)"', markup)
    }


def _action_fields(row, action, *, label=None):
    matching = [
        form
        for form in re.findall(rb"<form\b.*?</form>", row, re.DOTALL)
        if re.search(rb'name="action"\s+value="' + action.encode() + rb'"', form) and (label is None or label in form)
    ]
    assert len(matching) == 1, f"Expected one {action} form, found {len(matching)}"
    return {**_hidden_fields(matching[0]), "action": action}


def _bulk_fields(content, *, queue_url=None):
    (form,) = re.findall(rb'<form\b[^>]*\bid="scorecard-dispatch-form"[^>]*>.*?</form>', content, re.DOTALL)
    fields = _hidden_fields(form)
    assert "confirm" not in fields
    queue_url = queue_url or reverse("scoring:queue_scorecard_delivery")
    (button,) = re.findall(rb'<button\b[^>]*\bformaction="' + re.escape(queue_url.encode()) + rb'"[^>]*>', content)
    attrs = dict(re.findall(rb'\s([\w:-]+)="([^"]*)"', button))
    assert attrs[b"type"] == b"submit" and attrs[b"form"] == b"scorecard-dispatch-form"
    assert attrs[b"name"] == b"confirm" and attrs[b"value"] == b"1"
    return {**fields, attrs[b"name"].decode(): attrs[b"value"].decode()}


def _address_post(client, event, info, data):
    return client.post(
        reverse("scoring:scorecard_delivery_action", args=[info.team.team_number]),
        {"event_id": event.pk, "school_id": info.school_id, "confirm": "1", **data},
    )


def _bulk_post(client, event, *, reviewed=None, **data):
    fields = _bulk_fields(client.get(_event_url(event)).content) if reviewed is None else reviewed
    assert {"event_id", "roster_token", "confirm"} <= fields.keys()
    return client.post(reverse("scoring:queue_scorecard_delivery"), {**fields, **data})


@pytest.mark.parametrize("roster_state", [Event.RosterState.FROZEN, Event.RosterState.LEGACY])
def test_bulk_queues_only_school_contacts_and_captures_school_content(
    client, roster, mailoutbox, settings, roster_state
):
    event, (first, _, _) = roster
    Event.objects.filter(pk=event.pk).update(roster_state=roster_state)
    settings.ORG_SHORT_NAME = "Example"
    ServiceScore.objects.filter(team=first.team).update(sla_violations=Decimal("-10.00"))
    reviewed = _bulk_fields(client.get(_event_url(event)).content)
    response = _bulk_post(client, event, reviewed=reviewed, custom_message="Review <this> together.")
    assert response.url == _event_url(event)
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
    _bulk_post(client, event, reviewed=reviewed)
    assert ScorecardAttempt.objects.count() == 3


def test_school_without_addresses_can_add_one_without_sending_or_editing_school_contacts(client, roster):
    event, (_, _, info) = roster
    row = _team_row(client.get(_event_url(event)).content, info)
    assert b"No contact addresses." in row
    response = _address_post(client, event, info, {**_action_fields(row, "add"), "address": "new@example.edu"})
    assert response.url == f"{_event_url(event)}#{_team_fragment(info)}"
    assert b"Send to new@example.edu" in _team_row(client.get(response.url).content, info)
    assert not ScorecardAttempt.objects.exists()
    info.refresh_from_db()
    assert info.contact_email == ""
    _bulk_post(client, event)
    assert not ScorecardAttempt.objects.filter(address="new@example.edu").exists()


def test_reload_after_contact_correction_offers_new_default_not_the_unedited_old_one(client, roster):
    event, (info, _, _) = roster
    url = _event_url(event)
    row = _team_row(client.get(url).content, info)
    _address_post(client, event, info, {**_action_fields(row, "add"), "address": "entered@example.edu"})
    before = _team_row(client.get(url).content, info)
    reviewed = _action_fields(before, "send", label=b"Send to alternate@example.edu")
    SchoolInfo.objects.filter(pk=info.pk).update(secondary_email="corrected@example.edu")

    _address_post(client, event, info, reviewed)
    assert not ScorecardAttempt.objects.exists()
    after = _team_row(client.get(url).content, info)
    assert b"Send to entered@example.edu" in after
    assert b"Send to corrected@example.edu" in after
    assert b"Send to alternate@example.edu" not in after
    _bulk_post(client, event)
    assert set(
        ScorecardAttempt.objects.filter(recipient__delivery__school_id=info.school_id).values_list("address", flat=True)
    ) == {info.contact_email, "corrected@example.edu"}


def test_legacy_bulk_receipt_is_not_address_evidence(client, roster):
    event, (info, other, _) = roster
    legacy_bulk_receipt(event, 2, 0, "old-receipt")
    row = _team_row(client.get(_event_url(event)).content, info)
    assert b"No delivery record" in row
    assert b"Send Current Scorecard to coach@example.edu" in row
    assert b"Resend Captured Scorecard" not in row
    assert b"Accepted by mail relay" not in row
    post_data = _action_fields(row, "send_current", label=b"Send Current Scorecard to coach@example.edu")
    _address_post(client, event, info, {**post_data, "confirm": ""})
    assert not ScorecardAttempt.objects.exists()
    _address_post(client, event, info, post_data)
    attempt = ScorecardAttempt.objects.get()
    assert attempt.address == info.contact_email
    assert attempt.status == ScorecardAttempt.Status.QUEUED

    ScorecardAttempt.objects.filter(pk=attempt.pk).update(
        status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now()
    )
    _bulk_post(client, event)
    queued = ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.QUEUED).values_list("address", flat=True)
    assert set(queued) == {info.secondary_email, other.contact_email}
    assert ScorecardAttempt.objects.filter(address=info.contact_email).count() == 1


def test_school_rows_show_live_links_then_saved_result_and_omitted_school_refusal(client, roster):
    event, (first, second, _) = roster
    url = _event_url(event)
    first_link, second_link = (
        f'href="{reverse("leaderboard_scorecard", args=[info.team.team_number])}"'.encode() for info in (first, second)
    )
    page = client.get(url).content
    first_header = _visible_school_header(_team_row(page, first))
    second_header = _visible_school_header(_team_row(page, second))
    assert first_link in first_header and first_link not in second_header
    assert second_link in second_header and second_link not in first_header

    standings = compute_standings()
    standing = get_standing(first.team.team_number, standings)
    event.results.create(
        school_id=first.school_id,
        team_number=first.team.team_number,
        rank=standing.rank,
        total_score=standing.total_score,
        scorecard=serialize_scorecard(build_scorecard_context(standing, standings)),
    )
    ServiceScore.objects.filter(team=first.team).update(service_points=Decimal("925"))
    page = client.get(url).content
    saved = _team_row(page, first)
    omitted = _team_row(page, second)
    assert b"Current card: saved result" in _visible_school_header(saved)
    assert b"This school has no recorded final scorecard." in _visible_school_header(omitted)
    assert first_link not in saved and second_link not in omitted
    assert b"Send to coach@example.org" not in omitted

    _bulk_post(client, event, reviewed=_bulk_fields(page))
    attempts = ScorecardAttempt.objects.select_related("payload")
    assert {attempt.address for attempt in attempts} == {first.contact_email, first.secondary_email}
    assert all(f"Total Score: {standing.total_score:.2f}" in attempt.payload.text_body for attempt in attempts)


def test_setup_live_scores_cannot_be_sent_but_addresses_remain_editable(client, roster):
    event, (info, _, _) = roster
    url = _event_url(event)
    before = client.get(url).content
    send = _action_fields(_team_row(before, info), "send", label=b"Send to coach@example.edu")
    bulk = _bulk_fields(before)
    Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.SETUP)
    page = client.get(url).content
    row = _team_row(page, info)
    assert b"Live scorecard mail is not available before Start." in _visible_school_header(row)
    assert b"Send Current Scorecard" not in row
    assert b"Send to coach@example.edu" not in row
    assert b"Add Address" in row
    response = _address_post(client, event, info, send)
    assert response.url == f"{url}#{_team_fragment(info)}"
    assert any("changed. Reload the page and try again." in str(m) for m in get_messages(response.wsgi_request))
    _bulk_post(client, event, reviewed=bulk)
    response = _address_post(client, event, info, {**_action_fields(row, "add"), "address": "updated@example.edu"})
    assert b"updated@example.edu" in _team_row(client.get(response.url).content, info)
    assert not ScorecardAttempt.objects.exists()


def test_legacy_event_shows_existing_delivery_outcomes_alongside_the_current_action(client, roster):
    event, (first, second, _) = roster
    _bulk_post(client, event)
    ScorecardAttempt.objects.filter(address=first.contact_email).update(
        status=ScorecardAttempt.Status.UNKNOWN,
        reconciliation=ScorecardAttempt.Reconciliation.ACCEPTED,
        reconciled_by="test operator",
        reconciled_at=timezone.now(),
    )
    ScorecardAttempt.objects.filter(address=second.contact_email).update(
        status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now()
    )
    ScorecardAttempt.objects.filter(address=first.secondary_email).update(
        status=ScorecardAttempt.Status.FAILED, finished_at=timezone.now()
    )
    Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.LEGACY)

    page = client.get(_event_url(event)).content
    assert b"Captured scorecard on file" in _visible_school_header(_team_row(page, second))
    assert b"Send Current Scorecard to coach@example.org" in _team_row(page, second)
    assert b"Confirmed accepted" in _team_row(page, first)
    assert b"Not accepted by mail relay" in _team_row(page, first)
    assert b"Accepted by mail relay" in _team_row(page, second)


def test_unknown_attempt_needs_exact_audited_reconciliation(client, roster):
    event, (info, _, _) = roster
    _bulk_post(client, event)
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now())
    attempt = ScorecardAttempt.objects.get(address=info.contact_email)
    attempt.status = ScorecardAttempt.Status.UNKNOWN
    attempt.detail = "Relay outcome unknown <check records>"
    attempt.save(update_fields=["status", "detail"])
    url = _event_url(event)
    row = _team_row(client.get(url).content, info)
    assert b"Needs reconciliation" in row
    assert b"Record Not Accepted" in row
    assert b"Resend Captured Scorecard to coach@example.edu" not in row
    assert b"Send Current Scorecard to coach@example.edu" not in row
    assert b"Resend Captured Scorecard to alternate@example.edu" in row
    assert b"Relay outcome unknown &lt;check records&gt;" in row
    data = _action_fields(row, "reconcile_failed")
    _address_post(client, event, info, {**data, "attempt_id": attempt.pk + 1})
    attempt.refresh_from_db()
    assert not attempt.reconciled_at
    _address_post(client, event, info, data)
    attempt.refresh_from_db()
    assert attempt.reconciliation == ScorecardAttempt.Reconciliation.FAILED
    assert attempt.reconciled_at is not None
    assert attempt.reconciled_by == attempt.requested_by
    assert ScorecardAttempt.objects.count() == 3
    assert b"Confirmed not accepted" in _team_row(client.get(url).content, info)


@pytest.mark.parametrize("action", ["send", "send_current"])
def test_unranked_team_cannot_send_after_preview(client, roster, action):
    event, (info, _, _) = roster
    if action == "send_current":
        legacy_bulk_receipt(event, 1, 0, "old-receipt")
    url = _event_url(event)
    before = _team_row(client.get(url).content, info)
    label = b"Send Current Scorecard" if action == "send_current" else b"Send"
    label += b" to coach@example.edu"
    reviewed = _action_fields(before, action, label=label)
    ScoringExclusion.objects.create(team=info.team)
    row = _team_row(client.get(url).content, info)
    assert b"This team is not ranked." in row
    assert label not in row
    _address_post(client, event, info, reviewed)
    if action == "send":
        _bulk_post(client, event)
    assert not ScorecardAttempt.objects.filter(recipient__delivery__school_id=info.school_id).exists()


def test_repeated_delivery_page_and_status_gets_do_not_queue_or_resume_mail(client, roster):
    event, _ = roster
    landing_url = reverse("scoring:email_scorecards")
    event_url = _event_url(event)
    status_url = reverse("scoring:scorecard_delivery_status", args=[event.pk])
    reviewed = _bulk_fields(client.get(event_url).content)
    tasks = QueuedTask.objects.filter(task_type=SendScorecardTeam.task_type)

    for _ in range(2):
        assert client.get(landing_url).status_code == 200
        assert client.get(event_url, reviewed).status_code == 200
        assert client.get(status_url).status_code == 200
    assert not ScorecardAttempt.objects.exists()
    assert not tasks.exists()

    _bulk_post(client, event, reviewed=reviewed)
    task_count = tasks.count()
    assert task_count > 0
    ScorecardDispatch.objects.filter(event=event).update(paused_at=timezone.now(), revision=1)
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.PAUSED)
    original = dict(ScorecardAttempt.objects.values_list("pk", "task_id"))

    for _ in range(2):
        assert client.get(landing_url).status_code == 200
        assert client.get(event_url).status_code == 200
        assert b"Resume Delivery" in client.get(status_url).content
    paused = ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.PAUSED)
    assert dict(paused.values_list("pk", "task_id")) == original
    assert ScorecardAttempt.objects.count() == len(original)
    assert tasks.count() == task_count


def test_paused_dispatch_polls_overview_and_marks_only_sending_team_in_progress(client, roster):
    event, (first, second, _) = roster
    _bulk_post(client, event)
    ScorecardDispatch.objects.filter(event=event).update(paused_at=timezone.now())
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.PAUSED)
    ScorecardAttempt.objects.filter(address=first.contact_email).update(status=ScorecardAttempt.Status.SENDING)

    overview_url = reverse("scoring:scorecard_delivery_status", args=[event.pk])
    overview = client.get(overview_url)
    assert f'hx-get="{overview_url}"'.encode() in overview.content
    assert b'hx-trigger="every 2s"' in overview.content
    assert b"Wait for in-progress submissions to settle before resuming." in overview.content
    assert b"Delivery in progress" in _team_row(overview.content, first)
    assert b"Delivery in progress" not in _team_row(overview.content, second)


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
    row = _team_row(client.get(_event_url(event)).content, info)
    assert b"Address conflict" in row
    assert b"Cancel Paused Delivery to coach@example.edu" in row
    cancel_data = _action_fields(row, "cancel_paused", label=b"Cancel Paused Delivery to coach@example.edu")
    _address_post(client, event, info, {**cancel_data, "attempt_id": unknown.pk})
    _address_post(client, event, info, {**cancel_data, "confirm": ""})
    attempt.refresh_from_db()
    assert attempt.status == ScorecardAttempt.Status.PAUSED
    _address_post(client, event, info, cancel_data)
    attempt.refresh_from_db()
    assert attempt.status == ScorecardAttempt.Status.CANCELED
    assert attempt.reconciled_at
    assert attempt.reconciled_by == attempt.requested_by
    assert b"Canceled while paused" in _team_row(client.get(_event_url(event)).content, info)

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

    url = _event_url(event)
    assert url.encode() in client.get(reverse("scoring:email_scorecards")).content
    assert b"Delivered (earlier mail)" in _team_row(client.get(url).content, info)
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
    history_url = _event_url(event)
    landing = client.get(reverse("scoring:email_scorecards"))
    assert history_url.encode() in landing.content
    assert _event_url(unused).encode() not in landing.content
    assert b"Accepted by mail relay" in _team_row(client.get(history_url).content, info)


def test_resend_refuses_transferred_address_but_keeps_the_right_addresses_card(client, roster):
    event, (first, second, _) = roster
    _bulk_post(client, event)
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now())
    before = _team_row(client.get(_event_url(event)).content, first)
    reviewed = _action_fields(before, "resend", label=b"Resend Captured Scorecard to coach@example.edu")
    secondary = ScorecardAttempt.objects.get(address=first.secondary_email)
    SchoolInfo.objects.filter(pk=first.pk).update(contact_email="coach-change@example.edu")
    SchoolInfo.objects.filter(pk=second.pk).update(contact_email=first.contact_email)

    row = _team_row(client.get(_event_url(event)).content, first)
    assert b"Address conflict" in row
    assert b"Resend Captured Scorecard to coach@example.edu" not in row
    assert b"Resend Captured Scorecard to alternate@example.edu" in row
    _address_post(client, event, first, reviewed)
    still_valid = _action_fields(row, "resend", label=b"Resend Captured Scorecard to alternate@example.edu")
    _address_post(client, event, first, {**still_valid, "confirm": ""})
    assert not ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.QUEUED).exists()
    _address_post(client, event, first, still_valid)
    resent = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert (resent.address, resent.payload_id) == (first.secondary_email, secondary.payload_id)


@pytest.mark.parametrize(("action", "has_delivery_record"), [("bulk", False), ("add", True)])
def test_stale_team_post_after_close_returns_to_event_without_sending(client, roster, action, has_delivery_record):
    event, (old, _, _) = roster
    url = _event_url(event)
    content = client.get(url).content
    row = _team_row(content, old)
    if has_delivery_record:
        _address_post(client, event, old, {**_action_fields(row, "add"), "address": "manual@example.edu"})
        row = _team_row(client.get(url).content, old)
    if action == "bulk":
        queue_url = reverse("scoring:queue_team_scorecard_delivery", args=[old.team.team_number, old.school_id])
        reviewed = _bulk_fields(content, queue_url=queue_url)
    else:
        reviewed = _action_fields(row, "add")
    event.close()
    if action == "bulk":
        response = client.post(queue_url, reviewed)
    else:
        response = _address_post(client, event, old, {**reviewed, "address": "new@example.edu"})
    assert response.url == (f"{url}#{_team_fragment(old)}" if has_delivery_record else url)
    follow = client.get(response.url)
    assert follow.status_code == 200
    assert b"changed. Reload the page and try again." in follow.content
    if has_delivery_record:
        assert b"manual@example.edu" in _team_row(follow.content, old)
        assert b"new@example.edu" not in _team_row(follow.content, old)
    else:
        assert client.get(_team_url(event, old)).status_code == 404
    assert not ScorecardAttempt.objects.exists()


def test_archived_team_link_never_exposes_the_next_events_school(client, roster):
    event, (info, _, _) = roster
    _bulk_post(client, event)
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now())
    url = _event_url(event)
    before = _team_row(client.get(url).content, info)
    reviewed = _action_fields(before, "send_current", label=b"Send Current Scorecard to coach@example.edu")
    event.close()
    next_event = Event.objects.create(
        season=event.season, name="Next event", event_type=event.event_type, date=date(2026, 2, 5), is_active=True
    )
    replacement = set_team_school(info.team, "Replacement School", contact_email="replacement@example.edu")
    response = client.get(_team_url(event, info))
    assert response.url == f"{url}#{_team_fragment(info)}"
    history = client.get(response.url).content
    row = _team_row(history, info)
    assert b"coach@example.edu" in row
    assert b"Accepted by mail relay" in row
    assert b"replacement@example.edu" not in history
    assert b"Add Address" not in row
    assert b"Event closed" in history
    assert b"Send Current Scorecard to coach@example.edu" not in row
    assert reverse("leaderboard_scorecard", args=[info.team.team_number]).encode() not in row
    assert b"Captured scorecard on file" not in row
    assert client.get(_team_url(event, replacement)).status_code == 404
    assert client.get(_team_url(next_event, info)).status_code == 404
    current = client.get(reverse("scoring:email_scorecard", args=[info.team.team_number]))
    assert current.url == f"{_event_url(next_event)}#{_team_fragment(replacement)}"
    refused = _address_post(client, event, info, reviewed)
    assert refused.url == f"{url}#{_team_fragment(info)}"
    assert ScorecardAttempt.objects.count() == 3


def test_status_and_mutations_require_gold(client, roster):
    event, (info, _, _) = roster
    client.force_login(role_user("red_team"))
    assert client.get(_team_url(event, info)).status_code == 403
    assert client.get(reverse("scoring:email_scorecard", args=[info.team.team_number])).status_code == 403
    assert client.get(reverse("scoring:scorecard_delivery_status", args=[event.pk])).status_code == 403
    team_queue = reverse("scoring:queue_team_scorecard_delivery", args=[info.team.team_number, info.school_id])
    assert client.post(team_queue).status_code == 403
    assert _address_post(client, event, info, {"action": "add", "address": "invalid@example.edu"}).status_code == 403
    resume_url = reverse("scoring:resume_scorecard_delivery")
    assert client.post(resume_url, {"event_id": event.pk, "revision": 1, "confirm": "1"}).status_code == 403


def test_legacy_current_delivery_requires_gold_and_csrf(client, roster):
    event, (info, _, _) = roster
    Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.LEGACY)
    legacy_bulk_receipt(event, 1, 0, "old-receipt")
    row = _team_row(client.get(_event_url(event)).content, info)
    reviewed = _action_fields(row, "send_current", label=b"Send Current Scorecard to coach@example.edu")

    client.force_login(role_user("red_team"))
    assert _address_post(client, event, info, reviewed).status_code == 403

    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(role_user("gold_team", username="csrf-gold"))
    response = csrf_client.get(_event_url(event))
    authorized = _action_fields(
        _team_row(response.content, info), "send_current", label=b"Send Current Scorecard to coach@example.edu"
    )
    csrf_token = authorized.pop("csrfmiddlewaretoken")
    assert _address_post(csrf_client, event, info, authorized).status_code == 403
    assert not ScorecardAttempt.objects.exists()
    assert _address_post(csrf_client, event, info, {**authorized, "csrfmiddlewaretoken": csrf_token}).status_code == 302
    assert ScorecardAttempt.objects.get().address == info.contact_email


def test_live_team_entries_go_straight_to_the_exact_overview_row(client, roster):
    event, (info, other, _) = roster
    destination = f"{_event_url(event)}#{_team_fragment(info)}"
    for url in (reverse("scoring:email_scorecard", args=[info.team.team_number]), _team_url(event, info)):
        response = client.get(url)
        assert response.status_code == 302
        assert response.url == destination
    assert b"coach@example.edu" in _team_row(client.get(destination).content, info)
    wrong_school = reverse(
        "scoring:event_team_scorecard_delivery", args=[event.pk, info.team.team_number, other.school_id]
    )
    assert client.get(wrong_school).status_code == 404


def test_team_bulk_does_not_queue_another_school_or_become_event_bulk(client, roster):
    event, (info, other, _) = roster
    legacy_bulk_receipt(event, 2, 0, "old-receipt")
    url = reverse("scoring:queue_team_scorecard_delivery", args=[info.team.team_number, info.school_id])
    fields = _bulk_fields(client.get(_event_url(event)).content, queue_url=url)
    wrong_school = reverse("scoring:queue_team_scorecard_delivery", args=[info.team.team_number, other.school_id])
    assert client.post(wrong_school, fields).url == _event_url(event)
    assert client.post(_event_url(event), fields).status_code == 405
    event_queue = reverse("scoring:queue_scorecard_delivery")
    assert client.post(event_queue, {**fields, "school_id": info.school_id}).status_code == 400
    assert not ScorecardAttempt.objects.exists()

    without_submitter = {name: value for name, value in fields.items() if name != "confirm"}
    assert client.post(url, without_submitter).status_code == 400
    assert not ScorecardAttempt.objects.exists()

    queued = client.post(url, fields)
    assert queued.url == f"{_event_url(event)}#{_team_fragment(info)}"
    assert set(ScorecardAttempt.objects.values_list("address", flat=True)) == {info.contact_email, info.secondary_email}


def test_scorecard_pdf_blocks_file_urls_without_logging_them(caplog):
    url = "file:///unused-private-fixture.png"
    with pytest.raises(ValueError, match="External resources are disabled") as error:
        render_pdf(f'<p>Example</p><img src="{url}">')
    assert url not in str(error.value)
    assert url not in caplog.text
