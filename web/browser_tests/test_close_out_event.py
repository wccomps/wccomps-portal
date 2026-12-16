"""Close Out Event on the competition page: warnings, the typed confirmation, and the streamed steps; and the
rare actions under Advanced."""

from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from core.tests.roles import role_user

from .conftest import create_session_context

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


def _open_event_with_a_score():
    from registration.models import Event, Season
    from registration.services import set_team_school
    from scoring.models import InjectScore, ServiceScore

    from team.models import Team

    season = Season.objects.create(name="2026", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Invitational", event_type="invitational", date=date(2026, 10, 3), is_active=True
    )
    team, _ = Team.objects.get_or_create(team_number=1, defaults={"team_name": "Team 01", "is_active": True})
    set_team_school(team, "Example University", contact_email="coach@example.edu")
    ServiceScore.objects.create(team=team, service_points=Decimal(100))
    InjectScore.objects.create(team=team, inject_id="1", inject_name="Memo", points_awarded=Decimal(5))
    return event


@pytest.mark.parametrize("typed", ["nope", "yolo", "schools verified"])
def test_close_out_requires_typed_roster_review_then_streams_to_done(live_server, pw_browser, typed):
    from registration.services import SchoolChange, set_team_school

    from core.models import QueuedTask

    event = _open_event_with_a_score()
    user = role_user("gold_team")
    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()
    prompts = []

    def confirm(dialog):
        prompts.append(dialog.message)
        dialog.accept(typed)

    page.on("dialog", confirm)
    manager = MagicMock()
    manager.__enter__.return_value = manager
    manager.list_applications.return_value = []

    try:
        with patch("core.admin_views.competition.AuthentikManager", return_value=manager):
            page.goto(f"{live_server.url}/ops/admin/competition/")
            # The check loads after the page, with a link to where each item is finished
            page.get_by_role("link", name="1 inject grade is not approved.").wait_for()
            assert page.get_by_role(
                "link",
                name="No per-address scorecard history is available for this event.",
            ).is_visible()

            page.get_by_text("verify that the live scores belong to the school", exact=False).wait_for()
            reviewed = page.get_by_text("Example University (Team 1): Rank 1", exact=False)
            reviewed.wait_for()
            close_out = page.get_by_role("button", name="Close Out Event")

            if typed != "schools verified":
                # Setup queues tasks of its own (a team given a school gets its Nextcloud account reset)
                queued = set(QueuedTask.objects.values_list("pk", flat=True))
                close_out.click()
                assert reviewed.is_visible()
                assert close_out.is_enabled()
                event.refresh_from_db()
                assert event.is_active
                assert not event.results.exists()
                assert set(QueuedTask.objects.values_list("pk", flat=True)) == queued
                assert len(prompts) == 1 and 'Type "schools verified" to confirm:' in prompts[0]
                return

            team = event.team_assignments.get().team
            set_team_school(team, "Renamed University", contact_email="coach@example.edu", change=SchoolChange.RENAME)
            close_out.click()
            page.get_by_text("The Close Out preview changed.", exact=False).wait_for()
            event.refresh_from_db()
            assert event.is_active and not event.results.exists()
            page.get_by_role("button", name="Refresh Close Out Preview").click()
            page.get_by_text("Renamed University (Team 1): Rank 1", exact=False).wait_for()

            with page.expect_response(lambda r: r.url.endswith("/ops/admin/competition/action/")):
                close_out.click()
            page.get_by_text("Closed out Invitational:").wait_for()
            assert len(prompts) == 2
            for prompt in prompts:
                assert "the live scores belong to the school and team slot shown" in prompt
                assert "deletes live scores" in prompt and "Nextcloud can delete" in prompt
                assert 'Type "schools verified" to confirm:' in prompt

        event.refresh_from_db()
        assert not event.is_active and event.is_finalized
        result = event.results.get()
        assert (result.school.name, result.team_number) == ("Renamed University", 1)
        assert QueuedTask.objects.filter(task_type="reconcile_teams").count() == 1
    finally:
        context.close()


def test_gold_recovers_eventless_results_into_the_existing_event(live_server, pw_browser):
    from registration.models import Event, Season
    from registration.services import set_team_school
    from scoring.models import ServiceScore

    from team.models import Team

    season = Season.objects.create(name="2026", year=2026, is_active=True)
    target = Event.objects.create(season=season, name="Invitational", event_type="invitational", date=date(2026, 10, 3))
    Event.objects.create(
        season=season,
        name="Frozen",
        event_type="qualifier",
        date=date(2026, 9, 3),
        roster_state=Event.RosterState.FROZEN,
    )
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    set_team_school(team, "Example University", contact_email="coach@example.edu")
    score = ServiceScore.objects.create(team=team, service_points=Decimal(100))
    context = create_session_context(pw_browser, live_server, role_user("gold_team"))
    page = context.new_page()
    page.on("dialog", lambda dialog: dialog.accept("schools verified"))
    try:
        page.goto(f"{live_server.url}/ops/admin/competition/")
        event_played = page.get_by_label("Event played")
        close_out = page.get_by_role("button", name="Close Out Event")
        assert close_out.is_disabled() and event_played.input_value() == ""
        assert "Frozen" not in event_played.inner_text()

        with page.expect_response(lambda r: r.url.endswith("/ops/admin/competition/action/"), timeout=5000) as check:
            event_played.select_option(str(target.pk))
        assert check.value.json()["preview"]
        page.get_by_text("Example University (Team 1): Rank 1", exact=False).wait_for()
        score.service_points = Decimal(110)
        score.save(update_fields=["service_points"])
        close_out.click()
        page.get_by_text("The Close Out preview changed.", exact=False).wait_for()
        assert ServiceScore.objects.filter(pk=score.pk).exists() and not target.results.exists()

        page.get_by_role("button", name="Refresh Close Out Preview").click()
        page.get_by_text("Example University (Team 1): Rank 1", exact=False).wait_for()
        close_out.click()
        page.get_by_text("Closed out Invitational:", exact=False).wait_for()
        assert target.results.get().school.name == "Example University"
        assert not ServiceScore.objects.filter(pk=score.pk).exists()
    finally:
        context.close()


def test_a_failed_preview_blocks_close_out_without_breaking_the_page(live_server, pw_browser):
    _open_event_with_a_score()
    user = role_user("admin")
    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()
    manager = MagicMock()
    manager.__enter__.return_value = manager
    manager.list_applications.return_value = []

    try:
        with (
            patch("core.admin_views.competition.AuthentikManager", return_value=manager),
            patch("core.admin_views.competition.close_out_warnings", side_effect=RuntimeError("scoring broke")),
        ):
            page.goto(f"{live_server.url}/ops/admin/competition/")
            page.get_by_role("alert").get_by_text("Couldn't preview Close Out.").wait_for()
            assert page.get_by_role("button", name="Close Out Event").is_disabled()
            page.get_by_text("Advanced: reset team passwords, start the competition again").click()
            assert page.get_by_role("button", name="Start Competition Again").is_enabled()
    finally:
        context.close()


@pytest.mark.parametrize("locked", [True, False], ids=["locked-roster", "setup-roster"])
def test_cancel_event_under_advanced(live_server, pw_browser, locked):
    from registration.models import Event, Season
    from registration.services import set_team_school

    from team.models import Team

    season = Season.objects.create(name="2026", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Invitational", event_type="invitational", date=date(2026, 10, 3), is_active=True
    )
    team, _ = Team.objects.get_or_create(team_number=1, defaults={"team_name": "Team 01", "is_active": True})
    set_team_school(team, "Example University", contact_email="coach@example.edu")
    if locked:
        Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.FROZEN)
    user = role_user("admin")
    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()
    prompts: list[str] = []

    def confirm(dialog):
        prompts.append(dialog.message)
        dialog.accept("yolo")

    page.on("dialog", confirm)

    try:
        page.goto(f"{live_server.url}/ops/admin/competition/")
        cancel = page.get_by_role("button", name="Cancel Event", exact=True)
        assert not cancel.is_visible()
        page.get_by_text("Advanced: reset team passwords, cancel the event").click()
        explanation = " ".join(page.get_by_text("Cancelling Invitational", exact=False).inner_text().split())
        assert "A locked roster's team assignments stay with the event" in explanation
        assert "an unlocked roster's team assignments are removed" in explanation
        with page.expect_response(lambda r: r.url.endswith("/ops/admin/competition/action/")):
            cancel.click()
        page.get_by_text("Invitational cancelled. The school list stays.").wait_for()
        assert explanation in prompts[0]

        event.refresh_from_db()
        assert not event.is_active
        assert event.team_assignments.exists() == locked
    finally:
        context.close()


@pytest.mark.parametrize("typed", ["nope", "yolo"])
def test_clear_leftover_data_opens_under_advanced_and_needs_the_typed_word(live_server, pw_browser, typed):
    from team.models import Team
    from ticketing.models import Ticket

    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    Ticket.objects.create(ticket_number="T001-001", team=team, title="Left")
    user = role_user("admin")
    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()
    page.on("dialog", lambda dialog: dialog.accept(typed))

    try:
        page.goto(f"{live_server.url}/ops/admin/competition/")
        # The Leftover data section points at Advanced, which is open while Clear leftover data is next
        clear = page.get_by_role("button", name="Clear Leftover Data", exact=True)
        clear.wait_for()
        if typed == "yolo":
            with page.expect_response(lambda r: r.url.endswith("/ops/admin/competition/action/")):
                clear.click()
            page.get_by_text("Leftover data cleared.").wait_for()
            assert not Ticket.objects.exists()
        else:
            clear.click()
            page.wait_for_timeout(500)
            assert Ticket.objects.exists()
    finally:
        context.close()


@pytest.mark.parametrize("on_load", [True, False])
def test_a_link_to_advanced_opens_it(live_server, pw_browser, on_load):
    user = role_user("admin")
    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()
    reset = page.get_by_role("button", name="Reset Passwords")

    try:
        if on_load:
            page.goto(f"{live_server.url}/ops/admin/competition/#advanced")
        else:
            page.goto(f"{live_server.url}/ops/admin/competition/")
            assert page.locator("#advanced").is_hidden()
            page.evaluate("location.hash = 'advanced'")
        reset.wait_for()
    finally:
        context.close()


def test_a_blocking_problem_comes_first_and_the_warnings_never_say_go_ahead(live_server, pw_browser):
    from registration.models import EventTeamAssignment

    _open_event_with_a_score()
    EventTeamAssignment.objects.all().delete()
    user = role_user("admin")
    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()
    manager = MagicMock()
    manager.__enter__.return_value = manager
    manager.list_applications.return_value = []

    try:
        with patch("core.admin_views.competition.AuthentikManager", return_value=manager):
            page.goto(f"{live_server.url}/ops/admin/competition/")
            section = page.locator("#close-out")
            section.get_by_role("link", name="1 inject grade is not approved.").wait_for()
            text = section.inner_text()
            assert "has no schools on its list" in text
            assert text.index("has no schools on its list") < text.index("1 inject grade is not approved.")
            assert "Optional review" in text and "Nextcloud can delete" not in text
            assert "don't block" not in text
            assert page.get_by_role("button", name="Close Out Event").is_disabled()
    finally:
        context.close()
