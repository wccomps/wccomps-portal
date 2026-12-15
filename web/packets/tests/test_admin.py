"""Admin can control downloads but cannot rewrite mail settings or outcomes."""

import csv
import io
from datetime import date

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from registration.models import Event, Season

from core.models import UserGroups
from packets.models import Packet, PacketDistribution
from team.models import Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_client():
    admin = User.objects.create(username="admin")
    UserGroups.objects.update_or_create(user=admin, defaults={"groups": ["WCComps_Discord_Admin"], "authentik_id": "x"})
    client = Client()
    client.force_login(admin)
    return client


def _packet(title="Packet", status="draft", event=None):
    return Packet.objects.create(
        title=title,
        file_data=b"x",
        filename="p.pdf",
        mime_type="application/pdf",
        file_size=1,
        uploaded_by="gold",
        status=status,
        event=event,
    )


def test_the_change_page_has_no_event_or_status_input(staff_client):
    season = Season.objects.create(name="2026", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Inv", event_type="invitational", date=date(2026, 10, 3), is_active=True
    )
    packet = _packet()
    team = Team.objects.create(team_number=1, team_name="Team 1")
    dist = PacketDistribution.objects.create(packet=packet, team=team, email_error_message="Check delivery")
    url = reverse("admin:packets_packet_change", args=[packet.pk])

    page = staff_client.get(url).content.decode()
    response = staff_client.post(
        url,
        {
            "title": "Renamed",
            "event": event.pk,
            "status": "completed",
            "filename": "p.pdf",
            "notes": "",
            "uploaded_by": "gold",
            "send_via_email": "",
            "distributions-TOTAL_FORMS": "1",
            "distributions-INITIAL_FORMS": "1",
            "distributions-0-id": dist.pk,
            "distributions-0-email_status": "sent",
        },
    )

    assert 'name="event"' not in page
    assert 'name="status"' not in page
    assert 'name="send_via_email"' not in page
    assert 'name="distributions-0-email_status"' not in page
    assert response.status_code == 302
    packet.refresh_from_db()
    dist.refresh_from_db()
    assert packet.title == "Renamed"
    assert packet.status == "draft"
    assert packet.send_via_email
    assert packet.event is None
    assert not packet.web_access_enabled
    assert dist.web_access_enabled
    assert (dist.email_status, dist.email_error_message) == ("pending", "Check delivery")


def test_admin_can_control_team_downloads_without_rewriting_delivery(staff_client):
    packet = _packet(status="completed")
    other_packet = _packet("Other")
    team = Team.objects.create(team_number=1, team_name="Team 1")
    other_team = Team.objects.create(team_number=2, team_name="Team 2")
    dist = PacketDistribution.objects.create(packet=packet, team=team, email_error_message="Check delivery")
    url = reverse("admin:packets_packetdistribution_change", args=[dist.pk])

    page = staff_client.get(url).content.decode()
    response = staff_client.post(
        url,
        {
            "packet": other_packet.pk,
            "team": other_team.pk,
            "email_status": "sent",
            "email_sent_to": "other@example.edu",
            "email_error_message": "",
            "downloaded_by": "someone",
        },
    )

    assert response.status_code == 302
    assert "Check delivery" in page
    assert 'name="web_access_enabled"' in page
    assert 'name="email_status"' not in page
    dist.refresh_from_db()
    packet.refresh_from_db()
    assert not dist.web_access_enabled
    assert packet.web_access_enabled
    assert (dist.packet_id, dist.team_id) == (packet.pk, team.pk)
    assert (dist.email_status, dist.email_error_message, dist.email_sent_to) == ("pending", "Check delivery", "")
    assert dist.downloaded_by == ""
    assert staff_client.get(reverse("admin:packets_packetdistribution_add")).status_code == 403
    assert staff_client.get(reverse("admin:packets_packetdistribution_delete", args=[dist.pk])).status_code == 403


@pytest.mark.parametrize(
    ("admin_model", "action"),
    [("packet", "distribute_now"), ("packet", "mark_as_completed"), ("packetdistribution", "retry_failed_emails")],
)
def test_retired_admin_actions_cannot_change_delivery(staff_client, current_event, admin_model, action):
    draft = _packet("Draft")
    sending = _packet("Released", status="completed", event=current_event)
    team = Team.objects.create(team_number=1, team_name="Team 1")
    dist = PacketDistribution.objects.create(packet=sending, team=team, email_status="failed")
    selected = [draft.pk, sending.pk] if admin_model == "packet" else [dist.pk]
    url = reverse(f"admin:packets_{admin_model}_changelist")

    response = staff_client.post(url, {"action": action, "_selected_action": selected}, follow=True)

    assert f'value="{action}"' not in response.content.decode()
    draft.refresh_from_db()
    sending.refresh_from_db()
    dist.refresh_from_db()
    assert (draft.status, sending.status, dist.email_status) == ("draft", "completed", "failed")


@pytest.mark.parametrize("admin_model", ["packet", "packetdistribution"])
def test_the_released_filter_excludes_drafts(staff_client, admin_model):
    team = Team.objects.create(team_number=1, team_name="Team 01")
    for title, status in (("Released rules", "completed"), ("Unsent rules", "draft")):
        PacketDistribution.objects.create(packet=_packet(title, status=status), team=team)
    query_key = "status__exact" if admin_model == "packet" else "packet__status__exact"

    response = staff_client.get(reverse(f"admin:packets_{admin_model}_changelist"), {query_key: "completed"})

    assert response.status_code == 200
    text = response.content.decode()
    assert "Released rules" in text
    assert "Unsent rules" not in text


def test_the_admin_can_export_the_recorded_results(staff_client):
    packet = _packet(status="completed")
    team = Team.objects.create(team_number=1, team_name="Team 1")
    PacketDistribution.objects.create(packet=packet, team=team).mark_as_sent("team@example.edu")
    other = Team.objects.create(team_number=2, team_name="Team 2")
    PacketDistribution.objects.create(packet=packet, team=other, email_status="failed", legacy_email_accepted=True)

    response = staff_client.post(
        reverse("admin:packets_packet_changelist"),
        {"action": "export_distribution_report", "_selected_action": [packet.pk]},
    )

    assert response.headers["Content-Type"] == "text/csv"
    row, refused = csv.DictReader(io.StringIO(response.content.decode()))
    assert row["Email Accepted (ever)"] == "Yes"
    assert refused["Email Status"] == "failed"
    assert refused["Email Sent At"] == ""
    assert refused["Email Accepted (ever)"] == "Yes"
    assert (row["Packet Title"], row["Team Number"], row["Email Status"], row["Email Sent To"]) == (
        packet.title,
        "1",
        "sent",
        "team@example.edu",
    )


def test_a_sent_packet_cannot_be_deleted(staff_client):
    sent = _packet("Sent", status="completed")
    draft = _packet("Draft")

    sent_page = staff_client.get(reverse("admin:packets_packet_delete", args=[sent.pk]))
    draft_page = staff_client.get(reverse("admin:packets_packet_delete", args=[draft.pk]))
    staff_client.post(
        reverse("admin:packets_packet_changelist"),
        {"action": "delete_selected", "_selected_action": [sent.pk, draft.pk], "post": "yes"},
    )

    assert sent_page.status_code == 403
    assert draft_page.status_code == 200
    assert Packet.objects.filter(pk=sent.pk).exists()
