"""Editing a check's rubric keeps grading done on the criteria that stay."""

import json
import re
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.http import QueryDict
from django.test import Client
from registration.locks import SCHOOL_LIST_BUSY, school_list_lock
from registration.models import Event, School
from scoring.models import OrangeTeamScore
from scoring.views.leaderboard import _scorecard_context

from orange_team.forms import extract_criteria
from orange_team.models import OrangeAssignment, OrangeAssignmentResult, OrangeCheck, OrangeCheckCriterion
from orange_team.services import update_check_criteria
from team.models import Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def graded_check(gold_team_user: User) -> tuple[OrangeCheck, OrangeCheckCriterion, OrangeCheckCriterion]:
    check = OrangeCheck.objects.create(title="Phones", description="", created_by=gold_team_user)
    keep = OrangeCheckCriterion.objects.create(orange_check=check, label="Polite", points=5, sort_order=0)
    drop = OrangeCheckCriterion.objects.create(orange_check=check, label="Fast", points=3, sort_order=1)
    team = Team.objects.create(team_number=4, team_name="Team 04")
    assignment = OrangeAssignment.objects.create(orange_check=check, user=gold_team_user, team=team)
    OrangeAssignmentResult.objects.create(assignment=assignment, criterion=keep, met=True)
    OrangeAssignmentResult.objects.create(assignment=assignment, criterion=drop, met=True)
    return check, keep, drop


def test_edit_keeps_results_adds_new_and_drops_removed(gold_team_user, graded_check):
    check, keep, drop = graded_check
    client = Client()
    client.force_login(gold_team_user)

    # Row 0 was removed in the browser, so the kept row is still numbered 1.
    response = client.post(
        f"/orange-team/checks/{check.pk}/edit/",
        {
            "title": "Phones (typo fixed)",
            "criterion_id_1": keep.pk,
            "criterion_label_1": "Polite and calm",
            "criterion_points_1": "6",
            "criterion_id_2": "",
            "criterion_label_2": "Escalates",
            "criterion_points_2": "2",
        },
    )

    assert response.status_code == 302
    keep.refresh_from_db()
    assert (keep.label, keep.points, keep.sort_order) == ("Polite and calm", 6, 0)
    assert not OrangeCheckCriterion.objects.filter(pk=drop.pk).exists()
    assignment = OrangeAssignment.objects.get(orange_check=check)
    results = {r.criterion.label: r.met for r in assignment.results.select_related("criterion")}
    assert results == {"Polite and calm": True, "Escalates": False}


def test_edit_recomputes_started_scores(gold_team_user, current_event, graded_check):
    check, keep, drop = graded_check
    assignment = OrangeAssignment.objects.get(orange_check=check)
    assignment.score = assignment.calculate_score()
    assignment.status = "submitted"
    assignment.save()
    client = Client()
    client.force_login(gold_team_user)
    client.post("/orange-team/assignments/bulk-approve/", {"assignment_ids": [assignment.pk]})
    assert _scorecard_context(assignment.team.team_number)["orange_total"] == 8

    team2 = Team.objects.create(team_number=5, team_name="Team 05")
    sub = OrangeAssignment.objects.create(orange_check=check, user=gold_team_user, team=team2, status="submitted")
    OrangeAssignmentResult.objects.create(assignment=sub, criterion=keep, met=True)
    OrangeAssignmentResult.objects.create(assignment=sub, criterion=drop, met=False)
    sub.score = sub.calculate_score()
    sub.save()
    assert sub.score == 5

    team3 = Team.objects.create(team_number=6, team_name="Team 06")
    in_prog = OrangeAssignment.objects.create(orange_check=check, user=gold_team_user, team=team3, status="in_progress")
    OrangeAssignmentResult.objects.create(assignment=in_prog, criterion=keep, met=True)
    OrangeAssignmentResult.objects.create(assignment=in_prog, criterion=drop, met=False)
    in_prog.score = in_prog.calculate_score()
    in_prog.save()
    assert in_prog.score == 5

    for team in (assignment.team, team2, team3):
        current_event.team_assignments.create(team=team, school=School.for_name(f"School {team.team_number}"))
    current_event.roster_state = Event.RosterState.FROZEN
    current_event.save(update_fields=["roster_state"])

    response = client.post(
        f"/orange-team/checks/{check.pk}/edit/",
        {
            "title": "Phones (updated)",
            "criterion_id_0": keep.pk,
            "criterion_label_0": "Polite",
            "criterion_points_0": "10",
        },
    )
    assert response.status_code == 302

    assignment.refresh_from_db()
    sub.refresh_from_db()
    in_prog.refresh_from_db()
    approved = _scorecard_context(assignment.team.team_number)
    assert assignment.score == 10
    assert sub.score == 10
    assert in_prog.score == 10
    assert [(row["description"], row["points_awarded"]) for row in approved["orange_scores"]] == [
        ("Check: Phones (updated)", 10)
    ]
    assert _scorecard_context(team2.team_number)["orange_scores"] == []
    assert _scorecard_context(team3.team_number)["orange_scores"] == []


@pytest.mark.parametrize(
    ("status", "graded"),
    [("pending", False), ("pending", True), ("in_progress", True), ("approved", True)],
)
def test_rubric_edit_of_unrostered_assignment_is_atomic(
    client, gold_team_user, current_event, graded_check, status, graded
):
    check, keep, drop = graded_check
    assignment = check.assignments.get()
    assignment.status = status
    assignment.score = None if status == "pending" else 8
    assignment.save(update_fields=["status", "score"])
    if not graded:
        assignment.results.update(met=False)
    current_event.roster_state = Event.RosterState.FROZEN
    current_event.save(update_fields=["roster_state"])
    client.force_login(gold_team_user)

    response = client.post(
        f"/orange-team/checks/{check.pk}/edit/",
        {
            "title": "Phones (updated)",
            "criterion_id_0": keep.pk,
            "criterion_label_0": "Polite",
            "criterion_points_0": "10",
        },
    )

    check.refresh_from_db()
    assignment.refresh_from_db()
    if not graded:
        assert response.status_code == 302
        assert check.title == "Phones (updated)"
        assert list(check.criteria.values_list("pk", "points")) == [(keep.pk, 10)]
        assert (assignment.status, assignment.score) == ("pending", None)
    else:
        assert response.status_code == 200
        assert b"Team 04 has no school in the locked event roster." in response.content
        assert check.title == "Phones"
        assert list(check.criteria.values_list("pk", "points")) == [(keep.pk, 5), (drop.pk, 3)]
        assert _results(check) == {"Polite": True, "Fast": True}
        assert (assignment.status, assignment.score) == (status, None if status == "pending" else 8)


@pytest.mark.parametrize("rostered", [False, True], ids=["omitted", "rostered"])
def test_rubric_edit_checks_linked_manual_scores(client, gold_team_user, current_event, rostered):
    team = Team.objects.create(team_number=2, team_name="T2")
    if rostered:
        current_event.team_assignments.create(team=team, school=School.for_name("Example School"))
    check = OrangeCheck.objects.create(title="Phones")
    criterion = OrangeCheckCriterion.objects.create(orange_check=check, label="Polite", points=5)
    score = OrangeTeamScore.objects.create(
        orange_check=check, team=team, description="Custom text", points_awarded=3, is_approved=True
    )
    current_event.roster_state = Event.RosterState.FROZEN
    current_event.save(update_fields=["roster_state"])
    client.force_login(gold_team_user)

    response = client.post(
        f"/orange-team/checks/{check.pk}/edit/",
        {
            "title": "Phones (updated)",
            "criterion_id_0": criterion.pk,
            "criterion_label_0": "Polite",
            "criterion_points_0": "7",
        },
    )

    check.refresh_from_db()
    score.refresh_from_db()
    assert score.points_awarded == 3
    if rostered:
        assert response.status_code == 302
        assert (check.title, score.description, score.max_points) == ("Phones (updated)", "Custom text", 7)
    else:
        assert response.status_code == 200
        assert b"Team 02 has no school in the locked event roster." in response.content
        assert (check.title, score.description, score.max_points) == ("Phones", "Custom text", 5)


def test_edit_compares_the_limit_to_the_locked_check(gold_team_user):
    stale = OrangeCheck.objects.create(title="Phones", max_points=20)
    OrangeCheck.objects.filter(pk=stale.pk).update(max_points=30)
    team = Team.objects.create(team_number=4, team_name="Team 04")
    award = stale.assignments.create(team=team, user=gold_team_user, status="approved", score=25)

    assert update_check_criteria(stale, [], {"max_points": 20}) is None
    award.refresh_from_db()
    assert award.score == _scorecard_context(4)["orange_total"] == 20


def test_historical_approval_prevents_only_grading_changes(client, gold_team_user, graded_check):
    check, keep, drop = graded_check
    assignment = check.assignments.get()
    assignment.status = "approved"
    assignment.score = 8
    assignment.uses_historical_score = True
    assignment.save()
    recorded = OrangeTeamScore.objects.create(
        orange_check=check,
        team=assignment.team,
        description="Historical award",
        points_awarded=6,
        is_approved=True,
        approved_by=gold_team_user,
    )
    client.force_login(gold_team_user)
    url = f"/orange-team/checks/{check.pk}/edit/"
    fields = {
        "title": "Phones (updated)",
        "criterion_id_0": keep.pk,
        "criterion_label_0": "Polite and calm",
        "criterion_points_0": "5",
        "criterion_id_1": drop.pk,
        "criterion_label_1": "Fast",
        "criterion_points_1": "3",
    }
    response = client.post(url, {**fields, "criterion_points_0": "10"})
    assert b"historically approved scores" in response.content
    check.refresh_from_db()
    keep.refresh_from_db()
    assert (check.title, keep.label, keep.points) == ("Phones", "Polite", 5)

    assert client.post(url, fields).status_code == 302
    keep.refresh_from_db()
    assignment.refresh_from_db()
    recorded.refresh_from_db()
    assert (keep.label, assignment.score) == ("Polite and calm", 8)
    assert (recorded.description, recorded.points_awarded, recorded.approved_by) == (
        "Historical award",
        6,
        gold_team_user,
    )
    assert _scorecard_context(assignment.team.team_number)["orange_total"] == 6


@pytest.mark.django_db(transaction=True)
def test_rubric_edit_fails_fast_while_the_school_list_is_being_updated(client, gold_team_user, graded_check):
    check, keep, _ = graded_check
    check.assignments.update(status="in_progress", score=8)
    client.force_login(gold_team_user)

    def edit():
        try:
            return client.post(
                f"/orange-team/checks/{check.pk}/edit/",
                {
                    "title": "Phones (updated)",
                    "criterion_id_0": keep.pk,
                    "criterion_label_0": "Polite",
                    "criterion_points_0": "10",
                },
            )
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        school_list_lock()
        response = pool.submit(edit).result(timeout=5)

    assert response.status_code == 200
    assert SCHOOL_LIST_BUSY.encode() in response.content
    check.refresh_from_db()
    assert check.title == "Phones"


def test_extract_criteria_reads_rows_past_gaps():
    post = QueryDict(mutable=True)
    post.update(
        {"criterion_label_2": "B", "criterion_points_2": "3", "criterion_label_0": "A", "criterion_points_0": "1"}
    )
    post.update({"criterion_label_5": "", "criterion_points_5": "", "criterion_id_5": ""})  # an empty row

    assert extract_criteria(post) == [
        {"id": None, "label": "A", "points": 1, "criterion_type": "checkbox", "sort_order": 0},
        {"id": None, "label": "B", "points": 3, "criterion_type": "checkbox", "sort_order": 1},
    ]


def _results(check: OrangeCheck) -> dict[str, bool]:
    assignment = OrangeAssignment.objects.get(orange_check=check)
    return {r.criterion.label: r.met for r in assignment.results.select_related("criterion")}


def test_an_out_of_range_criterion_refuses_the_save_and_keeps_the_rubric(gold_team_user, graded_check):
    """A lead typing 30000 for 3000 must get an error, not lose the criterion and its grading."""
    check, keep, drop = graded_check
    client = Client()
    client.force_login(gold_team_user)

    response = client.post(
        f"/orange-team/checks/{check.pk}/edit/",
        {
            "title": "Phones",
            "criterion_id_0": keep.pk,
            "criterion_label_0": "Polite",
            "criterion_points_0": "5",
            "criterion_id_1": drop.pk,
            "criterion_label_1": "Fast",
            "criterion_points_1": "30000",
        },
    )

    assert response.status_code == 200
    assert "Criterion 2 (Fast)" in response.content.decode()
    drop.refresh_from_db()
    assert drop.points == 3
    assert _results(check) == {"Polite": True, "Fast": True}


def _criteria_shown(response) -> list[dict[str, object]]:
    match = re.search(r'<script id="criteria-data" type="application/json">(.*?)</script>', response.content.decode())
    assert match, "the page shows no criteria"
    return json.loads(match.group(1))


def test_a_refused_edit_shows_what_was_posted_and_the_corrected_save_keeps_the_grading(gold_team_user, graded_check):
    """The error page must carry the posted rubric and fields, so saving it again doesn't post an empty rubric."""
    check, keep, drop = graded_check
    client = Client()
    client.force_login(gold_team_user)
    rubric = {
        "criterion_id_0": keep.pk,
        "criterion_label_0": "Polite",
        "criterion_points_0": "5",
        "criterion_id_1": drop.pk,
        "criterion_label_1": "Fast",
        "criterion_points_1": "3",
    }

    refused = client.post(
        f"/orange-team/checks/{check.pk}/edit/",
        {"title": "Phones v2", "max_points": "20000", "time_limit_minutes": "45", **rubric},
    )

    assert refused.status_code == 200
    page = refused.content.decode()
    assert 'value="Phones v2"' in page and 'value="45"' in page
    shown = _criteria_shown(refused)
    assert [(c["id"], c["label"], str(c["points"])) for c in shown] == [
        (str(keep.pk), "Polite", "5"),
        (str(drop.pk), "Fast", "3"),
    ]

    # The browser posts back the rows the page shows, numbered as the page's script numbers them
    reposted = {"title": "Phones v2", "max_points": "200", "time_limit_minutes": "45"}
    for n, c in enumerate(shown):
        reposted |= {
            f"criterion_id_{n}": c["id"],
            f"criterion_label_{n}": c["label"],
            f"criterion_points_{n}": c["points"],
        }
    saved = client.post(f"/orange-team/checks/{check.pk}/edit/", reposted)

    assert saved.status_code == 302
    assert _results(check) == {"Polite": True, "Fast": True}


@pytest.mark.parametrize(
    "row",
    [
        {"criterion_label_5": "bad", "criterion_points_5": "-1"},
        {"criterion_label_5": "", "criterion_points_5": "3"},
        {"criterion_label_5": "x" * 201, "criterion_points_5": "3"},
        {"criterion_label_5": "ok", "criterion_points_5": "3", "criterion_id_5": "two"},
    ],
)
def test_extract_criteria_refuses_a_row_it_cannot_keep(row):
    post = QueryDict(mutable=True)
    post.update({"criterion_label_0": "A", "criterion_points_0": "1", **row})

    with pytest.raises(ValidationError) as refused:
        extract_criteria(post)
    assert refused.value.messages[0].startswith("Criterion 2 (")


@pytest.mark.parametrize("key", ["criterion_label_" + "9" * 5000, "criterion_label_٣", "criterion_name_1"])
def test_extract_criteria_refuses_a_row_key_it_does_not_know(key):
    """Row numbers are ASCII digits the page makes; any other criterion field is refused, not dropped or a 500."""
    post = QueryDict(mutable=True)
    post.update({"criterion_label_0": "A", "criterion_points_0": "1", key: "B"})

    with pytest.raises(ValidationError):
        extract_criteria(post)


def test_zero_point_and_variable_range_criteria_create_edit_and_duplicate(gold_team_user):
    client = Client()
    client.force_login(gold_team_user)

    create_resp = client.post(
        "/orange-team/checks/create/",
        {
            "title": "Service Call",
            "max_points": "50",
            "criterion_label_0": "Greeted customer",
            "criterion_points_0": "0",
            "criterion_type_0": "checkbox",
            "criterion_label_1": "Troubleshooting quality",
            "criterion_points_1": "10",
            "criterion_type_1": "range",
        },
    )
    assert create_resp.status_code == 302
    check = OrangeCheck.objects.with_max_score().get(title="Service Call")
    assert check.max_score == 10
    criteria = list(check.criteria.all())
    assert [(c.label, c.points, c.criterion_type) for c in criteria] == [
        ("Greeted customer", 0, "checkbox"),
        ("Troubleshooting quality", 10, "range"),
    ]

    dup_resp = client.post(f"/orange-team/checks/{check.pk}/duplicate/")
    assert dup_resp.status_code == 302
    dup = OrangeCheck.objects.get(title="Service Call (copy)")
    assert [(c.label, c.points, c.criterion_type) for c in dup.criteria.all()] == [
        ("Greeted customer", 0, "checkbox"),
        ("Troubleshooting quality", 10, "range"),
    ]

    edit_resp = client.post(
        f"/orange-team/checks/{check.pk}/edit/",
        {
            "title": "Service Call",
            "max_points": "50",
            "criterion_id_0": str(criteria[0].pk),
            "criterion_label_0": "Greeted customer",
            "criterion_points_0": "0",
            "criterion_type_0": "checkbox",
        },
    )
    assert edit_resp.status_code == 302
    check_reloaded = OrangeCheck.objects.with_max_score().get(pk=check.pk)
    assert check_reloaded.max_score == 0
    assert check_reloaded.annotated_max_score == 0
