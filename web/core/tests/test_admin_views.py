"""Tests for admin views (competition, teams, helpers, broadcast).

These tests verify that admin views render correctly and catch template errors.
"""

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from registration.models import Event, School, Season

from core.models import AuditLog, QueuedTask
from core.queued_tasks import SetupTeamInfrastructure, SyncMemberRoles
from core.tests.roles import role_user
from team.models import DiscordLink, Team

pytestmark = pytest.mark.django_db


def _check_access_denied(response) -> bool:
    """Check if response indicates access denied (soft 200 with error message)."""
    content_lower = response.content.lower()
    return b"access denied" in content_lower or b"you do not have permission" in content_lower


class TestAdminCompetitionView:
    """Test admin competition management view."""

    def test_unauthenticated_redirects_to_login(self, unauthenticated_client):
        """Unauthenticated users should be redirected to login."""
        response = unauthenticated_client.get(reverse("admin_competition"))
        assert response.status_code == 302
        assert "/accounts/" in response.url or "login" in response.url

    @pytest.mark.parametrize(
        "user_fixture",
        [
            "blue_team_user",
            "red_team_user",
            "white_team_user",
            "orange_team_user",
            "ticketing_support_user",
            "ticketing_admin_user",
        ],
    )
    def test_unauthorized_roles_denied(self, user_fixture, request):
        """Non-gold/admin users get the 403 from @require_permission."""
        user = request.getfixturevalue(user_fixture)
        client = Client()
        client.force_login(user)
        response = client.get(reverse("admin_competition"))
        assert response.status_code == 403, f"{user_fixture} should be refused"

    @pytest.mark.parametrize("user_fixture", ["gold_team_user", "admin_user"])
    def test_authorized_roles_allowed(self, user_fixture, request):
        """Gold team and admin users should access competition management."""
        user = request.getfixturevalue(user_fixture)
        client = Client()
        client.force_login(user)
        response = client.get(reverse("admin_competition"))
        assert response.status_code == 200
        assert not _check_access_denied(response), f"{user_fixture} should have access"

    @pytest.mark.parametrize("user_fixture", ["gold_team_user", "admin_user"])
    def test_template_renders_without_error(self, user_fixture, request):
        """Verify template renders completely without template errors."""
        user = request.getfixturevalue(user_fixture)
        client = Client()
        client.force_login(user)
        response = client.get(reverse("admin_competition"))
        assert response.status_code == 200
        assert b'id="event-panel"' in response.content


class TestAdminTeamsView:
    """Test admin teams management view."""

    def test_unauthenticated_redirects_to_login(self, unauthenticated_client):
        """Unauthenticated users should be redirected to login."""
        response = unauthenticated_client.get(reverse("admin_teams"))
        assert response.status_code == 302
        assert "/accounts/" in response.url or "login" in response.url

    @pytest.mark.parametrize(
        "user_fixture",
        [
            "blue_team_user",
            "red_team_user",
            "white_team_user",
            "orange_team_user",
            "ticketing_support_user",
            "ticketing_admin_user",
        ],
    )
    def test_unauthorized_roles_denied(self, user_fixture, request):
        """Non-gold/admin users get the 403 from @require_permission."""
        user = request.getfixturevalue(user_fixture)
        client = Client()
        client.force_login(user)
        response = client.get(reverse("admin_teams"))
        assert response.status_code == 403, f"{user_fixture} should be refused"

    @pytest.mark.parametrize("user_fixture", ["gold_team_user", "admin_user"])
    def test_authorized_roles_allowed(self, user_fixture, request):
        """Gold team and admin users should access teams management."""
        user = request.getfixturevalue(user_fixture)
        client = Client()
        client.force_login(user)
        response = client.get(reverse("admin_teams"))
        assert response.status_code == 200
        assert not _check_access_denied(response), f"{user_fixture} should have access"


class TestAdminTeamDetailView:
    """Test admin team detail view."""

    @pytest.fixture
    def test_team(self, db):
        """Create a test team for detail view tests."""
        team, _ = Team.objects.get_or_create(
            team_number=1,
            defaults={"team_name": "Team 01", "is_active": True},
        )
        return team

    @pytest.mark.parametrize("user_fixture", ["gold_team_user", "admin_user"])
    def test_team_detail_renders(self, user_fixture, request, test_team):
        """Verify team detail page renders without template errors."""
        user = request.getfixturevalue(user_fixture)
        client = Client()
        client.force_login(user)
        response = client.get(reverse("admin_team_detail", kwargs={"team_number": test_team.team_number}))
        assert response.status_code == 200
        assert not _check_access_denied(response)

    def test_team_detail_shows_the_group_the_portal_reads(self, admin_user):
        Team.objects.create(team_number=12, team_name="Team 12", authentik_group="Renamed_Group")
        client = Client()
        client.force_login(admin_user)
        response = client.get(reverse("admin_team_detail", kwargs={"team_number": 12}))
        assert b"Renamed_Group" in response.content
        assert b"WCComps_BlueTeam12" not in response.content

    def test_nonexistent_team_returns_error(self, admin_user):
        """Requesting nonexistent team should return error page."""
        client = Client()
        client.force_login(admin_user)
        response = client.get(reverse("admin_team_detail", kwargs={"team_number": 999}))
        assert response.status_code == 404
        assert b"not found" in response.content.lower()


@pytest.mark.parametrize("state", [Event.RosterState.FROZEN, Event.RosterState.LEGACY])
@pytest.mark.parametrize("route", ["single", "bulk"])
def test_locked_roster_blocks_activation_only_for_unassigned_slots(client, admin_user, route, state):
    client.force_login(admin_user)
    assigned = Team.objects.create(team_number=1, team_name="Assigned slot", is_active=False)
    unassigned = Team.objects.create(team_number=2, team_name="Unassigned slot", is_active=False)
    season = Season.objects.create(name="Example season", year=2026)
    event = Event.objects.create(
        season=season,
        name="Example event",
        event_type="invitational",
        date=timezone.localdate(),
        is_active=True,
        roster_state=state,
    )
    event.team_assignments.create(team=assigned, school=School.for_name("Example School"))

    def activate(team, *, mixed=False):
        if route == "single":
            return client.post(reverse("admin_team_action", args=[team.team_number]), {"action": "activate"})
        numbers = "1,2" if mixed else str(team.team_number)
        return client.post(reverse("admin_teams_bulk_action"), {"action": "activate", "team_numbers": numbers})

    response = activate(unassigned, mixed=True)
    assert response.status_code == 400
    assert response.json()["error"] == "Cannot activate team slots 02: no school is assigned in the open event."
    assert not Team.objects.filter(is_active=True).exists()
    assert not AuditLog.objects.exists()
    assert not QueuedTask.objects.filter(task_type=SyncMemberRoles.task_type).exists()

    assert activate(assigned).status_code == 200
    assigned.refresh_from_db()
    assert assigned.is_active


@pytest.mark.parametrize(("role", "allowed"), [("admin", True), ("gold_team", True), ("blue_team", False)])
@pytest.mark.parametrize("bulk", [False, True])
def test_activation_actions_keep_selection_attribution_and_role_sync(client, role, allowed, bulk, monkeypatch):
    actor = role_user(role)
    client.force_login(actor)
    for number in (7, 8, 9):
        team = Team.objects.create(team_number=number, team_name=f"Team {number}")
        DiscordLink.objects.create(team=team, user=actor, discord_id=number, discord_username=f"member-{number}")
    DiscordLink.objects.create(team=team, user=actor, discord_id=10, discord_username="former", is_active=False)
    if bulk:
        url = reverse("admin_teams_bulk_action")
        data = {"action": "deactivate", "team_numbers": "8-9,8"}
        selected = [8, 9]
    else:
        monkeypatch.setattr("core.authentik_utils.MAX_TEAMS", 7)
        monkeypatch.setattr("team.models.MAX_TEAMS", 7)
        url = reverse("admin_team_action", args=[9])
        data = {"action": "deactivate"}
        selected = [9]

    response = client.post(url, data)

    tasks = QueuedTask.objects.filter(task_type=SyncMemberRoles.task_type, status="pending")
    if not allowed:
        assert response.status_code == 403
        assert Team.objects.filter(team_number__in=(7, 8, 9), is_active=True).count() == 3
        assert not tasks.exists()
        assert not AuditLog.objects.exists()
        return

    assert response.status_code == 200
    assert list(Team.objects.filter(is_active=False).values_list("team_number", flat=True)) == selected
    assert sorted(task.typed_payload().discord_id for task in tasks) == selected
    audit = AuditLog.objects.get(action="teams_deactivated" if bulk else "team_deactivated")
    assert audit.admin_user == actor.username
    assert audit.target_id == (0 if bulk else 9)
    assert audit.details == ({"team_numbers": selected, "updated_count": 2} if bulk else {"team_name": "Team 9"})

    again = client.post(url, data)
    assert again.json() == {"success": True, "message": "No teams changed."}
    assert sorted(task.typed_payload().discord_id for task in tasks.all()) == selected
    assert AuditLog.objects.filter(action=audit.action).count() == 1
    if bulk:
        client.post(url, {"action": "deactivate", "team_numbers": "7-9"})
        assert AuditLog.objects.latest("pk").details == {"team_numbers": [7], "updated_count": 1}
        assert sorted(task.typed_payload().discord_id for task in tasks.all()) == [7, 8, 9]


@pytest.mark.parametrize("active", [False, True])
def test_django_admin_repairs_team_names_without_editing_activation(admin_client, active):
    team = Team.objects.create(team_number=1, team_name="Old Name", is_active=active)
    url = reverse("admin:team_team_change", args=[team.pk])
    form = admin_client.get(url).context["adminform"].form
    assert "is_active" not in form.fields
    data = {"team_number": 1, "team_name": "New Name", "authentik_group": "NewGroup"}
    if not active:
        data["is_active"] = "on"

    assert admin_client.post(url, data).status_code == 302
    team.refresh_from_db()
    assert (team.team_name, team.authentik_group, team.is_active) == ("New Name", "NewGroup", active)


def test_django_admin_creates_new_slots_inactive(admin_client):
    response = admin_client.post(
        reverse("admin:team_team_add"),
        {"team_number": 1, "team_name": "New Slot", "authentik_group": "NewGroup", "is_active": "on"},
    )
    assert response.status_code == 302
    assert not Team.objects.get(team_number=1).is_active


@pytest.mark.parametrize(("role", "allowed"), [("admin", True), ("gold_team", True), ("blue_team", False)])
def test_recreate_queues_each_selected_team_and_audits_only_for_ops(client, role, allowed):
    actor = role_user(role)
    client.force_login(actor)
    for number in (7, 8, 9, 10):
        Team.objects.create(team_number=number, team_name=f"Team {number}")
    response = client.post(reverse("admin_teams_bulk_action"), {"action": "recreate", "team_numbers": "7,8-9,8"})
    tasks = QueuedTask.objects.filter(task_type=SetupTeamInfrastructure.task_type).order_by("id")
    audits = AuditLog.objects.filter(action="teams_recreate_requested")

    if not allowed:
        assert response.status_code == 403
        assert not tasks.exists()
        assert not audits.exists()
        return

    assert response.status_code == 200
    assert response.json()["success"]
    assert [(task.status, task.typed_payload()) for task in tasks] == [
        ("pending", SetupTeamInfrastructure(team_number=number, recreate=True)) for number in (7, 8, 9)
    ]
    audit = audits.get()
    assert audit.admin_user == actor.username
    assert audit.details["team_numbers"] == [7, 8, 9]


def test_large_rebuild_results_fit_the_request_line_and_exclude_other_batches(client, gold_team_user, monkeypatch):
    client.force_login(gold_team_user)
    monkeypatch.setattr("core.authentik_utils.MAX_TEAMS", 500)
    url = reverse("admin_teams_bulk_action")
    client.post(url, {"action": "recreate", "team_numbers": "1"})
    response = client.post(url, {"action": "recreate", "team_numbers": "1-500"})
    status_url = response.json()["status_url"]
    assert len(f"GET {status_url} HTTP/1.1") <= 4094
    results = client.get(status_url)
    assert results.content.count(b": Pending") == 500
    assert b"Team 500: Pending" in results.content


def test_gold_can_follow_a_rebuild_for_an_existing_team_above_the_new_limit(client, gold_team_user, monkeypatch):
    client.force_login(gold_team_user)
    Team.objects.create(team_number=8, team_name="Team 08")
    monkeypatch.setattr("core.authentik_utils.MAX_TEAMS", 7)
    response = client.post(reverse("admin_team_action", args=[8]), {"action": "recreate_channels"})
    task = QueuedTask.objects.get(task_type=SetupTeamInfrastructure.task_type)
    assert task.typed_payload() == SetupTeamInfrastructure(team_number=8, recreate=True)
    task.status = "failed"
    task.error_message = "Missing permission"
    task.save()
    result = client.get(response.json()["status_url"])
    assert b"Team 8: Failed" in result.content
    assert b"Missing permission" in result.content


class TestAdminBroadcastView:
    """Test admin broadcast view."""

    def test_unauthenticated_redirects_to_login(self, unauthenticated_client):
        """Unauthenticated users should be redirected to login."""
        response = unauthenticated_client.get(reverse("admin_broadcast"))
        assert response.status_code == 302
        assert "/accounts/" in response.url or "login" in response.url

    @pytest.mark.parametrize(
        "user_fixture",
        [
            "blue_team_user",
            "red_team_user",
            "white_team_user",
            "orange_team_user",
            "ticketing_support_user",
            "ticketing_admin_user",
        ],
    )
    def test_unauthorized_roles_denied(self, user_fixture, request):
        """Non-gold/admin users get the 403 from @require_permission."""
        user = request.getfixturevalue(user_fixture)
        client = Client()
        client.force_login(user)
        response = client.get(reverse("admin_broadcast"))
        assert response.status_code == 403, f"{user_fixture} should be refused"

    @pytest.mark.parametrize("user_fixture", ["gold_team_user", "admin_user"])
    def test_authorized_roles_allowed(self, user_fixture, request):
        """Gold team and admin users should access broadcast."""
        user = request.getfixturevalue(user_fixture)
        client = Client()
        client.force_login(user)
        response = client.get(reverse("admin_broadcast"))
        assert response.status_code == 200
        assert not _check_access_denied(response), f"{user_fixture} should have access"


class TestAdminSyncRolesView:
    """Test admin sync roles view."""

    def test_unauthenticated_redirects_to_login(self, unauthenticated_client):
        """Unauthenticated users should be redirected to login."""
        response = unauthenticated_client.get(reverse("admin_sync_roles"))
        assert response.status_code == 302
        assert "/accounts/" in response.url or "login" in response.url

    @pytest.mark.parametrize("user_fixture", ["gold_team_user", "admin_user"])
    def test_authorized_roles_allowed(self, user_fixture, request):
        """Gold team and admin users should access sync roles."""
        user = request.getfixturevalue(user_fixture)
        client = Client()
        client.force_login(user)
        response = client.get(reverse("admin_sync_roles"))
        assert response.status_code == 200
        assert not _check_access_denied(response), f"{user_fixture} should have access"
