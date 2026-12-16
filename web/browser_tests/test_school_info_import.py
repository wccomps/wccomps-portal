"""Importing school info from a CSV: upload shows a preview, confirm creates the rows."""

import pytest
from django.urls import reverse

from core.tests.roles import role_user

from .conftest import create_session_context

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]

CSV = "school_name,contact_email\nExample University,coach@example.edu\n"


def test_replace_previews_and_replaces_the_prior_roster_for_an_existing_event(live_server, pw_browser, tmp_path):
    from datetime import date

    from registration.models import Event, Season
    from registration.services import set_team_school

    from team.models import SchoolInfo, Team

    season = Season.objects.create(name="2026", year=2026, is_active=True)
    event = Event.objects.create(season=season, name="Invitational", event_type="invitational", date=date(2026, 10, 3))
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=False)
    Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(team, "Prior School", contact_email="prior@example.edu")
    csv_file = tmp_path / "schools.csv"
    csv_file.write_text(CSV)
    user = role_user("gold_team")
    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()
    try:
        page.goto(f"{live_server.url}{reverse('registration_event_detail', args=[event.pk])}")
        page.get_by_role("link", name="Import schools from CSV").click()
        assert page.locator("select[name=event]").input_value() == str(event.pk)
        page.set_input_files("#id_csv_file", str(csv_file))
        page.get_by_role("button", name="Upload and Preview").click()
        page.wait_for_load_state("networkidle")
        assert page.get_by_text("Example University").first.is_visible(), page.content()[:2000]
        assert page.get_by_text("Replaces the 1 existing school record(s).").is_visible()
        assert page.get_by_text("Activates team(s) 1.", exact=True).is_visible()
        assert page.get_by_text("Deactivates team(s) 2.", exact=True).is_visible()
        assert SchoolInfo.objects.get().school_name == "Prior School"

        page.get_by_role("button", name="Confirm and Import").click()
        page.wait_for_load_state("networkidle")
        assert SchoolInfo.objects.get().school_name == "Example University"
        assert page.get_by_text("Deactivated: 1 team(s)").is_visible()
        assert list(Team.objects.filter(is_active=True).values_list("team_number", flat=True)) == [1]
        assert Event.objects.get(pk=event.pk).is_active
    finally:
        context.close()


def test_add_mode_adds_a_late_school_and_keeps_the_list(live_server, pw_browser, tmp_path):
    from datetime import date

    from registration.models import Event, Season
    from registration.services import set_team_school

    from team.models import SchoolInfo, Team

    season = Season.objects.create(name="2026", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Invitational", event_type="invitational", date=date(2026, 10, 3), is_active=True
    )
    first, _ = Team.objects.get_or_create(team_number=1, defaults={"team_name": "Team 01", "is_active": True})
    Team.objects.get_or_create(team_number=2, defaults={"team_name": "Team 02", "is_active": False})
    set_team_school(first, "School One", contact_email="one@example.edu")
    Team.objects.create(team_number=3, team_name="Team 03", is_active=True)
    csv_file = tmp_path / "late.csv"
    csv_file.write_text("school_name,contact_email\nSchool One,one@example.edu\nSchool Two,two@example.edu\n")
    user = role_user("gold_team")
    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()
    try:
        page.goto(f"{live_server.url}/ops/school-info/import/")
        page.select_option("select[name=event]", str(event.pk))
        page.check("input[name=mode][value=add]")
        page.set_input_files("#id_csv_file", str(csv_file))
        page.get_by_role("button", name="Upload and Preview").click()
        page.wait_for_load_state("networkidle")
        assert page.get_by_text("Already on the list, skipped: School One").is_visible(), page.content()[:2000]

        page.get_by_role("button", name="Confirm and Import").click()
        page.wait_for_load_state("networkidle")
        assert page.get_by_text("Added 1 school(s).").is_visible()
        assert list(Team.objects.filter(is_active=True).values_list("team_number", flat=True)) == [1, 2, 3]
        assert dict(SchoolInfo.objects.values_list("team__team_number", "school__name")) == {
            1: "School One",
            2: "School Two",
        }
    finally:
        context.close()


@pytest.mark.parametrize("prior_list", [False, True], ids=["empty", "explicitly-clear-prior-list"])
def test_gold_opens_an_event_and_builds_a_roster_without_csv(live_server, pw_browser, prior_list):
    from datetime import date

    from registration.models import Event, RegistrationContact, RegistrationEventEnrollment, Season, TeamRegistration
    from registration.services import set_team_school

    from core.models import CompetitionConfig, QueuedTask
    from team.models import Team

    season = Season.objects.create(name="2026", year=2026, is_active=True)
    event = Event.objects.create(season=season, name="Invitational", event_type="invitational", date=date(2026, 10, 3))
    registration = TeamRegistration.objects.create(school_name="Example University", status="approved")
    RegistrationContact.objects.create(registration=registration, role="captain", name="Captain", email="c@example.edu")
    RegistrationEventEnrollment.objects.create(registration=registration, event=event)
    first = Team.objects.create(team_number=1, team_name="Team 01")
    Team.objects.create(team_number=2, team_name="Team 02")
    if prior_list:
        set_team_school(first, "Prior School", contact_email="prior@example.edu")
    context = create_session_context(pw_browser, live_server, role_user("gold_team"))
    page = context.new_page()
    try:
        page.goto(f"{live_server.url}{reverse('registration_season_list')}")
        page.get_by_role("link", name="2026", exact=True).click()
        page.get_by_role("link", name="Invitational", exact=True).click()
        open_event = page.get_by_role("button", name="Open Event for Roster Setup")
        if prior_list:
            assert not open_event.is_visible()
            assert page.get_by_text("A school list already exists.", exact=False).is_visible()
            event_url = page.url
            page.get_by_role("link", name="Review School Information").click()
            assert page.get_by_text("Prior School", exact=True).is_visible()
            page.get_by_role("link", name="Clear All", exact=True).click()
            page.get_by_role("button", name="Clear All", exact=True).click()
            page.get_by_text("Cleared 1 school info record(s).").wait_for()
            page.goto(event_url)
        open_event.click()
        page.get_by_text("Event opened.", exact=False).wait_for()
        page.get_by_role("button", name="Assign Team Numbers (1)").click()
        assert event.team_assignments.get(registration=registration).school.name == "Example University"

        page.get_by_role("link", name="Add a school manually").click()
        page.get_by_role("textbox", name="School Name:", exact=True).fill("Example College")
        page.get_by_role("textbox", name="Contact Email:", exact=True).fill("coach@example.edu")
        page.get_by_role("button", name="Add School").click()
        page.get_by_text("Added Example College as Team", exact=False).wait_for()
        assert set(event.team_assignments.values_list("school__name", flat=True)) == {
            "Example University",
            "Example College",
        }
        assert Event.objects.open() == event
        assert not CompetitionConfig.get_config().applications_enabled
        assert QueuedTask.objects.get(task_type="reconcile_teams").payload["open_event_id"] == event.pk
    finally:
        context.close()
