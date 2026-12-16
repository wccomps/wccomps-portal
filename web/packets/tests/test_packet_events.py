"""A team sees only the open event's packets; sending stamps the packet with the open event."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from smtplib import SMTPDataError
from threading import Barrier
from threading import Event as ThreadEvent
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import DatabaseError, connection, transaction
from django.test import Client
from django.urls import reverse
from registration.locks import SCHOOL_LIST_LOCK_ID
from registration.models import Event, School
from registration.services import set_team_school

from packets.models import Packet, PacketDistribution
from packets.services import NO_EVENT_OPEN, NO_OPEN_EVENT, PacketDistributionService, packet_resend_token
from team.models import SchoolInfo, Team

pytestmark = pytest.mark.django_db


def _packet(event, title="Rules", status="completed"):
    return Packet.objects.create(
        event=event,
        title=title,
        file_data=b"%PDF",
        filename="rules.pdf",
        mime_type="application/pdf",
        file_size=4,
        status=status,
        uploaded_by="gold",
    )


@pytest.fixture
def team_1(db):
    from team.models import Team

    return Team.objects.get_or_create(team_number=1, defaults={"team_name": "Team 01", "is_active": True})[0]


def test_team_sees_only_the_open_events_packets(blue_team_user, team_1, current_event):
    earlier = Event.objects.create(
        season=current_event.season, name="Earlier", event_type="invitational", date=date(2026, 9, 1)
    )
    PacketDistribution.objects.create(packet=_packet(earlier, "Old"), team=team_1)
    PacketDistribution.objects.create(packet=_packet(current_event, "Current"), team=team_1)
    client = Client()
    client.force_login(blue_team_user)

    content = client.get(reverse("team_packet")).content.decode()

    assert "Current" in content
    assert "Old" not in content


def test_an_earlier_events_packet_cannot_be_downloaded(blue_team_user, team_1, current_event):
    earlier = Event.objects.create(
        season=current_event.season, name="Earlier", event_type="invitational", date=date(2026, 9, 1)
    )
    packet = _packet(earlier)
    PacketDistribution.objects.create(packet=packet, team=team_1)
    client = Client()
    client.force_login(blue_team_user)

    assert client.get(reverse("download_packet", args=[packet.id])).status_code == 404


def test_no_open_event_means_no_packets(blue_team_user, team_1):
    packet = _packet(None)
    PacketDistribution.objects.create(packet=packet, team=team_1)
    client = Client()
    client.force_login(blue_team_user)

    assert client.get(reverse("download_packet", args=[packet.id])).status_code == 404


def test_sending_stamps_the_open_event(current_event, team_1):
    packet = _packet(None, status="draft")
    packet.send_via_email = False
    packet.save(update_fields=["send_via_email"])
    SchoolInfo.objects.create(team=team_1, school=School.for_name("School 1"), contact_email="a@example.edu")

    lines = list(PacketDistributionService().stream_distribute_packet(packet))

    packet.refresh_from_db()
    assert packet.event == current_event
    assert json.loads(lines[-1])["success"]


@pytest.mark.parametrize("send_via_email", [False, True])
def test_a_release_needs_at_least_one_active_school(current_event, team_1, send_via_email):
    packet = _packet(None, status="draft")
    packet.send_via_email = send_via_email
    packet.save(update_fields=["send_via_email"])
    inactive = Team.objects.create(team_number=2, team_name="Team 2", is_active=False)
    SchoolInfo.objects.create(team=inactive, school=School.for_name("School 2"), contact_email="b@example.edu")

    result = json.loads(list(PacketDistributionService().stream_distribute_packet(packet))[-1])

    assert not result["success"] and "No active teams on the school list" in result["message"]
    packet.refresh_from_db()
    assert (packet.status, packet.event_id, packet.actual_distribution_time) == ("draft", None, None)
    assert not packet.distributions.exists()
    assert not mail.outbox


def test_sending_with_no_open_event_is_refused():
    packet = _packet(None, status="draft")

    lines = list(PacketDistributionService().stream_distribute_packet(packet))

    result = json.loads(lines[-1])
    assert result == {"done": True, "success": False, "message": NO_OPEN_EVENT}
    assert result["message"].endswith("Then release the packet.")
    packet.refresh_from_db()
    assert packet.status == "draft"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("missing_address", [False, True])
def test_release_keeps_its_state_regardless_of_email_outcomes(gold_team_user, current_event, missing_address):
    packet = _packet(None, status="draft")
    unselected = _packet(None, "Unselected", status="draft")
    for number in (1, 2):
        team = Team.objects.create(team_number=number, team_name=f"Team {number}", is_active=True)
        SchoolInfo.objects.create(
            team=team,
            school=School.for_name(f"School {number}"),
            contact_email="" if missing_address and number == 2 else f"team{number}@example.edu",
            password="pw",
        )
    client = Client()
    client.force_login(gold_team_user)

    with patch("packets.services.enable_team_account"):
        response = client.post(reverse("packet_action", args=[packet.pk]), {"action": "distribute"})
        result = json.loads(list(response.streaming_content)[-1])

    assert result["done"] and result["success"] is not missing_address
    packet.refresh_from_db()
    unselected.refresh_from_db()
    assert packet.event == current_event
    assert packet.actual_distribution_time is not None
    assert packet.get_status_display() == "Released"
    assert unselected.status == "draft"
    first, second = packet.distributions.all()
    assert (first.team.team_number, first.email_status) == (1, "sent")
    assert second.team.team_number == 2
    if missing_address:
        assert second.email_status == "failed"
        assert second.email_error_message == "No email address for team 2"
    else:
        assert second.email_status == "sent"
    expected = [["team1@example.edu"]] if missing_address else [["team1@example.edu"], ["team2@example.edu"]]
    assert sorted(message.to for message in mail.outbox) == expected


def test_resending_an_earlier_events_packet_is_refused(current_event, team_1):
    earlier = Event.objects.create(
        season=current_event.season, name="Earlier", event_type="invitational", date=date(2026, 9, 1)
    )
    packet = _packet(earlier)
    PacketDistribution.objects.create(packet=packet, team=team_1, email_status="failed")

    result = json.loads(list(PacketDistributionService().stream_complete_distribution(packet))[-1])

    assert result["success"] is False
    assert "earlier event" in result["message"]
    assert PacketDistribution.objects.get(packet=packet).email_status == "failed"


def test_resending_to_one_team_for_an_earlier_event_is_refused(gold_team_user, current_event, team_1):
    earlier = Event.objects.create(
        season=current_event.season, name="Earlier", event_type="invitational", date=date(2026, 9, 1)
    )
    packet = _packet(earlier)
    PacketDistribution.objects.create(packet=packet, team=team_1, email_status="failed")
    client = Client()
    client.force_login(gold_team_user)

    SchoolInfo.objects.create(team=team_1, school=School.for_name("Current"), contact_email="new@example.edu")
    page = client.get(reverse("packet_detail", args=[packet.pk])).content.decode()
    assert "earlier event" in page
    assert 'data-action="complete_distribution"' not in page
    assert 'name="review_token"' not in page

    response = client.post(
        reverse("packet_resend_team", args=[packet.id, team_1.id]),
        {
            "primary_email": "a@example.edu",
            "review_token": "stale-token",
        },
    )

    assert any("earlier event" in str(message) for message in response.wsgi_request._messages)
    assert PacketDistribution.objects.get(packet=packet).email_status == "failed"


def test_a_completed_packet_from_an_earlier_event_cannot_be_distributed(current_event):
    earlier = Event.objects.create(
        season=current_event.season, name="Earlier", event_type="invitational", date=date(2026, 9, 1)
    )
    packet = _packet(earlier, status="completed")

    lines = list(PacketDistributionService().stream_distribute_packet(packet))

    result = json.loads(lines[-1])
    assert result["success"] is False
    assert "draft" in result["message"]
    packet.refresh_from_db()
    assert packet.event == earlier
    assert packet.status == "completed"


def test_resending_to_a_team_with_no_school_on_file_is_refused(gold_team_user, current_event, team_1):
    packet = _packet(current_event)
    PacketDistribution.objects.create(packet=packet, team=team_1, email_status="failed")
    client = Client()
    client.force_login(gold_team_user)

    school = set_team_school(team_1, "School 1", contact_email="a@example.edu").info
    detail_url = reverse("packet_detail", args=[packet.pk])
    page = client.get(detail_url).content.decode()
    token = re.search(r'name="review_token"\s+value="([^"]+)"', page)
    assert token
    school.delete()

    page = client.get(detail_url).content.decode()
    assert "No school on file" in page
    assert 'name="review_token"' not in page
    assert 'name="primary_email"' not in page

    with patch("packets.services.EmailMultiAlternatives.send") as send:
        response = client.post(
            reverse("packet_resend_team", args=[packet.id, team_1.id]),
            {
                "primary_email": "a@example.edu",
                "review_token": token[1],
            },
            follow=True,
        )

    assert "Team 1 has no school on file. Add it on the School Info page first." in response.content.decode()
    send.assert_not_called()
    assert not SchoolInfo.objects.filter(team=team_1).exists()
    assert PacketDistribution.objects.get(packet=packet).email_status == "failed"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("legacy_acceptance", [False, True])
@pytest.mark.parametrize(
    ("outcome", "expected_status", "notice"),
    [
        ("accepted", "sent", "Email resent to Team 1 (new@example.edu, coach@example.edu)."),
        ("refused", "failed", "The mail relay refused the email."),
        ("unconfirmed", "unconfirmed", "Email submission was not confirmed. Check delivery before resending."),
        ("unrecorded", "unconfirmed", "The mail backend accepted the email, but the result could not be recorded."),
    ],
)
def test_resending_to_one_team_records_the_outcome(
    gold_team_user, current_event, team_1, outcome, expected_status, notice, legacy_acceptance
):
    school_info = SchoolInfo.objects.create(
        team=team_1,
        school=School.for_name("School 1"),
        contact_email="old@example.edu",
        secondary_email="previous@example.edu",
        password="test-password",
    )
    packet = _packet(current_event)
    if legacy_acceptance:
        dist = PacketDistribution.objects.create(
            packet=packet, team=team_1, email_status="sent", email_sent_to="old@example.edu", legacy_email_accepted=True
        )
    else:
        dist = PacketDistribution.objects.create(packet=packet, team=team_1)
        dist.mark_as_sent("old@example.edu")
    accepted_at = dist.email_sent_at
    client = Client()
    client.force_login(gold_team_user)

    with (
        patch("packets.services.EmailMultiAlternatives") as email,
        patch("packets.services.enable_team_account"),
        patch.object(
            PacketDistribution, "mark_as_sent", autospec=True, side_effect=PacketDistribution.mark_as_sent
        ) as record_sent,
    ):
        send = email.return_value.send
        send.return_value = 1
        if outcome == "refused":
            send.side_effect = SMTPDataError(554, b"mail.example.edu refused coach@example.edu")
        elif outcome == "unconfirmed":
            send.side_effect = TimeoutError("Relay timed out")
        elif outcome == "unrecorded":
            record_sent.side_effect = DatabaseError("Could not record the send")

        response = client.post(
            reverse("packet_resend_team", args=[packet.pk, team_1.pk]),
            {
                "primary_email": "new@example.edu",
                "secondary_email": "coach@example.edu",
                "review_token": packet_resend_token(packet, team_1, school_info),
            },
            follow=True,
        )
        retry = list(PacketDistributionService().stream_complete_distribution(packet))
        assert "No eligible distributions" in json.loads(retry[-1])["message"]

    send.assert_called_once_with(fail_silently=False)
    assert email.call_args.kwargs["to"] == ["new@example.edu", "coach@example.edu"]
    assert notice in response.content.decode()
    assert b"mail.example.edu refused" not in response.content
    school_info.refresh_from_db()
    assert (school_info.contact_email, school_info.secondary_email) == ("new@example.edu", "coach@example.edu")
    dist.refresh_from_db()
    assert dist.email_status == expected_status
    if expected_status == "unconfirmed":
        assert "Check delivery before resending." in dist.email_error_message
        assert re.search(r">\s*Check delivery\s*</", response.content.decode())
    else:
        assert dist.email_error_message == ("The mail relay refused the email." if expected_status == "failed" else "")
    assert b"1 accepted at least once" in response.content
    assert (b"Time not recorded" in response.content) == (legacy_acceptance and expected_status != "sent")
    if expected_status == "sent":
        assert dist.email_sent_to == "new@example.edu, coach@example.edu"
        assert dist.email_sent_at is not None
    else:
        assert (dist.email_sent_to, dist.email_sent_at) == ("old@example.edu", accepted_at)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "change", ["download", "packet", "team", "event_closed", "team_deactivated", "renumbered", "handover"]
)
def test_a_waiting_email_checks_its_selected_distribution_and_roster(current_event, team_1, change):
    packet = _packet(current_event)
    SchoolInfo.objects.create(
        team=team_1, school=School.for_name("School 1"), contact_email="a@example.edu", password="pw"
    )
    dist = PacketDistribution.objects.create(packet=packet, team=team_1)
    service = PacketDistributionService()
    send = service._parallel_send

    def change_then_send(distributions):
        if change == "download":
            dist.record_download("team")
        elif change == "packet":
            PacketDistribution.objects.filter(pk=dist.pk).update(packet=_packet(current_event))
        elif change == "team":
            replacement = Team.objects.create(team_number=2, team_name="Team 02")
            PacketDistribution.objects.filter(pk=dist.pk).update(team=replacement)
        elif change == "event_closed":
            current_event.close()
        elif change == "handover":
            set_team_school(team_1, "Successor School", contact_email="new@example.edu", updated_by="gold")
        elif change == "renumbered":
            Team.objects.filter(pk=team_1.pk).update(team_number=2)
        else:
            Team.objects.filter(pk=team_1.pk).update(is_active=False)
        yield from send(distributions)

    with (
        patch.object(service, "_parallel_send", change_then_send),
        patch("packets.services.enable_team_account"),
        patch("packets.services.EmailMultiAlternatives.send", autospec=True, return_value=1) as submit,
    ):
        result = json.loads(list(service.stream_complete_distribution(packet))[-1])
    dist.refresh_from_db()
    if change == "download":
        submit.assert_called_once()
        assert submit.call_args.args[0].to == ["a@example.edu"]
        assert dist.download_count == 1 and result["success"]
    else:
        submit.assert_not_called()
        assert not result["success"] and dist.email_attempts == 0


@pytest.mark.parametrize("failure", ["PacketDistribution.objects.filter", "advisory_lock", "_claim_send"])
def test_a_database_error_before_submission_reports_no_send(current_event, team_1, failure):
    packet = _packet(current_event)
    dist = PacketDistribution.objects.create(packet=packet, team=team_1)
    service = PacketDistributionService()
    with (
        patch(f"packets.services.{failure}", side_effect=DatabaseError),
        patch("packets.services.EmailMultiAlternatives.send") as submit,
    ):
        error = service.resend_to_team(
            packet,
            team_1,
            "new@example.edu",
            review_token="stale-token",
        )
    assert "Email was not sent" in error
    submit.assert_not_called()
    dist.refresh_from_db()
    assert dist.email_status == "pending" and not dist.email_error_message


@pytest.mark.django_db(transaction=True)
def test_single_resend_does_not_reclaim_an_active_send(current_event, team_1):
    school = SchoolInfo.objects.create(
        team=team_1,
        school=School.for_name("School 1"),
        contact_email="old@example.edu",
        secondary_email="previous@example.edu",
        password="test-password",
    )
    packet = _packet(current_event)
    dist = PacketDistribution.objects.create(
        packet=packet, team=team_1, email_status="failed", email_error_message="The mail relay refused the email."
    )
    other_packet = _packet(current_event, "Other rules")
    PacketDistribution.objects.create(packet=other_packet, team=team_1)
    service = PacketDistributionService()
    review_token = packet_resend_token(packet, team_1, school)
    smtp_started, finish_send = ThreadEvent(), ThreadEvent()

    def send(*, fail_silently):
        assert not connection.in_atomic_block
        if not smtp_started.is_set():
            smtp_started.set()
            assert finish_send.wait(5)
            raise TimeoutError("Submission not confirmed")
        return 1

    def bulk_retry():
        try:
            return list(service.stream_complete_distribution(packet))
        finally:
            connection.close()

    with (
        patch("packets.services.EmailMultiAlternatives") as email,
        patch("packets.services.enable_team_account"),
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        email.return_value.send.side_effect = send
        bulk = executor.submit(bulk_retry)
        try:
            assert smtp_started.wait(5)
            for conflicting_packet in (packet, other_packet):
                error = service.resend_to_team(
                    conflicting_packet,
                    team_1,
                    "new@example.edu",
                    review_token=packet_resend_token(conflicting_packet, team_1, school),
                )
                assert error and "already being sent" in error
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [SCHOOL_LIST_LOCK_ID])
                assert cursor.fetchone() == (False,)
            dist.refresh_from_db()
            assert dist.email_status == "unconfirmed" and dist.email_attempts == 1
            school.refresh_from_db()
            assert (school.contact_email, school.secondary_email) == ("old@example.edu", "previous@example.edu")
            assert "No eligible distributions" in json.loads(bulk_retry()[-1])["message"]
        finally:
            finish_send.set()

        assert not json.loads(bulk.result(timeout=5)[-1])["success"]
        assert "No eligible distributions" in json.loads(bulk_retry()[-1])["message"]
        email.return_value.send.assert_called_once_with(fail_silently=False)

        assert (
            service.resend_to_team(packet, team_1, "new@example.edu", "coach@example.edu", review_token=review_token)
            is None
        )
        assert email.return_value.send.call_count == 2

    school.refresh_from_db()
    assert (school.contact_email, school.secondary_email) == ("new@example.edu", "coach@example.edu")
    dist.refresh_from_db()
    assert (dist.email_status, dist.email_sent_to) == ("sent", "new@example.edu, coach@example.edu")


@pytest.mark.parametrize("change", ["school", "event", "recreated_row", "contact", "secondary_contact", "slot_number"])
def test_a_resend_form_cannot_send_later_credentials_to_old_contacts(gold_team_user, current_event, team_1, change):
    school = set_team_school(team_1, "First School", contact_email="old@example.edu").info
    team_1.refresh_from_db()
    packet = _packet(current_event)
    dist = PacketDistribution.objects.create(packet=packet, team=team_1)
    client = Client()
    client.force_login(gold_team_user)
    page = client.get(reverse("packet_detail", args=[packet.pk])).content.decode()
    token = re.search(r'name="review_token"\s+value="([^"]+)"', page)
    assert token
    post = {"primary_email": school.contact_email, "review_token": token[1]}
    expected_contact, expected_secondary = "new@example.edu", ""
    if change == "school":
        set_team_school(team_1, "Later School", contact_email="new@example.edu")
    elif change == "recreated_row":
        school.delete()
        SchoolInfo.objects.create(team=team_1, school=school.school, contact_email="new@example.edu")
    elif change == "contact":
        set_team_school(team_1, "First School", contact_email=expected_contact)
    elif change == "secondary_contact":
        expected_contact, expected_secondary = school.contact_email, "new-coach@example.edu"
        set_team_school(team_1, "First School", contact_email=expected_contact, secondary_email=expected_secondary)
    elif change == "slot_number":
        expected_contact = school.contact_email
        Team.objects.filter(pk=team_1.pk).update(team_number=2)
    else:
        current_event.close()
        successor = Event.objects.create(
            season=current_event.season, name="Successor", event_type="invitational", date=date(2026, 12, 1)
        )
        successor.open()
        Packet.objects.filter(pk=packet.pk).update(event=successor)
        set_team_school(team_1, "First School", contact_email="new@example.edu")
    SchoolInfo.objects.filter(team=team_1).update(password="new-password")

    with patch("packets.services.EmailMultiAlternatives.send") as submit:
        response = client.post(reverse("packet_resend_team", args=[packet.pk, team_1.pk]), post, follow=True)

    assert "Reload the packet page before resending." in response.content.decode()
    school = SchoolInfo.objects.get(team=team_1)
    assert (school.contact_email, school.secondary_email) == (expected_contact, expected_secondary)
    dist.refresh_from_db()
    assert dist.email_attempts == 0
    submit.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("legacy_acceptance", [False, True])
def test_interruption_before_smtp_leaves_a_hold(current_event, team_1, legacy_acceptance):
    school = SchoolInfo.objects.create(
        team=team_1, school=School.for_name("School 1"), contact_email="a@example.edu", password="pw"
    )
    packet = _packet(current_event)
    dist = PacketDistribution.objects.create(
        packet=packet,
        team=team_1,
        email_status="sent" if legacy_acceptance else "pending",
        legacy_email_accepted=legacy_acceptance,
    )
    service = PacketDistributionService()
    with (
        patch.object(service, "_build_packet_email", side_effect=SystemExit),
        patch("packets.services.EmailMultiAlternatives.send") as submit,
    ):
        with pytest.raises(SystemExit):
            service.resend_to_team(
                packet, team_1, school.contact_email, review_token=packet_resend_token(packet, team_1, school)
            )

        dist.refresh_from_db()
        assert (dist.email_status, dist.email_attempts, dist.email_sent_at) == ("unconfirmed", 1, None)
        assert Packet.objects.with_distribution_stats().get(pk=packet.pk).ever_accepted_count == int(legacy_acceptance)
        result = json.loads(list(service.stream_complete_distribution(packet))[-1])
        assert "No eligible distributions" in result["message"]
    submit.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_smtp_for_different_teams_overlaps_under_the_roster_read_lock(current_event):
    packet = _packet(None, status="draft")
    for number in (1, 2):
        team = Team.objects.create(team_number=number, team_name=f"Team {number}", is_active=True)
        SchoolInfo.objects.create(
            team=team,
            school=School.for_name(f"School {number}"),
            contact_email=f"team{number}@example.edu",
            password=f"pw-for-team-{number}",
        )
    overlap = Barrier(2, timeout=5)

    def send(email, *, fail_silently):
        assert not connection.in_atomic_block
        overlap.wait()
        return 1

    with (
        patch("packets.services.enable_team_account"),
        patch("packets.services.EmailMultiAlternatives.send", autospec=True, side_effect=send) as submit,
    ):
        result = json.loads(list(PacketDistributionService().stream_distribute_packet(packet))[-1])

    assert result["success"]
    sent = {call.args[0].to[0]: call.args[0].body for call in submit.call_args_list}
    assert set(sent) == {"team1@example.edu", "team2@example.edu"}
    for number in (1, 2):
        assert f"pw-for-team-{number}" in sent[f"team{number}@example.edu"]


def test_resending_with_no_open_event_says_no_event_is_open(current_event):
    packet = _packet(current_event)
    current_event.close()

    result = json.loads(list(PacketDistributionService().stream_complete_distribution(packet))[-1])
    assert not result["success"]
    assert result["message"] == NO_EVENT_OPEN


def test_resending_a_packet_sent_before_events_were_recorded_is_refused(current_event):
    result = json.loads(list(PacketDistributionService().stream_complete_distribution(_packet(None)))[-1])
    assert not result["success"]
    assert "before events were recorded" in result["message"]


@pytest.mark.django_db(transaction=True)
def test_completing_from_packet_detail_records_a_repeat_failure(gold_team_user, current_event, team_1):
    packet = _packet(current_event)
    SchoolInfo.objects.create(
        team=team_1, school=School.for_name("School 1"), contact_email="a@example.edu", password="pw"
    )
    dist = PacketDistribution.objects.create(
        packet=packet, team=team_1, email_status="failed", email_attempts=1, email_error_message="Earlier failure"
    )
    client = Client()
    client.force_login(gold_team_user)

    with patch("packets.services.render_to_string", side_effect=RuntimeError("Template failed")):
        response = client.post(reverse("packet_action", args=[packet.pk]), {"action": "complete_distribution"})
        result = json.loads(list(response.streaming_content)[-1])

    assert result == {"done": True, "success": False, "message": "Emails sent: 0; errors: 1."}
    dist.refresh_from_db()
    assert (dist.email_status, dist.email_error_message) == ("failed", "Email was not sent.")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("accepted", [True, False])
def test_a_waiting_completion_does_not_reclaim_an_email_after_a_competing_attempt(current_event, team_1, accepted):
    packet = _packet(current_event)
    SchoolInfo.objects.create(
        team=team_1, school=School.for_name("School 1"), contact_email="a@example.edu", password="pw"
    )
    dist = PacketDistribution.objects.create(
        packet=packet, team=team_1, email_status="failed", email_error_message="The mail relay refused the email."
    )
    service = PacketDistributionService()
    send = service._parallel_send

    def run_competitor_first(distributions):
        fresh = Packet.objects.get(pk=packet.pk)
        competitor = json.loads(list(PacketDistributionService().stream_complete_distribution(fresh))[-1])
        assert competitor["success"] is accepted
        yield from send(distributions)

    with (
        patch.object(service, "_parallel_send", run_competitor_first),
        patch("packets.services.enable_team_account"),
        patch("packets.services.EmailMultiAlternatives.send") as submit,
    ):
        if accepted:
            submit.return_value = 1
        else:
            submit.side_effect = SMTPDataError(554, b"Refused")
        lines = list(service.stream_complete_distribution(packet))

    assert "distribution changed" in json.loads(lines[0])["step"]
    submit.assert_called_once()
    dist.refresh_from_db()
    assert dist.email_status == ("sent" if accepted else "failed")
