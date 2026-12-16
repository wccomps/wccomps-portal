"""The packet pages and the packet admin show each packet's distribution counts from with_distribution_stats()."""

import re

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from packets.models import Packet, PacketDistribution
from team.models import Team

pytestmark = pytest.mark.django_db


def _packet(title: str, status: str, sends: list[tuple[str, bool]], *, send_via_email: bool = True) -> Packet:
    """A packet with one distribution per (email_status, downloaded) pair, each to its own team."""
    packet = Packet.objects.create(
        title=title,
        file_data=b"x",
        filename="p.pdf",
        mime_type="application/pdf",
        file_size=1,
        uploaded_by="gold",
        status=status,
        send_via_email=send_via_email,
    )
    for number, (email_status, downloaded) in enumerate(sends, start=1):
        team, _ = Team.objects.get_or_create(team_number=number, defaults={"team_name": f"Team {number:02d}"})
        PacketDistribution.objects.create(
            packet=packet,
            team=team,
            email_status=email_status,
            email_sent_at=timezone.now() if email_status == "sent" else None,
            downloaded_at=timezone.now() if downloaded else None,
        )
    return packet


@pytest.fixture
def packets() -> tuple[Packet, Packet]:
    active = _packet(
        "Active",
        "completed",
        [("sent", True)]
        + [("sent", False)] * 3
        + [("failed", False)] * 2
        + [("unconfirmed", False)]
        + [("pending", False)] * 2,
    )
    active.distributions.filter(email_status__in=("failed", "unconfirmed")).update(email_sent_at=timezone.now())
    sent = _packet("Sent", "completed", [("sent", True)] * 2 + [("sent", False)] + [("failed", False)] * 2)
    return active, sent


@pytest.fixture
def client(admin_user) -> Client:
    client = Client()
    client.force_login(admin_user)
    return client


def _text(response) -> str:
    assert response.status_code == 200
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", response.content.decode()))
    return re.sub(r"\s*[,·]", ",", text)


def test_released_history_shows_prior_acceptance_and_latest_outcomes(client, packets):
    _packet("Still a draft", "draft", [])
    _packet("No longer available", "cancelled", [])

    text = _text(client.get(reverse("packets_list"), {"status": "completed"}, headers={"HX-Request": "true"}))

    assert "Still a draft" not in text
    assert "No longer available" not in text
    assert (
        " Active p.pdf (1 byte) Released 9 teams, 1 downloaded, "
        "7 accepted at least once, 2 pending, 2 latest failed, 1 unconfirmed "
    ) in text
    assert " Sent p.pdf (1 byte) Released 5 teams, 2 downloaded, 3 accepted at least once, 2 latest failed " in text


def test_the_packet_page_shows_its_counts(client, packets):
    text = _text(client.get(reverse("packet_detail", args=[packets[0].pk])))

    for shown in (
        "9 teams",
        "7 accepted at least once",
        "2 pending",
        "2 latest failed",
        "1 unconfirmed",
        "1 downloaded",
    ):
        assert f" {shown} " in text


def test_the_packet_admin_shows_the_counts(client, packets):
    web_only = _packet("Web only", "completed", [("pending", False)] * 2, send_via_email=False)
    web_only_change = _text(client.get(reverse("admin:packets_packet_change", args=[web_only.pk])))
    change = _text(client.get(reverse("admin:packets_packet_change", args=[packets[0].pk])))
    changelist = _text(client.get(reverse("admin:packets_packet_changelist")))

    assert " Total: 9 Accepted (ever): 7 Latest failed: 2 Unconfirmed: 1 Pending: 2 Downloaded: 1 " in change
    assert " Total: 9 Accepted (ever): 7 Latest failed: 2 Unconfirmed: 1 Pending: 2 Downloaded: 1 " in changelist
    assert " Total: 5 Accepted (ever): 3 Latest failed: 2 Unconfirmed: 0 Pending: 0 Downloaded: 2 " in changelist
    assert " Total: 2 Accepted (ever): 0 Latest failed: 0 Unconfirmed: 0 Pending: 0 Downloaded: 0 " in web_only_change
