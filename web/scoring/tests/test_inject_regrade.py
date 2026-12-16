"""Saving inject grades: only changed points are written, a regrade loses its approval, bad input saves nothing."""

import re
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from quotient.client import Inject
from registration.locks import SCHOOL_LIST_BUSY, school_list_lock
from registration.services import set_team_school

from scoring.models import InjectScore
from team.models import Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def grading(gold_team_user):
    inject = Inject(inject_id=1, title="Firewall policy", description="")
    teams = [Team.objects.create(team_number=n, team_name=f"Team {n}", is_active=True) for n in (1, 2)]
    reviewer = User.objects.create(username="reviewer")
    first_grader = User.objects.create(username="first-grader")
    for team, points in zip(teams, ("10", "7"), strict=True):
        grade = InjectScore.objects.create(
            team=team, inject_id="1", inject_name=inject.title, points_awarded=Decimal(points), graded_by=first_grader
        )
        grade.approve(reviewer)
    client = Client()
    client.force_login(gold_team_user)
    with patch("quotient.client.QuotientClient") as quotient:
        quotient.return_value.get_injects.return_value = [inject]
        yield client


def _form_fields(client, url):
    page = client.get(url)
    return dict(
        re.findall(
            r'<input type="hidden"\s+name="(inject_id|school_binding|loaded_team_\d+)"\s+value="([^"]*)">',
            page.content.decode(),
        )
    )


def _save(client, **points):
    url = reverse("scoring:inject_grading") + "?inject=1"
    data = _form_fields(client, url) | {f"points_team_{n}": v for n, v in points.items()}
    return client.post(url, data, follow=True)


def test_a_changed_grade_goes_back_for_review_and_an_unchanged_one_is_left_alone(grading, gold_team_user):
    _save(grading, **{"1": "99", "2": "7"})

    changed = InjectScore.objects.get(team__team_number=1)
    unchanged = InjectScore.objects.get(team__team_number=2)
    assert changed.points_awarded == Decimal("99")
    assert (changed.is_approved, changed.approved_by, changed.approved_at) == (False, None, None)
    assert changed.graded_by == gold_team_user
    assert unchanged.is_approved and unchanged.approved_by.username == "reviewer"
    assert unchanged.graded_by.username == "first-grader"


@pytest.mark.parametrize("bad", ["-5", "123456789012"])
def test_out_of_range_points_save_nothing_and_say_why(grading, bad):
    response = _save(grading, **{"1": "3", "2": bad})

    assert response.status_code == 200
    assert "Nothing saved" in response.content.decode()
    assert InjectScore.objects.get(team__team_number=1).points_awarded == Decimal("10")
    assert InjectScore.objects.get(team__team_number=2).points_awarded == Decimal("7")


def _save_from_page(client, url, page_fields, **posted):
    return client.post(url, page_fields | {f"points_team_{n}": v for n, v in posted.items()}, follow=True)


def test_a_stale_page_leaves_a_newer_grade_alone(grading):
    """Grader A loaded team 2 = 7; grader B has since saved 15; A changes only team 1."""
    url = reverse("scoring:inject_grading") + "?inject=1"
    page_fields = _form_fields(grading, url)
    InjectScore.objects.filter(team__team_number=2).update(points_awarded=Decimal("15"))

    _save_from_page(grading, url, page_fields, **{"1": "12", "2": "7"})

    assert InjectScore.objects.get(team__team_number=1).points_awarded == Decimal("12")
    assert InjectScore.objects.get(team__team_number=2).points_awarded == Decimal("15")


def test_a_field_the_grader_changed_is_saved_even_if_someone_else_changed_it_too(grading):
    url = reverse("scoring:inject_grading") + "?inject=1"
    page_fields = _form_fields(grading, url)
    InjectScore.objects.filter(team__team_number=2).update(points_awarded=Decimal("15"))

    _save_from_page(grading, url, page_fields, **{"1": "10", "2": "9"})

    assert InjectScore.objects.get(team__team_number=2).points_awarded == Decimal("9")


def test_a_first_grade_saved_by_someone_else_meanwhile_is_updated_not_a_500(grading):
    """Two graders saving a team's first grade: the second's lookup missed a row the first just created."""
    from scoring.views import injects

    url = reverse("scoring:inject_grading") + "?inject=1"
    team = Team.objects.create(team_number=3, team_name="Team 3", is_active=True)
    page_fields = _form_fields(grading, url)
    InjectScore.objects.create(team=team, inject_id="1", inject_name="Firewall policy", points_awarded=Decimal("4"))
    real_select_for_update = InjectScore.objects.select_for_update

    class LookupMissesTeam3:
        def filter(self, **kwargs):
            return [g for g in real_select_for_update().filter(**kwargs) if g.team_id != team.id]

        def get_or_create(self, **kwargs):
            return real_select_for_update().get_or_create(**kwargs)

    with patch.object(injects.InjectScore.objects, "select_for_update", return_value=LookupMissesTeam3()):
        response = _save_from_page(grading, url, page_fields, **{"3": "6"})

    assert response.status_code == 200
    assert InjectScore.objects.get(team=team).points_awarded == Decimal("6")


@pytest.mark.parametrize("change", ["school-without-event", "school-within-event", "active-slots", "event"])
def test_a_stale_grading_form_cannot_write_a_first_grade(grading, request, change):
    event = None if change == "school-without-event" else request.getfixturevalue("current_event")
    team = Team.objects.create(team_number=3, team_name="Team 3")
    set_team_school(team, "School One", contact_email="coach@example.test")
    url = reverse("scoring:inject_grading") + "?inject=1"
    page_fields = _form_fields(grading, url)

    if change in {"school-without-event", "school-within-event"}:
        set_team_school(team, "School Two", contact_email="coach@example.test")
    elif change == "active-slots":
        Team.objects.filter(team_number=2).set_active(False)
    else:
        assert event is not None
        event.close()

    response = _save_from_page(grading, url, page_fields, **{"3": "6"})

    assert b"Nothing saved. The event or school roster changed." in response.content
    assert not InjectScore.objects.filter(team=team).exists()

    _save(grading, **{"3": "6"})
    assert InjectScore.objects.get(team=team).points_awarded == Decimal("6")


@pytest.mark.django_db(transaction=True)
def test_a_first_grade_is_refused_while_the_school_list_is_locked(grading):
    team = Team.objects.create(team_number=3, team_name="Team 3")
    url = reverse("scoring:inject_grading") + "?inject=1"
    page_fields = _form_fields(grading, url)

    def submit():
        try:
            return _save_from_page(grading, url, page_fields, **{"3": "6"})
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        school_list_lock()
        response = pool.submit(submit).result(timeout=5)

    assert SCHOOL_LIST_BUSY.encode() in response.content
    assert not InjectScore.objects.filter(team=team).exists()
