import json
from smtplib import SMTPDataError
from unittest.mock import patch

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse
from registration.models import School

from packets.models import Packet, PacketDistribution
from packets.services import PacketDistributionService
from team.models import SchoolInfo, Team

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def no_authentik():
    with patch("packets.services.enable_team_account"):
        yield


def _team_with_school(number, team=None, *, active=True):
    team = team or Team.objects.create(team_number=number, team_name=f"Team {number:02d}", is_active=active)
    SchoolInfo.objects.create(
        team=team, school=School.for_name(f"School {number}"), contact_email=f"team{number}@example.edu", password="pw"
    )
    return team


def _packet(event, *, status="completed", **kwargs):
    packet = Packet.with_file(
        b"%PDF", "rules.pdf", event=event, title="Rules", uploaded_by="gold", status=status, **kwargs
    )
    packet.save()
    return packet


def _completion(packet):
    return json.loads(list(PacketDistributionService().stream_complete_distribution(packet))[-1])


def test_one_request_completes_only_eligible_records(current_event, gold_team_user):
    packet = _packet(current_event, team_extras={"1": {"code": "existing"}})
    for number in range(1, 8):
        team = _team_with_school(number, active=number != 7)
        if number != 1:
            row = PacketDistribution.objects.create(packet=packet, team=team)
            if number in (3, 6, 7):
                if number == 6:
                    row.mark_as_sent("old@example.edu")
                row.mark_as_failed("The mail relay refused the email.")
            elif number == 4:
                row.mark_as_sent("old@example.edu")
            elif number == 5:
                row.email_error_message = "Check delivery before resending."
                row.save(update_fields=["email_error_message"])
    late = _team_with_school(8)
    Team.objects.create(team_number=9, team_name="No school", is_active=True)
    old_failure = _team_with_school(10)
    PacketDistribution.objects.create(
        packet=packet, team=old_failure, email_status="failed", email_error_message="Connection unexpectedly closed"
    )
    before = Packet.objects.get(pk=packet.pk)

    client = Client()
    client.force_login(gold_team_user)
    response = client.post(reverse("packet_action", args=[packet.pk]), {"action": "complete_distribution"})
    result = json.loads(list(response.streaming_content)[-1])

    assert result["success"] is True
    assert "New distribution records: 2" in result["message"]
    assert "No per-team extras for Team 8" in result["message"]
    assert sorted(message.to for message in mail.outbox) == [[f"team{n}@example.edu"] for n in (1, 2, 3, 8)]
    assert list(packet.distributions.values_list("team__team_number", "email_status")) == [
        (1, "sent"),
        (2, "sent"),
        (3, "sent"),
        (4, "sent"),
        (5, "pending"),
        (6, "failed"),
        (7, "failed"),
        (8, "sent"),
        (10, "failed"),
    ]
    assert packet.distributions.get(team=late).web_access_enabled
    packet.refresh_from_db()
    assert (packet.status, packet.event, packet.actual_distribution_time, packet.updated_at) == (
        before.status,
        before.event,
        before.actual_distribution_time,
        before.updated_at,
    )
    assert "No eligible distributions" in _completion(packet)["message"]
    assert len(mail.outbox) == 4

    history = client.get(reverse("packet_detail", args=[packet.pk])).content.decode()
    assert history.count(">Check delivery</") == 2
    assert "Connection unexpectedly closed" not in history


def test_web_only_completion_adds_downloads_without_email(current_event, blue_team_user, blue_team, gold_team_user):
    _team_with_school(1, blue_team)
    already_included = _team_with_school(2)
    packet = _packet(current_event, send_via_email=False)
    PacketDistribution.objects.create(packet=packet, team=already_included)

    assert _completion(packet) == {"done": True, "success": True, "message": "New distribution records: 1."}
    assert not mail.outbox
    assert packet.distributions.count() == 2

    client = Client()
    client.force_login(blue_team_user)
    response = client.get(reverse("download_packet", args=[packet.pk]))
    assert response.status_code == 200
    assert response.content == b"%PDF"
    assert packet.distributions.get(team=blue_team).download_count == 1

    client.force_login(gold_team_user)
    content = client.get(reverse("packet_detail", args=[packet.pk])).content.decode()
    assert "Web only" in content
    assert "2 pending" not in content


@pytest.mark.parametrize("status", ["draft", "cancelled"])
def test_only_released_packets_can_be_completed(current_event, status):
    _team_with_school(1)
    packet = _packet(current_event, status=status)

    assert _completion(packet)["success"] is False
    assert not packet.distributions.exists()
    assert not mail.outbox


@pytest.mark.parametrize(
    ("status", "shown"), [("draft", False), ("cancelled", False), ("distributing", True), ("completed", True)]
)
def test_the_button_shows_for_released_packets(current_event, gold_team_user, status, shown):
    packet = _packet(current_event, status=status)
    client = Client()
    client.force_login(gold_team_user)

    content = client.get(reverse("packet_detail", args=[packet.pk])).content.decode()

    assert ('data-action="complete_distribution"' in content) is shown


@pytest.mark.parametrize(
    ("status", "error"), [("pending", "Check delivery"), ("failed", "Connection unexpectedly closed")]
)
def test_a_refused_manual_resend_does_not_clear_an_unconfirmed_attempt(current_event, status, error):
    packet = _packet(current_event)
    team = _team_with_school(1)
    row = PacketDistribution.objects.create(packet=packet, team=team, email_status=status, email_error_message=error)
    service = PacketDistributionService()
    with patch("packets.services.EmailMultiAlternatives.send", side_effect=SMTPDataError(554, b"Refused")) as submit:
        assert "refused" in service.resend_to_team(
            packet,
            team,
            "new@example.edu",
            event_id=packet.event_id,
            school_revision=team.school_revision,
            school_info_id=team.school_info.pk,
        )
        assert "No eligible distributions" in _completion(packet)["message"]
    submit.assert_called_once()
    row.refresh_from_db()
    assert row.email_status == "pending"
    assert "Check delivery" in row.email_error_message
    assert SchoolInfo.objects.get(team=team).contact_email == "new@example.edu"
