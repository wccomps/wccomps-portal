"""A team sees only the open event's packets; sending stamps the packet with the open event."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from smtplib import SMTPDataError
from threading import Event as ThreadEvent
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import DatabaseError, connection
from django.test import Client
from django.urls import reverse
from registration.models import Event, School

from packets.models import Packet, PacketDistribution
from packets.services import NO_EVENT_OPEN, NO_OPEN_EVENT, PacketDistributionService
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


def test_sending_stamps_the_open_event(current_event):
    packet = _packet(None, status="draft")

    lines = list(PacketDistributionService().stream_distribute_packet(packet))

    packet.refresh_from_db()
    assert packet.event == current_event
    assert json.loads(lines[-1])["done"]


def test_sending_with_no_open_event_is_refused():
    packet = _packet(None, status="draft")

    lines = list(PacketDistributionService().stream_distribute_packet(packet))

    result = json.loads(lines[-1])
    assert result == {"done": True, "success": False, "message": NO_OPEN_EVENT}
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
    assert packet.release_label == "Released"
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

    response = client.post(
        reverse("packet_resend_team", args=[packet.id, team_1.id]), {"primary_email": "a@example.edu"}, follow=True
    )

    assert "earlier event" in response.content.decode()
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

    with patch.object(PacketDistributionService, "send_packet_email") as send:
        response = client.post(
            reverse("packet_resend_team", args=[packet.id, team_1.id]), {"primary_email": "a@example.edu"}, follow=True
        )

    assert "Team 1 has no school on file. Add it on the School Info page first." in response.content.decode()
    send.assert_not_called()
    assert not SchoolInfo.objects.filter(team=team_1).exists()
    assert PacketDistribution.objects.get(packet=packet).email_status == "failed"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("outcome", "expected_status", "notice"),
    [
        ("accepted", "sent", "Email resent to Team 1 (new@example.edu, coach@example.edu)."),
        ("refused", "failed", "The mail relay refused the email."),
        ("unconfirmed", "pending", "Email submission was not confirmed. Check delivery before resending."),
        ("unrecorded", "pending", "The mail backend accepted the email, but the result could not be recorded."),
    ],
)
def test_resending_to_one_team_records_the_outcome(
    gold_team_user, current_event, team_1, outcome, expected_status, notice
):
    school_info = SchoolInfo.objects.create(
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
            {"primary_email": "new@example.edu", "secondary_email": "coach@example.edu"},
            follow=True,
        )
        if expected_status == "pending":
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
    if expected_status == "pending":
        assert "Check delivery before resending." in dist.email_error_message
        assert dist.email_error_message in response.content.decode()
    else:
        assert dist.email_error_message == ("The mail relay refused the email." if expected_status == "failed" else "")
    assert dist.email_sent_to == ("new@example.edu, coach@example.edu" if expected_status == "sent" else "")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["download", "packet", "team", "event_closed", "team_deactivated"])
def test_a_waiting_email_checks_its_selected_distribution_and_roster(current_event, team_1, change):
    packet = _packet(current_event)
    SchoolInfo.objects.create(team=team_1, school=School.for_name("School 1"), contact_email="a@example.edu")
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
        else:
            Team.objects.filter(pk=team_1.pk).update(is_active=False)
        yield from send(distributions)

    with (
        patch.object(service, "_parallel_send", change_then_send),
        patch.object(service, "send_packet_email") as submit,
    ):
        result = json.loads(list(service.stream_complete_distribution(packet))[-1])
    dist.refresh_from_db()
    if change == "download":
        submit.assert_called_once_with(dist, ["a@example.edu"])
        assert dist.download_count == 1 and result["success"]
    else:
        submit.assert_not_called()
        assert not result["success"] and not dist.email_error_message


@pytest.mark.parametrize("failure", ["PacketDistribution.objects.filter", "advisory_lock", "_claim_send"])
def test_a_database_error_before_submission_reports_no_send(current_event, team_1, failure):
    packet = _packet(current_event)
    dist = PacketDistribution.objects.create(packet=packet, team=team_1)
    service = PacketDistributionService()
    with (
        patch(f"packets.services.{failure}", side_effect=DatabaseError),
        patch.object(service, "send_packet_email") as submit,
    ):
        error = service.resend_to_team(packet, team_1, "new@example.edu")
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
    service = PacketDistributionService()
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
            error = service.resend_to_team(packet, team_1, "new@example.edu", "coach@example.edu")
            assert error and "already being sent" in error
            school.refresh_from_db()
            assert (school.contact_email, school.secondary_email) == ("old@example.edu", "previous@example.edu")
            assert "No eligible distributions" in json.loads(bulk_retry()[-1])["message"]
        finally:
            finish_send.set()

        assert not json.loads(bulk.result(timeout=5)[-1])["success"]
        assert "No eligible distributions" in json.loads(bulk_retry()[-1])["message"]
        email.return_value.send.assert_called_once_with(fail_silently=False)

        assert service.resend_to_team(packet, team_1, "new@example.edu", "coach@example.edu") is None
        assert email.return_value.send.call_count == 2

    school.refresh_from_db()
    assert (school.contact_email, school.secondary_email) == ("new@example.edu", "coach@example.edu")
    dist.refresh_from_db()
    assert (dist.email_status, dist.email_sent_to) == ("sent", "new@example.edu, coach@example.edu")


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
    SchoolInfo.objects.create(team=team_1, school=School.for_name("School 1"), contact_email="a@example.edu")
    dist = PacketDistribution.objects.create(
        packet=packet, team=team_1, email_status="failed", email_attempts=1, email_error_message="Earlier failure"
    )
    client = Client()
    client.force_login(gold_team_user)

    with patch.object(PacketDistributionService, "send_packet_email", side_effect=RuntimeError("Mail server down")):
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
