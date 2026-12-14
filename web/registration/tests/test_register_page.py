"""The public registration form links errors to fields and keeps event choices after a failed submission."""

import re

import pytest
from django import forms
from django.test import Client
from django.urls import reverse

from ..forms import RegistrationForm
from ..models import Event, Season

pytestmark = pytest.mark.django_db


@pytest.fixture
def season():
    return Season.objects.create(name="2026 Season", year=2026, is_active=True)


@pytest.fixture
def event(season):
    return Event.objects.create(
        season=season, name="Invitational 1", event_type="invitational", date="2026-01-15", registration_open=True
    )


def _page(data=None) -> str:
    url = reverse("registration_register")
    response = Client().post(url, data) if data is not None else Client().get(url)
    return response.content.decode()


def _tag(html: str, pattern: str) -> str:
    match = re.search(pattern, html)
    assert match, pattern
    return match.group(0)


def _describedby(tag: str) -> list[str]:
    return _tag(tag, r'aria-describedby="[^"]*"').split('"')[1].split()


def test_a_field_error_has_the_id_its_widget_names(event):
    html = _page({"captain_email": "not-an-email"})

    widget = _tag(html, r'<input[^>]*name="captain_email"[^>]*>')
    assert "id_captain_email_error" in _describedby(widget)
    assert _tag(html, r'<p[^>]*id="id_captain_email_error"[^>]*>[^<]*</p>').endswith(
        ">Enter a valid email address.</p>"
    )


def test_every_error_of_a_field_shows(event, monkeypatch):
    def two_errors(self):
        self.add_error("school_name", "First problem.")
        self.add_error("school_name", "Second problem.")
        return self.cleaned_data

    monkeypatch.setattr(RegistrationForm, "clean", two_errors)
    error = _tag(_page({"school_name": "Example School"}), r'<p[^>]*id="id_school_name_error"[^>]*>[^<]*</p>')

    assert "First problem." in error
    assert "Second problem." in error


def test_the_events_label_and_help_come_from_the_form(event, monkeypatch):
    monkeypatch.setattr(RegistrationForm.base_fields["events"], "label", "Example events label")
    html = _page()

    fieldset = _tag(html, r"<fieldset[^>]*>\s*<legend[^>]*>[^<]*Example events label")
    assert "id_events_helptext" not in fieldset
    assert "Select all events your team plans" not in html


def test_with_nothing_open_the_page_says_so_in_place_of_the_form(season):
    html = _page()
    message = RegistrationForm().fields["events"].help_text

    assert message == "No events are open for registration right now. Check back later."
    assert html.count(message) == 1
    assert 'type="submit"' not in html
    assert "<fieldset" not in html
    assert 'name="school_name"' not in html


def test_with_events_open_the_page_offers_registration(event):
    html = _page()

    assert 'name="school_name"' in html
    assert 'type="submit"' in html
    assert "No events are open" not in html


def test_the_region_rule_shows_beside_the_events(season, event):
    qualifier = Event.objects.create(
        season=season, name="Qualifier", event_type="qualifier", date="2026-02-15", registration_open=True
    )
    html = _page({"region": "mwccdc", "events": [str(qualifier.pk)]})

    error = _tag(html, r'<p[^>]*id="id_events_error"[^>]*>[^<]*</p>')
    assert "Please remove: Qualifier" in error
    assert "id_events_error" in _describedby(_tag(html, r"<fieldset[^>]*>"))


def _summary(html: str) -> str:
    return _tag(html, r'(?s)<div[^>]*role="alert"[^>]*>.*?</div>')


def test_a_failed_submit_lists_its_errors_at_the_top_linking_to_each_field(event):
    html = _page({"captain_email": "not-an-email"})
    summary = _summary(html)

    assert html.index('role="alert"') < html.index('name="school_name"')
    for target in ("id_captain_email", "id_school_name", "id_events_0", "id_agree_to_rules"):
        assert f'href="#{target}"' in summary
        assert f'id="{target}"' in html
    assert "Select at least one event." in html
    assert "Agree to the competition rules to register." in html


def test_the_summary_tells_apart_fields_that_share_a_label(event):
    summary = _summary(_page({}))

    assert '<a href="#id_captain_email">Captain email</a>' in summary
    assert '<a href="#id_coach_email">Coach email</a>' in summary


def test_the_summary_holds_the_forms_own_errors(event, monkeypatch):
    def form_error(self):
        raise forms.ValidationError("Example form problem.")

    monkeypatch.setattr(RegistrationForm, "clean", form_error)
    html = _page({})

    assert "Example form problem." in _summary(html)
    assert html.count("Example form problem.") == 1


def test_a_failed_submit_starts_the_title_with_error(event):
    assert _tag(_page({}), r"<title>[^<]*</title>").startswith("<title>Error: ")
    assert _tag(_page(), r"<title>[^<]*</title>").startswith("<title>Team Registration")
    assert 'role="alert"' not in _page()


def test_required_fields_and_the_events_group_are_marked(event):
    html = _page()

    assert "required" in _tag(html, r'<input[^>]*name="captain_phone"[^>]*>')
    assert "required" not in _tag(html, r'<input[^>]*name="coach_phone"[^>]*>')
    assert '<legend class="required">' in html
    assert "indicates a required field" in html


def test_open_events_keep_the_tick_and_show_the_date(event):
    html = _page({"events": [str(event.pk)]})

    card = _tag(html, r'(?s)<label for="id_events_0">.*?</label>')
    assert re.search(rf'<input type="checkbox" name="events" value="{event.pk}"[^>]*checked', card)
    assert "Invitational 1" in card
    assert "January 15, 2026" in card
