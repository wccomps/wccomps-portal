"""Tests for ticket CSV export and model-admin permissions."""

import csv
import io

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.test import RequestFactory
from django.urls import reverse

from team.models import Team
from ticketing.admin import CommentRateLimitAdmin, TicketAdmin
from ticketing.models import CommentRateLimit, Ticket, TicketCategory, TicketHistory

pytestmark = pytest.mark.django_db


@pytest.fixture
def team(db: object) -> Team:
    """Create a test team."""
    return Team.objects.create(team_number=5, team_name="Test Team", is_active=True)


@pytest.fixture
def ticket_admin() -> TicketAdmin:
    """Create a TicketAdmin instance."""
    return TicketAdmin(Ticket, AdminSite())


@pytest.fixture
def ticket(team: Team) -> Ticket:
    """Create a test ticket."""
    return Ticket.objects.create(
        ticket_number="T005-001",
        team=team,
        category=TicketCategory.objects.get(pk=6),
        title="Test ticket",
        status="open",
    )


@pytest.mark.parametrize("model", ("ticket", "tickethistory"))
def test_admin_cannot_create_or_erase_tickets_and_their_history(client, admin_user, ticket, model):
    history = TicketHistory.objects.create(ticket=ticket, action="created")
    obj = ticket if model == "ticket" else history
    prefix = f"admin:ticketing_{model}"
    client.force_login(admin_user)

    assert client.post(reverse(f"{prefix}_add"), {"ticket": ticket.pk}).status_code == 403
    assert client.post(reverse(f"{prefix}_delete", args=[obj.pk]), {"post": "yes"}).status_code == 403
    client.post(
        reverse(f"{prefix}_changelist"),
        {"action": "delete_selected", "_selected_action": obj.pk, "post": "yes"},
    )
    assert Ticket.objects.filter(pk=ticket.pk).exists()
    assert TicketHistory.objects.filter(pk=history.pk, action="created").exists()
    if model == "tickethistory":
        response = client.post(reverse(f"{prefix}_change", args=[obj.pk]), {"action": "forged", "details": "{}"})
        assert response.status_code == 403


class TestTicketAdminExportCSV:
    """Test CSV export action."""

    def test_export_produces_valid_csv(self, ticket_admin: TicketAdmin, admin_user: User, ticket: Ticket) -> None:
        """Export action should produce valid CSV with correct headers and data."""
        request = RequestFactory().post("/admin/ticketing/ticket/")
        request.user = admin_user

        response = ticket_admin.export_as_csv(request, Ticket.objects.all())

        assert response["Content-Type"] == "text/csv"
        assert "tickets.csv" in response["Content-Disposition"]

        content = response.content.decode("utf-8")
        reader = csv.reader(io.StringIO(content))
        rows = list(reader)

        # Header row
        assert rows[0][0] == "Ticket Number"
        assert len(rows[0]) == 15

        # Data row
        assert rows[1][0] == "T005-001"
        assert rows[1][1] == "Test Team"
        assert rows[1][2] == "5"

    def test_export_handles_unresolved_ticket(
        self, ticket_admin: TicketAdmin, admin_user: User, ticket: Ticket
    ) -> None:
        """Export should handle tickets with no resolved_at gracefully."""
        request = RequestFactory().post("/admin/ticketing/ticket/")
        request.user = admin_user

        response = ticket_admin.export_as_csv(request, Ticket.objects.all())
        content = response.content.decode("utf-8")
        reader = csv.reader(io.StringIO(content))
        rows = list(reader)

        # Resolved At column should be empty string
        assert rows[1][13] == ""

    def test_export_empty_queryset(self, ticket_admin: TicketAdmin, admin_user: User, db: object) -> None:
        """Export with no tickets should produce only headers."""
        request = RequestFactory().post("/admin/ticketing/ticket/")
        request.user = admin_user

        response = ticket_admin.export_as_csv(request, Ticket.objects.none())
        content = response.content.decode("utf-8")
        reader = csv.reader(io.StringIO(content))
        rows = list(reader)

        assert len(rows) == 1  # header only


class TestCommentRateLimitAdmin:
    """Test CommentRateLimit admin restrictions."""

    def test_add_permission_denied(self, admin_user: User) -> None:
        """Manual creation of rate limit entries should be blocked."""
        rate_limit_admin = CommentRateLimitAdmin(CommentRateLimit, AdminSite())
        request = RequestFactory().get("/admin/ticketing/commentratelimit/add/")
        request.user = admin_user

        assert rate_limit_admin.has_add_permission(request) is False


def test_audit_log_is_read_only_in_admin():
    from django.contrib.admin.sites import AdminSite
    from django.test import RequestFactory

    from core.admin import AuditLogAdmin
    from core.models import AuditLog

    model_admin = AuditLogAdmin(AuditLog, AdminSite())
    request = RequestFactory().get("/")
    assert not model_admin.has_add_permission(request)
    assert not model_admin.has_change_permission(request)
    assert not model_admin.has_delete_permission(request)
