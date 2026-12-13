"""Service sync matches Quotient's export and uptime series to portal teams by the number in the team name."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest.mock import MagicMock, Mock, patch

import httpx
import pytest
from django.core.cache import cache
from django.db import DatabaseError, connection
from django.test import Client
from django.urls import reverse
from quotient import client as client_module
from registration.models import Event, School
from registration.services import set_team_school

from core.models import AuditLog, CompetitionConfig
from core.services.competition import RunOutcome, run_competition
from core.team_accounts import TeamAccounts
from core.utils import Stepped
from scoring.calculator import compute_standings
from scoring.models import ScoringTemplate, ServiceDetail, ServiceScore
from scoring.quotient_sync import sync_service_scores
from scoring.scorecard import build_scorecard_context
from team.models import MAX_TEAMS, Team

EXPORT = [
    {
        # Quotient's own team id, unrelated to the portal team number
        "team_id": 1,
        "team_name": "team03",
        "services": [
            {"service_name": "web", "service_points": 40, "max_points": 45, "sla_violations": 1, "sla_penalty": 5}
        ],
        "gross_points": 40,
        "total_sla_penalty": 5,
        "total_points": 35,
    }
]
UPTIMES = {
    "series": [
        {"Name": "team01", "Data": [{"Service": "web", "Uptime": 0.1}]},
        {"Name": "team03", "Data": [{"Service": "web", "Uptime": 0.9}]},
    ]
}
# Paths that answer 500
FAILING: tuple[str, ...] = ()


@pytest.fixture(autouse=True)
def _quotient(settings, monkeypatch):
    settings.QUOTIENT_API_URL = "https://scoring.example"
    settings.QUOTIENT_USERNAME = "admin"
    settings.QUOTIENT_PASSWORD = "secret"
    cache.clear()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in FAILING:
            return httpx.Response(500)
        if request.url.path == "/api/engine/export/scores":
            return httpx.Response(200, json=EXPORT)
        if request.url.path == "/api/graphs/uptimes":
            return httpx.Response(200, json=UPTIMES)
        return httpx.Response(200, json={})

    real_client = httpx.Client
    monkeypatch.setattr(client_module.httpx, "Client", lambda: real_client(transport=httpx.MockTransport(handler)))
    yield
    cache.clear()


@pytest.fixture
def template():
    return ScoringTemplate.objects.create(service_max=777, inject_max=90)


def _stored_snapshot():
    return (
        list(ServiceScore.objects.order_by("pk").values()),
        list(ServiceDetail.objects.order_by("pk").values()),
        ScoringTemplate.objects.values().get(),
    )


def _team_export(number: int, services: dict[str, int]) -> dict[str, object]:
    return {
        "team_id": number,
        "team_name": f"team{number:02d}",
        "services": [
            {
                "service_name": name,
                "service_points": points,
                "max_points": points,
                "sla_violations": 0,
                "sla_penalty": 0,
            }
            for name, points in services.items()
        ],
        "gross_points": sum(services.values()),
        "total_sla_penalty": 0,
        "total_points": sum(services.values()),
    }


@pytest.mark.django_db
def test_sync_attaches_scores_and_uptimes_to_the_named_team(django_user_model, template) -> None:
    user = django_user_model.objects.create_user("gold")
    Team.objects.create(team_number=1, team_name="One")
    team3 = Team.objects.create(team_number=3, team_name="Three")

    result = sync_service_scores(user)

    assert result["total"] == 1
    score = ServiceScore.objects.get()
    # The SLA penalty is stored as a deduction
    assert (score.team, score.service_points, score.sla_violations, score.synced_by) == (
        team3,
        Decimal("40"),
        Decimal("-5"),
        user,
    )
    detail = ServiceDetail.objects.get()
    assert detail.team == team3
    assert detail.uptime == Decimal("0.9000")
    assert detail.sla_violations == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["no-event", "same-event", "closed-event", "restored-school", "vacated"])
def test_sync_rejects_a_roster_change_during_fetch(monkeypatch, request, template, change):
    event = None if change == "no-event" else request.getfixturevalue("current_event")
    team = Team.objects.create(team_number=3, team_name="Three")
    if change != "vacated":
        set_team_school(team, "School One", contact_email="coach@example.test")
    before = _stored_snapshot()
    fetch_uptimes = client_module.QuotientClient.get_uptimes

    def change_roster():
        try:
            if change == "closed-event":
                assert event is not None
                event.close()
            else:
                set_team_school(team, "School Two", contact_email="coach@example.test")
                if change == "restored-school":
                    set_team_school(team, "School One", contact_email="coach@example.test")
                elif change == "vacated":
                    from registration.services import remove_team_school

                    remove_team_school(team)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def get_uptimes(client):
            # The school edit must be able to commit while the fetch is still in progress.
            pool.submit(change_roster).result(timeout=5)
            return fetch_uptimes(client)

        monkeypatch.setattr(client_module.QuotientClient, "get_uptimes", get_uptimes)
        why = "The active event changed" if change == "closed-event" else "The school roster changed"
        with pytest.raises(ValueError, match=why):
            sync_service_scores()

    assert _stored_snapshot() == before


@pytest.mark.django_db
def test_sync_publishes_the_exported_maximum_to_standings_and_scorecard(template) -> None:
    Team.objects.create(team_number=3, team_name="Three")

    assert sync_service_scores() == {"total": 1}

    template.refresh_from_db()
    assert template.service_max == 45
    # Equal service and inject weights, but inject has twice the maximum: each raw service point earns two.
    standings = compute_standings()
    (score,) = standings
    assert (score.service_points, score.sla_penalties, score.total_score) == (80, -5, 75)
    card = build_scorecard_context(score, standings)
    assert (card["service_total"], card["service_sla_total"], card["scaling"]["service_modifier"]) == (40, 1, 2)


@pytest.mark.django_db
@pytest.mark.parametrize("mixed", [False, True], ids=["missing-all-maxima", "missing-one-maximum"])
def test_missing_maximum_holds_the_snapshot(monkeypatch, template, mixed) -> None:
    Team.objects.create(team_number=3, team_name="Three")
    sync_service_scores()
    before = _stored_snapshot()
    incoming = _team_export(3, {"web": 12, "dns": 2} if mixed else {"web": 12})
    del incoming["services"][0]["max_points"]
    monkeypatch.setattr("scoring.tests.test_quotient_service_sync.EXPORT", [incoming])

    with pytest.raises(ValueError, match="max_points"):
        sync_service_scores()

    assert _stored_snapshot() == before


@pytest.mark.django_db
def test_an_explicit_zero_maximum_replaces_the_stored_maximum(monkeypatch, template) -> None:
    Team.objects.create(team_number=3, team_name="Three")
    sync_service_scores()
    monkeypatch.setattr("scoring.tests.test_quotient_service_sync.EXPORT", [_team_export(3, {"web": 0})])

    assert sync_service_scores() == {"total": 1}

    template.refresh_from_db()
    assert template.service_max == 0
    assert ServiceScore.objects.values_list("service_points", "sla_violations").get() == (0, 0)
    assert ServiceDetail.objects.values_list("points", "sla_violations").get() == (0, 0)
    assert compute_standings()[0].total_score == 0


@pytest.mark.django_db
@pytest.mark.parametrize("absent", [True, False], ids=["omitted", "exported-with-no-checks"])
def test_losing_a_previously_scored_active_team_holds_every_teams_scores(monkeypatch, template, absent) -> None:
    Team.objects.create(team_number=3, team_name="Three")
    Team.objects.create(team_number=4, team_name="Four")
    endpoint = "scoring.tests.test_quotient_service_sync.EXPORT"
    monkeypatch.setattr(endpoint, [*EXPORT, _team_export(4, {"dns": 10})])
    sync_service_scores()
    before = _stored_snapshot()
    incoming = [_team_export(3, {"web": 200})]
    if not absent:
        incoming.append(_team_export(4, {}))
    monkeypatch.setattr(endpoint, incoming)

    with pytest.raises(ValueError):
        sync_service_scores()

    assert _stored_snapshot() == before


@pytest.mark.django_db
def test_sync_says_when_there_is_no_scoring_setup_to_store_the_maximum_in() -> None:
    Team.objects.create(team_number=3, team_name="Three")

    with pytest.raises(ValueError, match="Scoring setup"):
        sync_service_scores()
    assert not ServiceDetail.objects.exists()
    assert not ServiceScore.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(("max_points", "why"), [(10**30, "the service maximum"), (39, "Failed to retrieve")])
def test_a_maximum_too_large_or_below_the_points_earned_refuses_the_sync(monkeypatch, max_points, why) -> None:
    Team.objects.create(team_number=3, team_name="Three")
    ScoringTemplate.objects.create(service_max=Decimal("777"))
    monkeypatch.setitem(EXPORT[0]["services"][0], "max_points", max_points)

    with pytest.raises(ValueError, match=why):
        sync_service_scores()

    assert not ServiceScore.objects.exists()
    assert ScoringTemplate.objects.get().service_max == Decimal("777")


@pytest.mark.django_db
@pytest.mark.parametrize("has_inactive_team", [True, False])
def test_only_competing_teams_set_the_service_maximum(monkeypatch, has_inactive_team) -> None:
    """A team Quotient checks that is inactive in the portal, or not in it, would otherwise raise every team's
    maximum (it may have been checked in more rounds)."""
    Team.objects.create(team_number=3, team_name="Three")
    if has_inactive_team:
        Team.objects.create(team_number=48, team_name="Forty-Eight", is_active=False)
    ScoringTemplate.objects.create()
    outsider = _team_export(48, {"web": 90})
    monkeypatch.setattr("scoring.tests.test_quotient_service_sync.EXPORT", [*EXPORT, outsider])

    sync_service_scores()

    assert ScoringTemplate.objects.get().service_max == Decimal("45")


def _locked_export_roster(event, roster_state=Event.RosterState.FROZEN):
    competing = Team.objects.create(team_number=3, team_name="Competing")
    withdrawn = Team.objects.create(team_number=39, team_name="Withdrawn", is_active=False)
    set_team_school(competing, "Example School", contact_email="coach@example.test")
    Event.objects.filter(pk=event.pk).update(roster_state=roster_state)
    return withdrawn.team_number


@pytest.mark.django_db
@pytest.mark.parametrize("roster_state", [Event.RosterState.FROZEN, Event.RosterState.LEGACY])
def test_locked_event_refuses_populated_unassigned_slots_before_publishing(
    monkeypatch, current_event, template, roster_state
):
    withdrawn = _locked_export_roster(current_event, roster_state)
    sync_service_scores()
    before = _stored_snapshot()
    monkeypatch.setattr(
        "scoring.tests.test_quotient_service_sync.EXPORT",
        [_team_export(3, {"web": 42}), _team_export(withdrawn, {"web": 0})],
    )

    with pytest.raises(ValueError, match=r"unassigned team slots: 39.*Reconcile those checks in Quotient"):
        sync_service_scores()

    assert _stored_snapshot() == before


@pytest.mark.django_db
def test_locked_event_imports_inactive_assigned_slots_but_empty_unassigned_exports_are_harmless(
    monkeypatch, current_event, template
):
    withdrawn = _locked_export_roster(current_event)
    inactive = Team.objects.create(team_number=40, team_name="Inactive")
    current_event.team_assignments.create(team=inactive, school=School.for_name("Another School"))
    Team.objects.filter(pk=inactive.pk).set_active(False)
    monkeypatch.setattr(
        "scoring.tests.test_quotient_service_sync.EXPORT",
        [*EXPORT, _team_export(withdrawn, {}), _team_export(inactive.team_number, {"web": 90})],
    )

    assert sync_service_scores() == {"total": 2}
    assert ServiceDetail.objects.get(team=inactive).points == 90
    assert not ServiceScore.objects.filter(team__team_number=withdrawn).exists()
    template.refresh_from_db()
    assert template.service_max == 45


@pytest.mark.django_db
def test_stop_closes_access_without_publishing_any_of_a_refused_snapshot(monkeypatch, current_event, template):
    withdrawn = _locked_export_roster(current_event)
    config = CompetitionConfig.get_config()
    config.applications_enabled = True
    config.controlled_applications = ["scoring"]
    config.save(update_fields=["applications_enabled", "controlled_applications"])
    sync_service_scores()
    before = _stored_snapshot()
    monkeypatch.setattr(
        "scoring.tests.test_quotient_service_sync.EXPORT",
        [_team_export(3, {"web": 42}), _team_export(withdrawn, {"web": 12})],
    )
    accounts = {n: TeamAccounts([], []) for n in range(1, MAX_TEAMS + 1)}
    accounts[3] = TeamAccounts(["team03"], [])
    authentik = MagicMock()
    authentik.__enter__.return_value = authentik
    with (
        patch("core.authentik_manager.AuthentikManager", return_value=authentik),
        patch("core.services.competition.accounts_by_team", return_value=accounts),
        patch("core.services.competition.set_team_account_active") as disable_account,
        patch("core.services.user_groups.refresh_user_groups"),
    ):
        stopped = Stepped(run_competition(False, "operator"))
        steps = list(stopped)

    config.refresh_from_db()
    current_event.refresh_from_db()
    assert not config.applications_enabled and current_event.roster_is_locked
    authentik.set_application_enabled.assert_called_once()
    assert authentik.set_application_enabled.call_args.args[:2] == ("scoring", False)
    disable_account.assert_called_once_with(authentik, "team03", False)
    assert stopped.result.outcome is RunOutcome.SCORE_SYNC_FAILED
    assert stopped.result.scores_synced is False
    assert not steps[-1].ok and "unassigned team slots: 39" in steps[-1].message
    audit = AuditLog.objects.get(action="competition_stopped")
    assert audit.details["scores_synced"] is False
    assert "unassigned team slots: 39" in audit.details["score_sync_error"]
    assert _stored_snapshot() == before


@pytest.mark.django_db
def test_a_sync_with_no_active_team_holds_the_snapshot(template) -> None:
    Team.objects.create(team_number=3, team_name="Three", is_active=False)
    before = _stored_snapshot()

    with pytest.raises(ValueError, match="no service checks"):
        sync_service_scores()

    assert _stored_snapshot() == before


@pytest.mark.django_db
def test_scores_and_the_maximum_are_stored_together(monkeypatch) -> None:
    """One transaction: a reader (Close Out) never sees the new scores with the old maximum, so a maximum that
    fails to store takes the scores with it."""
    Team.objects.create(team_number=3, team_name="Three")
    ScoringTemplate.objects.create(service_max=Decimal("777"))
    monkeypatch.setattr(ScoringTemplate, "save", Mock(side_effect=DatabaseError("lost")))

    with pytest.raises(DatabaseError):
        sync_service_scores()

    assert not ServiceScore.objects.exists()
    assert not ServiceDetail.objects.exists()
    assert ScoringTemplate.objects.get().service_max == Decimal("777")


@pytest.mark.django_db
@pytest.mark.parametrize("exported", [True, False])
def test_gold_sees_whether_the_snapshot_was_published(client, gold_team_user, monkeypatch, exported):
    Team.objects.create(team_number=3, team_name="Three")
    ScoringTemplate.objects.create()
    if not exported:
        monkeypatch.delitem(EXPORT[0]["services"][0], "max_points")
    client.force_login(gold_team_user)

    response = client.post(reverse("scoring:sync_scores"), follow=True)
    assert response.status_code == 200
    page = response.content.decode()

    assert ("Synced 1 teams" in page) is exported
    assert ("Failed to sync scores:" in page) is not exported
    if not exported:
        assert any("max_points" in str(message) for message in response.context["messages"])


@pytest.mark.django_db
def test_a_second_sync_fetches_fresh_scores(monkeypatch, template) -> None:
    """Sync is an explicit fetch: the client's 5-minute cache must not hand back the previous numbers."""
    team3 = Team.objects.create(team_number=3, team_name="Three")
    sync_service_scores()
    monkeypatch.setitem(EXPORT[0]["services"][0], "service_points", 43)
    monkeypatch.setitem(EXPORT[0], "gross_points", 43)
    monkeypatch.setitem(EXPORT[0], "total_points", 38)

    sync_service_scores()

    assert ServiceDetail.objects.get(team=team3).points == 43


@pytest.mark.django_db
def test_sync_skips_unscored_teams_with_no_services(monkeypatch, template) -> None:
    """Teams disabled in Quotient export with 0 points and no services; they don't get empty ServiceScore rows."""
    team3 = Team.objects.create(team_number=3, team_name="Three")
    unplayed = Team.objects.create(team_number=39, team_name="Thirty-Nine", is_active=False)
    ServiceScore.objects.create(team=unplayed)
    monkeypatch.setattr(
        "scoring.tests.test_quotient_service_sync.EXPORT",
        [*EXPORT, _team_export(39, {})],
    )

    result = sync_service_scores()

    assert result["total"] == 1
    assert [s.team for s in ServiceScore.objects.all()] == [team3]


@pytest.mark.django_db
def test_a_resync_replaces_each_teams_rows_and_counts_each_team_once(monkeypatch, template) -> None:
    team5 = Team.objects.create(team_number=5, team_name="Five")
    team3 = Team.objects.create(team_number=3, team_name="Three")
    export = "scoring.tests.test_quotient_service_sync.EXPORT"
    monkeypatch.setattr(export, [_team_export(3, {"web": 40, "dns": 10}), _team_export(5, {"web": 30})])
    first = sync_service_scores()
    monkeypatch.setattr(export, [_team_export(3, {"web": 50, "dns": 10}), _team_export(5, {"web": 30})])

    second = sync_service_scores()

    assert (first["total"], second["total"]) == (2, 2)
    assert (ServiceScore.objects.count(), ServiceDetail.objects.count()) == (2, 3)
    assert ServiceScore.objects.get(team=team3).service_points == Decimal("60")
    # Quotient sent no uptime series for team 5
    assert ServiceDetail.objects.get(team=team5).uptime == 0
    assert sync_service_scores() == {"total": 2}
    assert (ServiceScore.objects.count(), ServiceDetail.objects.count()) == (2, 3)
    template.refresh_from_db()
    assert template.service_max == 60


@pytest.mark.django_db
def test_teams_left_out_dont_stop_the_teams_after_them(monkeypatch, template) -> None:
    team3 = Team.objects.create(team_number=3, team_name="Three")
    Team.objects.create(team_number=4, team_name="Four")
    # No portal team 9; team 4 has no services
    monkeypatch.setattr(
        "scoring.tests.test_quotient_service_sync.EXPORT",
        [_team_export(9, {"web": 10}), _team_export(4, {}), *EXPORT],
    )

    result = sync_service_scores()

    assert result["total"] == 1
    assert ServiceDetail.objects.get().team == team3


@pytest.mark.django_db
@pytest.mark.parametrize("entries", [[], [_team_export(3, {})], [_team_export(9, {"web": 10})]])
def test_no_eligible_service_checks_holds_the_snapshot(monkeypatch, template, entries) -> None:
    Team.objects.create(team_number=3, team_name="Three")
    monkeypatch.setattr("scoring.tests.test_quotient_service_sync.EXPORT", entries)
    before = _stored_snapshot()

    with pytest.raises(ValueError, match="no service checks"):
        sync_service_scores()

    assert _stored_snapshot() == before


@pytest.mark.django_db
@pytest.mark.parametrize("problem", ["duplicate-team", "duplicate-service", "unnumbered", "gross", "penalty", "net"])
def test_ambiguous_or_inconsistent_export_holds_the_snapshot(monkeypatch, template, problem) -> None:
    Team.objects.create(team_number=3, team_name="Three")
    sync_service_scores()
    before = _stored_snapshot()
    incoming = _team_export(3, {"web": 12, "dns": 2})
    rows = [incoming]
    if problem == "duplicate-team":
        rows.append({**_team_export(3, {"web": 8}), "team_id": 23})
    elif problem == "duplicate-service":
        incoming["services"][1]["service_name"] = "web"
    elif problem == "unnumbered":
        rows.append({**_team_export(8, {"web": 8}), "team_name": "unassigned"})
    elif problem == "gross":
        incoming.update(gross_points=15, total_points=15)
    elif problem == "penalty":
        incoming.update(total_sla_penalty=1, total_points=13)
    else:
        incoming["total_points"] = 1
    monkeypatch.setattr("scoring.tests.test_quotient_service_sync.EXPORT", rows)

    with pytest.raises(ValueError):
        sync_service_scores()

    assert _stored_snapshot() == before


@pytest.mark.django_db
def test_a_score_that_cant_be_stored_names_its_team_and_each_problem(monkeypatch, template) -> None:
    Team.objects.create(team_number=3, team_name="Three")
    team_export = _team_export(3, {"s" * 101: 10})
    team_export["services"][0]["sla_violations"] = 10**20
    monkeypatch.setattr("scoring.tests.test_quotient_service_sync.EXPORT", [team_export])

    with pytest.raises(ValueError, match=r"^Quotient's scores for team 3 can't be stored: [^;]+; [^;]+$"):
        sync_service_scores()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("failing", "message"),
    [
        ("/api/engine/export/scores", "Failed to retrieve service scores from Quotient"),
        ("/api/graphs/uptimes", "Failed to retrieve uptimes from Quotient"),
    ],
)
def test_the_scoring_page_says_which_quotient_read_failed(monkeypatch, gold_team_user, template, failing, message):
    Team.objects.create(team_number=3, team_name="Three")
    monkeypatch.setattr("scoring.tests.test_quotient_service_sync.FAILING", (failing,))
    client = Client()
    client.force_login(gold_team_user)

    response = client.post(reverse("scoring:sync_scores"), follow=True)

    assert f"Failed to sync scores: {message}" in response.content.decode()
