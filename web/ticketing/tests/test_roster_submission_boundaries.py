"""School handovers and blue-team filings cannot cross each other."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from django.contrib.messages import get_messages
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from registration.locks import SCHOOL_LIST_BUSY, SCHOOL_LIST_LOCK_ID, try_school_list_read_lock
from registration.services import set_team_school
from scoring.models import IncidentReport

from core.utils import advisory_lock
from ticketing.models import Ticket

pytestmark = pytest.mark.django_db(transaction=True)
FILINGS = [
    ("create_ticket", {"title": "Help", "category": 6, "description": "Please check this service"}, Ticket),
    (
        "scoring:submit_incident_report",
        {
            "source_ip": "192.0.2.5",
            "attack_detected_at": "2026-01-01T10:00",
            "attack_description": "A shell was found on the web host",
        },
        IncidentReport,
    ),
]


def _file(client, route, data):
    try:
        return client.post(reverse(route), data)
    finally:
        connection.close()


@pytest.mark.parametrize(("route", "data", "model"), FILINGS, ids=["ticket", "incident"])
def test_filing_refuses_a_school_handover_in_progress(blue_team, blue_team_user, current_event, route, data, model):
    set_team_school(blue_team, "Original School", contact_email="original@example.test")
    client = Client()
    client.force_login(blue_team_user)
    with ThreadPoolExecutor() as pool, transaction.atomic():
        set_team_school(blue_team, "Replacement School", contact_email="replacement@example.test")
        response = pool.submit(_file, client, route, data).result(timeout=5)

    assert response.url == reverse(route)
    assert SCHOOL_LIST_BUSY in [str(message) for message in get_messages(response.wsgi_request)]
    assert not model.objects.filter(team=blue_team).exists()


@pytest.mark.parametrize(("route", "data", "model"), FILINGS, ids=["ticket", "incident"])
def test_filing_holds_only_a_shared_roster_lock_through_insertion(
    blue_team, blue_team_user, monkeypatch, route, data, model
):
    client = Client()
    client.force_login(blue_team_user)
    reached_insert = Event()
    resume = Event()
    save = model.save

    def pause_save(instance, *args, **kwargs):
        reached_insert.set()
        assert resume.wait(timeout=5)
        return save(instance, *args, **kwargs)

    monkeypatch.setattr(model, "save", pause_save)
    with ThreadPoolExecutor() as pool:
        response = pool.submit(_file, client, route, data)
        try:
            assert reached_insert.wait(timeout=5)
            with advisory_lock(SCHOOL_LIST_LOCK_ID) as exclusive:
                assert not exclusive
            with transaction.atomic():
                assert try_school_list_read_lock()
        finally:
            resume.set()
        assert response.result(timeout=5).status_code == 302

    assert model.objects.filter(team=blue_team).count() == 1
