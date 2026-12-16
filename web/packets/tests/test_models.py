"""Tests for packet models."""

import re
from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from team.models import Team

from ..models import Packet, PacketDistribution
from ..services import begin_distribution


@pytest.fixture
def team(db):
    """Create test team."""
    return Team.objects.create(team_number=1, team_name="Test Team", authentik_group="WCComps_BlueTeam01")


@pytest.fixture
def packet(db):
    """Create test packet."""
    return Packet.objects.create(
        title="Test Packet",
        file_data=b"test file content",
        filename="test.pdf",
        mime_type="application/pdf",
        file_size=100,
        uploaded_by="testuser",
    )


@pytest.mark.django_db
class TestPacket:
    """Test Packet model."""

    def test_packet_creation(self, packet):
        """Test packet can be created."""
        assert packet.title == "Test Packet"
        assert packet.status == "draft"
        assert packet.send_via_email is True
        assert packet.web_access_enabled is True

    def test_releasing_from_a_stale_row_keeps_web_access_turned_off_since(self, packet, current_event, team):
        from registration.models import School

        from team.models import SchoolInfo

        SchoolInfo.objects.create(team=team, school=School.for_name("Example School"), contact_email="a@example.edu")
        Packet.objects.filter(pk=packet.pk).update(web_access_enabled=False)

        begin_distribution(packet)

        packet.refresh_from_db()
        assert packet.get_status_display() == "Released"
        assert packet.web_access_enabled is False
        assert packet.distributions.get().web_access_enabled is False


@pytest.mark.django_db
class TestPacketDistribution:
    """Test PacketDistribution model."""

    def test_distribution_creation(self, team, packet):
        """Test distribution can be created."""
        distribution = PacketDistribution.objects.create(packet=packet, team=team)
        assert distribution.email_status == "pending"
        assert distribution.download_count == 0
        assert distribution.web_access_enabled is True

    def test_mark_as_sent(self, team, packet):
        """Test marking distribution as sent."""
        distribution = PacketDistribution.objects.create(packet=packet, team=team)
        email = "test@example.com"
        distribution.mark_as_sent(email)
        assert distribution.email_status == "sent"
        assert distribution.email_sent_to == email
        assert distribution.email_sent_at is not None

    def test_mark_as_failed(self, team, packet):
        """Test marking distribution as failed."""
        distribution = PacketDistribution.objects.create(packet=packet, team=team)
        error = "SMTP connection failed"
        distribution.mark_as_failed(error)
        assert distribution.email_status == "failed"
        assert distribution.email_error_message == error

    def test_record_download(self, team, packet):
        """Test recording a download."""
        distribution = PacketDistribution.objects.create(packet=packet, team=team)
        username = "testuser"
        distribution.record_download(username)

        assert distribution.download_count == 1
        assert distribution.downloaded_by == username
        assert distribution.downloaded_at is not None
        assert distribution.last_downloaded_at is not None

        # Record second download
        distribution.record_download("testuser2")
        assert distribution.download_count == 2
        assert distribution.downloaded_by == "testuser2"

    def test_a_download_keeps_the_first_download_time_and_moves_the_last(self, team, packet):
        distribution = PacketDistribution.objects.create(packet=packet, team=team)
        first = timezone.now() - timedelta(hours=1)
        PacketDistribution.objects.filter(pk=distribution.pk).update(downloaded_at=first, updated_at=first)

        distribution.record_download("team01")

        assert distribution.downloaded_at == first
        assert distribution.last_downloaded_at > first
        assert distribution.updated_at == distribution.last_downloaded_at

    @pytest.mark.parametrize(
        ("mark", "status"),
        [(lambda d: d.mark_as_failed("bounced"), "failed"), (lambda d: d.mark_as_sent("team01@example.edu"), "sent")],
        ids=["failed", "sent"],
    )
    def test_a_status_written_from_a_stale_row_keeps_a_download_recorded_since(self, team, packet, mark, status):
        distribution = PacketDistribution.objects.create(packet=packet, team=team)
        PacketDistribution.objects.get(pk=distribution.pk).record_download("team01")

        mark(distribution)

        distribution.refresh_from_db()
        assert (distribution.email_status, distribution.download_count, distribution.downloaded_by) == (
            status,
            1,
            "team01",
        )


@pytest.fixture
def counted_packet(packet):
    """A sent packet whose six teams give every count a different value: 6 teams, 1 pending, 2 sent, 3 failed and
    4 downloaded."""
    rows = [("pending", False), ("sent", True), ("sent", True), ("failed", True), ("failed", True), ("failed", False)]
    for number, (status, downloaded) in enumerate(rows, start=1):
        team = Team.objects.create(team_number=number, team_name=f"Team {number:02d}", is_active=True)
        PacketDistribution.objects.create(
            packet=packet,
            team=team,
            email_status=status,
            email_sent_at=timezone.now() if status == "sent" else None,
            downloaded_at=timezone.now() if downloaded else None,
        )
    packet.status = "completed"
    packet.save()
    return packet


@pytest.mark.django_db
class TestDistributionStats:
    def test_the_packet_page_shows_each_count(self, counted_packet, gold_team_user):
        client = Client()
        client.force_login(gold_team_user)

        content = client.get(reverse("packet_detail", args=[counted_packet.id])).content.decode()

        spans = {text.strip() for text in re.findall(r">([^<>]*)</span>", content)}
        assert {"6 teams", "2 accepted at least once", "1 pending", "3 latest failed", "4 downloaded"} <= spans

    def test_the_packet_history_shows_each_count(self, counted_packet, gold_team_user):
        client = Client()
        client.force_login(gold_team_user)

        content = " ".join(client.get(reverse("packets_list")).content.decode().split())

        assert "6 teams, 4 downloaded" in content
        assert "2 accepted at least once" in content
        assert "1 pending" in content
        assert "3 latest failed" in content
