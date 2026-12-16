"""Tests for packet services."""

from unittest.mock import patch

from django.test import TestCase
from registration.models import Event, School

from core.models import AuditLog, QueuedTask
from team.models import SchoolInfo, Team

from ..models import Packet, PacketDistribution
from ..services import PacketDistributionService, begin_distribution, packet_resend_token


class PacketDistributionServiceTestCase(TestCase):
    """Test PacketDistributionService."""

    def setUp(self):
        """Create test data."""
        self.service = PacketDistributionService()

        from datetime import date

        from registration.models import Season

        season = Season.objects.create(name="2026", year=2026, is_active=True)
        self.event = Event.objects.create(
            season=season, name="Inv", event_type="invitational", date=date(2026, 10, 3), is_active=True
        )

        for i in range(1, 4):
            team = Team.objects.create(
                team_number=i,
                team_name=f"Team {i}",
                authentik_group=f"WCComps_BlueTeam{i:02d}",
                is_active=True,
            )
            SchoolInfo.objects.create(
                team=team,
                school=School.for_name(f"School {i}"),
                contact_email=f"team{i}@example.com",
                password=f"TestPass{i}!",
            )

        self.packet = Packet.objects.create(
            title="Test Packet",
            file_data=b"test file content",
            filename="test.pdf",
            mime_type="application/pdf",
            file_size=100,
            uploaded_by="testuser",
            status="draft",
            send_via_email=True,
            web_access_enabled=True,
        )

    def test_create_distributions_for_teams(self):
        """Test creating distributions for all teams."""
        created = begin_distribution(self.packet)

        self.assertEqual(len(created), 3)
        self.assertEqual(PacketDistribution.objects.count(), 3)

        # Verify distributions created for all teams
        for i in range(1, 4):
            team = Team.objects.get(team_number=i)
            dist = PacketDistribution.objects.get(packet=self.packet, team=team)
            self.assertEqual(dist.email_status, "pending")

    def resend(self, team, *, primary="team1@example.com", secondary=""):
        return self.service.resend_to_team(
            self.packet,
            team,
            primary,
            secondary,
            review_token=packet_resend_token(self.packet, team, team.school_info),
        )

    @patch("packets.services.enable_team_account")
    @patch("packets.services.EmailMultiAlternatives")
    def test_send_packet_email(self, mock_email_class, _enable):
        """Test sending packet email."""
        team = Team.objects.get(team_number=1)
        begin_distribution(self.packet)
        distribution = self.packet.distributions.get(team=team)
        mock_email = mock_email_class.return_value
        mock_email.send.return_value = 1

        self.assertIsNone(self.resend(team))

        # Verify packet was attached
        mock_email.attach.assert_called_once_with("test.pdf", b"test file content", "application/pdf")

        # Verify email was sent
        mock_email.send.assert_called_once_with(fail_silently=False)

        # Verify distribution was marked as sent
        distribution.refresh_from_db()
        self.assertEqual(distribution.email_status, "sent")
        self.assertEqual(distribution.email_sent_to, "team1@example.com")
        self.assertIn("TestPass1!", mock_email_class.call_args.kwargs["body"])

    @patch("packets.services.enable_team_account")
    @patch("packets.services.EmailMultiAlternatives")
    def test_send_packet_email_includes_secondary_email(self, mock_email_class, _enable):
        """Both primary and secondary emails on SchoolInfo receive the packet email."""
        team = Team.objects.get(team_number=1)
        begin_distribution(self.packet)
        distribution = self.packet.distributions.get(team=team)
        mock_email_class.return_value.send.return_value = 1

        self.assertIsNone(self.resend(team, secondary="coach1@example.com"))

        self.assertEqual(mock_email_class.call_args.kwargs["to"], ["team1@example.com", "coach1@example.com"])
        distribution.refresh_from_db()
        self.assertEqual(distribution.email_sent_to, "team1@example.com, coach1@example.com")

    @patch("packets.services.EmailMultiAlternatives")
    def test_stream_distribute_packet_skips_emails_when_send_via_email_false(self, mock_email_class):
        """A web-only release creates distribution records without sending email."""
        import json

        self.packet.send_via_email = False
        self.packet.save(update_fields=["send_via_email"])

        lines = list(self.service.stream_distribute_packet(self.packet))
        done = json.loads(lines[-1])
        self.assertTrue(done["success"])
        self.assertEqual(done["message"], "Packet released for 3 teams.")
        mock_email_class.assert_not_called()
        self.packet.refresh_from_db()
        self.assertEqual(self.packet.status, "completed")
        self.assertEqual(PacketDistribution.objects.filter(packet=self.packet, email_status="pending").count(), 3)

    @patch("packets.services.enable_team_account")
    @patch("packets.services.EmailMultiAlternatives")
    def test_send_packet_email_with_team_extras(self, mock_email_class, _enable):
        """Test that per-team extras are passed to email context."""
        self.packet.team_extras = {
            "1": {"api_key": "sk-test-key", "max_spend_usd": "100"},
            "2": {"api_key": "sk-other-key", "max_spend_usd": "200"},
        }
        self.packet.save()

        team = Team.objects.get(team_number=1)
        begin_distribution(self.packet)
        distribution = self.packet.distributions.get(team=team)
        mock_email = mock_email_class.return_value
        mock_email.send.return_value = 1

        self.assertIsNone(self.resend(team))

        mock_email.send.assert_called_once_with(fail_silently=False)
        self.assertIn("sk-test-key", mock_email_class.call_args.kwargs["body"])
        self.assertNotIn("sk-other-key", mock_email_class.call_args.kwargs["body"])
        distribution.refresh_from_db()
        self.assertEqual(distribution.email_status, "sent")

    @patch("packets.services.EmailMultiAlternatives")
    def test_first_send_sets_the_password_and_later_sends_reuse_it(self, mock_email_class):
        """The packet carries the team's credentials: a resend or test email must not change them."""
        team = Team.objects.get(team_number=1)
        SchoolInfo.objects.filter(team=team).update(password="")
        begin_distribution(self.packet)
        mock_email_class.return_value.send.return_value = 1

        with patch("core.authentik_utils.AuthentikManager") as cls:
            manager = cls.return_value.__enter__.return_value
            manager.find_user.return_value = {"pk": 5, "username": "team01", "uid": "sub-01"}
            self.assertIsNone(self.resend(team))
            self.service.send_test_packet_email(self.packet, team, "gold@example.com")

        manager.set_password.assert_called_once()
        password = manager.set_password.call_args.args[1]
        self.assertEqual(SchoolInfo.objects.get(team=team).password, password)
        for call in mock_email_class.call_args_list:
            self.assertIn(password, call.kwargs["body"])
        row = AuditLog.objects.get(action="team_password_set")
        self.assertEqual(
            (row.admin_user, row.target_entity, row.target_id, row.details),
            ("packet distribution", "team", 1, {"password_set": True, "error": None}),
        )

    @patch("packets.services.EmailMultiAlternatives")
    def test_a_packet_send_leaves_sessions_and_the_ops_channel_alone(self, mock_email_class):
        team = Team.objects.get(team_number=1)
        SchoolInfo.objects.filter(team=team).update(password="")
        begin_distribution(self.packet)
        mock_email_class.return_value.send.return_value = 1

        with patch("core.authentik_utils.AuthentikManager") as cls:
            manager = cls.return_value.__enter__.return_value
            manager.find_user.return_value = {"pk": 5, "username": "team01", "uid": "sub-01"}
            self.assertIsNone(self.resend(team))

        manager.user_sessions.assert_not_called()
        manager.end_sessions.assert_not_called()
        self.assertFalse(QueuedTask.objects.filter(task_type="log_to_channel").exists())

    @patch("packets.services.EmailMultiAlternatives")
    def test_failed_password_set_sends_nothing(self, mock_email_class):
        team = Team.objects.get(team_number=1)
        SchoolInfo.objects.filter(team=team).update(password="")
        begin_distribution(self.packet)

        with patch("core.authentik_utils.AuthentikManager") as cls:
            cls.return_value.__enter__.return_value.find_user.return_value = None
            self.assertIn("Ask a Portal admin to check the audit log.", self.resend(team))

        mock_email_class.return_value.send.assert_not_called()
        row = AuditLog.objects.get(action="team_password_set", target_id=1)
        self.assertEqual(row.details, {"password_set": False, "error": "User team01 not found"})
        self.assertEqual(SchoolInfo.objects.get(team=team).password, "")

    @patch("packets.services.EmailMultiAlternatives")
    def test_team_without_school_info_fails_clearly(self, mock_email_class):
        team = Team.objects.get(team_number=1)
        begin_distribution(self.packet)
        token = packet_resend_token(self.packet, team, team.school_info)
        SchoolInfo.objects.filter(team=team).delete()

        self.assertIn(
            "Team 1 has no school on file",
            self.service.resend_to_team(self.packet, team, "team1@example.com", review_token=token),
        )
        with self.assertRaisesMessage(ValueError, "Team 1 has no school info; import the school list first"):
            self.service.send_test_packet_email(self.packet, team, "gold@example.com")

        mock_email_class.return_value.send.assert_not_called()
