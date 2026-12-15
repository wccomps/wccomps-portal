"""Only a draft packet can be cancelled: a sent one reached the teams, and the school list guards count it as sent."""

import json

import pytest
from django.test import Client
from django.urls import reverse
from registration.services import PacketsSentError, clear_school_list

from packets.models import Packet
from packets.services import begin_distribution, cancel_draft

pytestmark = pytest.mark.django_db


def _packet(event, status):
    return Packet.objects.create(
        event=event,
        title="Rules",
        file_data=b"%PDF",
        filename="rules.pdf",
        mime_type="application/pdf",
        file_size=4,
        status=status,
        uploaded_by="gold",
    )


def _cancel(user, packet):
    client = Client()
    client.force_login(user)
    response = client.post(reverse("packet_action", args=[packet.pk]), {"action": "cancel"})
    return json.loads(b"".join(response.streaming_content).decode().strip().splitlines()[-1])


@pytest.mark.parametrize("status", ["distributing", "completed"])
def test_cancelling_a_sent_packet_is_refused(gold_team_user, current_event, status):
    packet = _packet(current_event, status)

    done = _cancel(gold_team_user, packet)

    packet.refresh_from_db()
    assert packet.status == status
    assert done["success"] is False
    assert "Only a draft packet can be cancelled" in done["message"]
    with pytest.raises(PacketsSentError):
        clear_school_list()


def test_a_draft_can_be_cancelled(gold_team_user, current_event):
    packet = _packet(current_event, "draft")

    done = _cancel(gold_team_user, packet)

    packet.refresh_from_db()
    assert packet.status == "cancelled"
    assert done["success"] is True


def test_a_stale_release_cannot_restore_a_cancelled_draft(current_event):
    packet = _packet(current_event, "draft")
    stale = Packet.objects.get(pk=packet.pk)

    assert cancel_draft(packet)
    with pytest.raises(ValueError, match="Only a draft packet"):
        begin_distribution(stale)

    packet.refresh_from_db()
    assert packet.status == "cancelled"
    assert packet.actual_distribution_time is None
    assert not packet.distributions.exists()


@pytest.mark.parametrize(("status", "shown"), [("draft", True), ("distributing", False), ("completed", False)])
def test_packet_detail_only_offers_distribute_and_cancel_for_drafts(gold_team_user, current_event, status, shown):
    packet = _packet(current_event, status)
    client = Client()
    client.force_login(gold_team_user)

    content = client.get(reverse("packet_detail", args=[packet.pk])).content.decode()

    assert ('data-action="cancel"' in content) is shown
    assert ('data-action="distribute"' in content) is shown


def test_the_list_links_to_the_draft_send_console(gold_team_user, current_event):
    packet = _packet(current_event, "draft")
    client = Client()
    client.force_login(gold_team_user)

    content = client.get(reverse("packets_list")).content.decode()

    assert f'href="{reverse("packet_detail", args=[packet.pk])}"' in content
    assert reverse("packet_action", args=[packet.pk]) not in content
    assert "Send Test" not in content
