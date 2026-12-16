"""Season.activate, the only writer of Season.is_active, takes the school list lock and leaves one active season."""

import re

import pytest
from django.contrib.admin import site
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.models import UserGroups
from registration.admin import SeasonAdmin
from registration.forms import SeasonForm
from registration.models import Season

pytestmark = pytest.mark.django_db


@pytest.fixture
def gold_client(gold_team_user):
    client = Client()
    client.force_login(gold_team_user)
    return client


def test_activate_takes_the_lock_and_leaves_one_active_season():
    old = Season.objects.create(name="2025", year=2025, is_active=True)
    new = Season.objects.create(name="2026", year=2026)

    with CaptureQueriesContext(connection) as queries:
        new.activate()

    sql = [q["sql"] for q in queries.captured_queries]
    lock = next(i for i, q in enumerate(sql) if "pg_advisory_xact_lock" in q)
    write = next(i for i, q in enumerate(sql) if q.startswith('UPDATE "registration_season"'))
    assert lock < write
    old.refresh_from_db()
    new.refresh_from_db()
    assert (old.is_active, new.is_active) == (False, True)
    assert Season.objects.active() == new


def test_creating_an_active_season_on_the_season_page_deactivates_the_others(gold_client):
    old = Season.objects.create(name="2025", year=2025, is_active=True)

    gold_client.post(reverse("registration_season_create"), {"name": "2026", "year": 2026, "is_active": "on"})

    assert list(Season.objects.filter(is_active=True).values_list("year", flat=True)) == [2026]
    old.refresh_from_db()
    assert not old.is_active


def test_activating_on_the_edit_page_deactivates_the_others(gold_client):
    Season.objects.create(name="2025", year=2025, is_active=True)
    other = Season.objects.create(name="2026", year=2026)

    gold_client.post(
        reverse("registration_season_edit", args=[other.pk]), {"name": "2026", "year": 2026, "is_active": "on"}
    )

    assert list(Season.objects.filter(is_active=True)) == [other]


def test_the_edit_page_cannot_deactivate_the_active_season(gold_client):
    season = Season.objects.create(name="2026", year=2026, is_active=True)

    gold_client.post(reverse("registration_season_edit", args=[season.pk]), {"name": "Renamed", "year": 2026})

    season.refresh_from_db()
    assert (season.name, season.is_active) == ("Renamed", True)


def test_the_edit_page_shows_the_active_season_ticked_and_locked(gold_client):
    season = Season.objects.create(name="2026", year=2026, is_active=True)

    page = gold_client.get(reverse("registration_season_edit", args=[season.pk])).content.decode()

    box = re.search(r'<input[^>]*name="is_active"[^>]*>', page).group()
    assert " checked" in box
    assert " disabled" in box


def test_the_admin_shows_is_active_read_only_and_activates_through_its_action():
    admin = User.objects.create(username="admin")
    UserGroups.objects.update_or_create(user=admin, defaults={"groups": ["WCComps_Discord_Admin"], "authentik_id": "x"})
    client = Client()
    client.force_login(admin)
    old = Season.objects.create(name="2025", year=2025, is_active=True)
    new = Season.objects.create(name="2026", year=2026)

    page = client.get(reverse("admin:registration_season_change", args=[new.pk])).content.decode()
    client.post(
        reverse("admin:registration_season_changelist"),
        {"action": "activate_season", "_selected_action": [new.pk]},
    )

    assert 'name="is_active"' not in page
    old.refresh_from_db()
    assert not old.is_active
    assert Season.objects.active() == new


def test_activating_through_the_form_locks_the_school_list_before_updating_the_season():
    current = Season.objects.create(name="2025", year=2025, is_active=True)
    other = Season.objects.create(name="2026", year=2026)
    form = SeasonForm({"name": "Renamed", "year": 2026, "is_active": "on"}, instance=other)
    assert form.is_valid()

    with CaptureQueriesContext(connection) as queries:
        form.save()

    sql = [q["sql"] for q in queries.captured_queries]
    lock = next(i for i, q in enumerate(sql) if "pg_advisory_xact_lock" in q)
    write = next(i for i, q in enumerate(sql) if q.startswith('UPDATE "registration_season"'))
    assert lock < write
    current.refresh_from_db()
    other.refresh_from_db()
    assert (current.is_active, other.is_active, other.name) == (False, True, "Renamed")


@pytest.mark.parametrize("initially_active", [True, False])
@pytest.mark.parametrize("django_admin", [False, True], ids=["portal", "django-admin"])
def test_a_stale_season_form_does_not_undo_an_activation(initially_active, django_admin, admin_user):
    season = Season.objects.create(name="2026", year=2026, is_active=initially_active)
    other = Season.objects.create(name="2025", year=2025, is_active=not initially_active)
    data = {"name": "Renamed", "year": 2026}
    if django_admin:
        request = RequestFactory().post("/")
        request.user = admin_user
        model_admin = SeasonAdmin(Season, site)
        form = model_admin.get_form(request, season)(data, instance=season)
    else:
        form = SeasonForm(data, instance=season)
    assert form.is_valid()
    winner = other if initially_active else Season.objects.get(pk=season.pk)
    winner.activate()

    if django_admin:
        model_admin.save_model(request, form.save(commit=False), form, change=True)
    else:
        form.save()

    season.refresh_from_db()
    assert season.name == "Renamed"
    assert list(Season.objects.filter(is_active=True)) == [winner]


def test_season_deleted_during_edit_is_not_recreated(gold_client, monkeypatch):
    season = Season.objects.create(name="2026", year=2026)
    save = SeasonForm.save

    def delete_then_save(form):
        Season.objects.filter(pk=season.pk).delete()
        return save(form)

    monkeypatch.setattr(SeasonForm, "save", delete_then_save)
    response = gold_client.post(reverse("registration_season_edit", args=[season.pk]), {"name": "Edited", "year": 2026})
    assert response.status_code == 404
    assert not Season.objects.filter(pk=season.pk).exists()


def test_the_season_form_saves_and_activates_in_one_transaction():
    from unittest.mock import patch

    form = SeasonForm({"name": "2026", "year": 2026, "is_active": "on"})
    assert form.is_valid()

    with patch.object(Season, "activate", side_effect=RuntimeError("lock wait timeout")), pytest.raises(RuntimeError):
        form.save()

    assert not Season.objects.filter(year=2026).exists()
