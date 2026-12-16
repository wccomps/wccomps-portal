"""School info CSV import: upload previews, confirm imports, and failures say why."""

import re

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from registration.models import Event
from registration.services import SchoolChange, set_team_school

from core.tests.form_html import field_error
from team.models import SchoolInfo, Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def client(gold_team_user):
    client = Client()
    client.force_login(gold_team_user)
    return client


def _confirm(client):
    """Confirm the latest preview, posting its token as the preview page does."""
    previews = client.session.get("school_list_previews", {})
    token = list(previews)[-1] if previews else ""
    return client.post(reverse("school_info_import"), {"confirm": "true", "preview": token})


def _season_and_event(name="Invitational", active=False):
    from datetime import date

    from registration.models import Event, Season

    season, _ = Season.objects.get_or_create(year=2026, defaults={"name": "2026", "is_active": True})
    return Event.objects.create(
        season=season, name=name, event_type="invitational", date=date(2026, 10, 3), is_active=active
    )


def test_confirm_imports_the_previewed_schools_and_slots_not_posted_fields(client):
    for number in (1, 2, 3, 4):
        Team.objects.create(team_number=number, team_name=f"Team {number:02}", is_active=number in (2, 3))
    event = _season_and_event()
    csv = SimpleUploadedFile(
        "schools.csv",
        b"school_name,contact_email\nExample University,coach@example.edu\nExample College,c@example.edu\n",
    )

    preview = client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(event.pk)})
    shown = preview.context["preview_data"]
    expected = {row.team_number: row.school_name for row, _ in shown["teams_to_create"]}
    assert set(expected) == {1, 2}
    assert set(expected.values()) == {"Example University", "Example College"}
    assert "Activates team(s) 1." in shown["warnings"]
    assert "Deactivates team(s) 3." in shown["warnings"]

    client.post(
        reverse("school_info_import"),
        {"confirm": "true", "preview": shown["token"], "event": "new", "mode": "add"},
    )

    assert dict(SchoolInfo.objects.values_list("team__team_number", "school__name")) == expected
    assert list(Team.objects.filter(is_active=True).values_list("team_number", flat=True)) == [1, 2]


@pytest.mark.parametrize(("number", "active"), [(1, True), (2, False), (3, True)])
def test_replace_refuses_to_change_activation_after_the_preview_is_stale(client, number, active):
    Team.objects.create(team_number=1, team_name="Imported", is_active=False)
    Team.objects.create(team_number=2, team_name="Unused active", is_active=True)
    Team.objects.create(team_number=3, team_name="Unused inactive", is_active=False)
    event = _season_and_event()
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")
    client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(event.pk)})
    Team.objects.filter(team_number=number).set_active(active)
    before = dict(Team.objects.values_list("team_number", "is_active"))

    response = _confirm(client)

    assert b"changed since the preview" in response.content
    assert dict(Team.objects.values_list("team_number", "is_active")) == before
    assert not SchoolInfo.objects.exists()
    event.refresh_from_db()
    assert not event.is_active


def test_a_second_replace_preview_cannot_undo_the_first_at_the_same_open_event(client):
    team = Team.objects.create(team_number=1, team_name="BlueTeam01", is_active=True)
    event = _season_and_event(active=True)
    set_team_school(team, "Example University", contact_email="coach@example.edu")
    url = reverse("school_info_import")
    tokens = []
    for email in ("first@example.edu", "second@example.edu"):
        csv = SimpleUploadedFile("schools.csv", f"school_name,contact_email\nExample University,{email}\n".encode())
        preview = client.post(url, {"upload": "true", "csv_file": csv, "event": event.pk})
        tokens.append(preview.context["preview_data"]["token"])

    first, second = tokens
    client.post(url, {"confirm": "true", "preview": first})
    assert SchoolInfo.objects.get(team=team).contact_email == "first@example.edu"

    stale = client.post(url, {"confirm": "true", "preview": second})
    assert b"changed since the preview" in stale.content
    assert SchoolInfo.objects.get(team=team).contact_email == "first@example.edu"


@pytest.mark.parametrize("updated_field", ["contact_email", "secondary_email", "school_name", "password"])
def test_replace_binds_contact_and_school_edits_but_not_the_packet_password(client, updated_field):
    team = Team.objects.create(team_number=1, team_name="BlueTeam01", is_active=True)
    event = _season_and_event(active=True)
    set_team_school(team, "Original University", contact_email="coach@example.edu")
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nReplacement University,new@example.edu\n")
    client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": event.pk})

    new_name = "Renamed University" if updated_field == "school_name" else "Original University"
    if updated_field == "password":
        SchoolInfo.objects.filter(team=team).update(password="changed-fixture-password")
    else:
        set_team_school(
            team,
            new_name,
            contact_email="edited@example.edu" if updated_field == "contact_email" else "coach@example.edu",
            secondary_email="other@example.edu" if updated_field == "secondary_email" else "",
            change=SchoolChange.RENAME if updated_field == "school_name" else SchoolChange.UNSPECIFIED,
        )

    result = _confirm(client)

    info = SchoolInfo.objects.get(team=team)
    if updated_field == "password":
        assert info.school_name == "Replacement University" and not info.password
    else:
        assert b"changed since the preview" in result.content
        assert info.school_name == new_name
        assert event.team_assignments.get(team=team).school == info.school


def test_replace_refuses_after_a_team_returns_to_its_original_school(client):
    team = Team.objects.create(team_number=1, team_name="BlueTeam01", is_active=True)
    event = _season_and_event(active=True)
    set_team_school(team, "Original University", contact_email="coach@example.edu")
    assert _upload(client, event=event.pk).context["preview_data"]["token"]
    set_team_school(team, "Interim University", contact_email="coach@example.edu")
    set_team_school(team, "Original University", contact_email="coach@example.edu")

    response = _confirm(client)

    assert b"changed since the preview" in response.content
    assert SchoolInfo.objects.get(team=team).school_name == "Original University"


def test_confirm_after_the_upload_expired_says_so(client):
    response = _confirm(client)
    assert b"no longer available" in response.content


@pytest.mark.parametrize(
    "stored",
    [
        {"mode": "replace", "teams_to_create": "rows", "event": 1},
        {"mode": "replace", "teams_to_create": [{"team": 1}], "event": 1},
        {
            "mode": "replace",
            "teams_to_create": [
                {"team_number": 1, "school_name": "Example University", "contact_email": "coach@example.edu"}
            ],
            "event": {"season": None, "date": "not-a-date"},
        },
    ],
)
def test_confirm_with_a_malformed_stored_upload_asks_for_it_again(client, stored):
    session = client.session
    session["school_list_previews"] = {"token": stored}
    session.save()

    response = _confirm(client)

    assert b"The uploaded file is no longer available." in response.content
    assert b"Upload the file again." in response.content


def test_import_for_an_existing_event_opens_it(client):
    from registration.models import Event

    Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    event = _season_and_event()
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")

    client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(event.pk)})
    _confirm(client)

    assert Event.objects.get(pk=event.pk).is_active


def test_import_does_not_accept_an_event_draft(client):
    from registration.models import Event, Season

    Team.objects.create(team_number=1, team_name="Team 01")
    existing = _season_and_event()

    page = _upload(client, event="new", new_name="Not saved", new_season_name="Not saved", new_season_year="2030")

    assert "Choose an existing event in the active season" in page.content.decode()
    assert "Confirm and Import" not in page.content.decode()
    assert "no longer available" in _confirm(client).content.decode()
    assert list(Event.objects.all()) == [existing]
    assert list(Season.objects.all()) == [existing.season]
    assert not SchoolInfo.objects.exists()


def test_import_for_another_event_is_refused_while_one_is_open(client):
    Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    _season_and_event(name="Open", active=True)
    other = _season_and_event(name="Next")
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")

    response = client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(other.pk)})

    assert b"is still open" in response.content
    assert not SchoolInfo.objects.exists()


def test_confirm_refuses_an_event_finalized_since_the_preview(client):
    Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    event = _season_and_event()
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")
    client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(event.pk)})
    event.is_finalized = True
    event.save()

    response = _confirm(client)

    assert b"closed and cannot be reopened" in response.content
    event.refresh_from_db()
    assert not event.is_active
    assert not SchoolInfo.objects.exists()


def test_confirm_refuses_an_event_removed_since_the_preview(client):
    Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    event = _season_and_event()
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")
    client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(event.pk)})
    event.delete()

    response = _confirm(client)

    assert response.status_code == 200
    assert b"This event changed since the preview" in response.content


def test_confirm_with_session_data_from_before_events_asks_to_upload_again(client):
    Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    session = client.session
    session["school_list_previews"] = {
        "token": {
            "teams_to_create": [
                {"team_number": 1, "school_name": "Example University", "contact_email": "coach@example.edu"}
            ]
        }
    }
    session.save()

    response = _confirm(client)

    assert response.status_code == 200
    assert b"Upload the file again" in response.content
    assert not SchoolInfo.objects.exists()


def test_import_is_refused_while_the_last_events_scores_are_still_here(client):
    from scoring.models import ServiceScore

    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    event = _season_and_event()
    ServiceScore.objects.create(team=team, service_points=5)
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")

    response = client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(event.pk)})

    assert b"not recorded at any event yet" in response.content
    assert not SchoolInfo.objects.exists()


@pytest.mark.parametrize("evidence", ["score", "grading", "link", "ticket"])
def test_replace_refuses_if_an_unused_slot_gains_competition_data_after_preview(client, gold_team_user, evidence):
    from orange_team.models import OrangeAssignment, OrangeCheck
    from scoring.models import ServiceScore

    from team.models import DiscordLink
    from ticketing.models import Ticket

    Team.objects.create(team_number=1, team_name="Team 01", is_active=False)
    unused = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    event = _season_and_event()
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")
    client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(event.pk)})
    match evidence:
        case "score":
            ServiceScore.objects.create(team=unused, service_points=5)
        case "grading":
            OrangeAssignment.objects.create(
                team=unused,
                orange_check=OrangeCheck.objects.create(title="Check"),
                user=gold_team_user,
                status="submitted",
            )
        case "link":
            DiscordLink.objects.create(team=unused, user=gold_team_user, discord_id=2, discord_username="member")
        case "ticket":
            Ticket.objects.create(team=unused, ticket_number="T002-001", title="Help")

    response = _confirm(client)

    assert (b"not recorded at any event yet" if evidence == "score" else b"Clear leftover data") in response.content
    assert not SchoolInfo.objects.exists()
    assert list(Team.objects.filter(is_active=True).values_list("team_number", flat=True)) == [2]


def test_the_second_of_two_confirms_is_refused_instead_of_closing_the_first(gold_team_user):
    from registration.models import Event

    Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    first, second = _season_and_event(), _season_and_event(name="Other")
    clients = []
    for event in (first, second):
        staff = Client()
        staff.force_login(gold_team_user)
        csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")
        staff.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(event.pk)})
        clients.append(staff)

    _confirm(clients[0])
    response = _confirm(clients[1])

    assert b"Invitational (2026) is still open" in response.content
    assert list(Event.objects.filter(is_active=True)) == [first]


def test_reimporting_the_open_event_is_refused_once_its_packets_were_sent(client):
    from packets.models import Packet

    Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    event = _season_and_event(active=True)
    Packet.objects.create(
        event=event,
        title="Packet",
        file_data=b"x",
        filename="p.pdf",
        mime_type="application/pdf",
        file_size=1,
        status="completed",
        uploaded_by="gold",
    )
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")

    response = client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(event.pk)})

    assert (
        b"Packets have already been sent for Invitational (2026). Re-importing reassigns team numbers, so sent "
        b"credentials would reach the wrong school. "
        b"Change individual schools on School Info only for slots without grading work, scores, tickets or incident "
        b"reports. To add late schools, use Add schools."
    ) in response.content
    assert not SchoolInfo.objects.exists()


def test_a_draft_packet_does_not_block_reimporting_the_open_event(client):
    from packets.models import Packet

    Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    event = _season_and_event(active=True)
    Packet.objects.create(
        event=event,
        title="Packet",
        file_data=b"x",
        filename="p.pdf",
        mime_type="application/pdf",
        file_size=1,
        status="draft",
        uploaded_by="gold",
    )
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")
    client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(event.pk)})

    _confirm(client)

    assert SchoolInfo.objects.exists()


def test_reimporting_the_open_event_is_refused_while_its_scores_are_live(client):
    from scoring.models import ServiceScore

    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    event = _season_and_event(active=True)
    ServiceScore.objects.create(team=team, service_points=5)
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")

    response = client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(event.pk)})

    text = response.content.decode()
    assert f"Teams have already started using their team numbers for {event}" in text
    assert "only for slots without grading work, scores, tickets or incident reports" in text
    assert "use Close Out Event to keep recorded scores" in text
    assert not SchoolInfo.objects.exists()


def test_confirming_a_reimport_of_the_open_event_is_refused_once_scores_appear(client):
    from scoring.models import ServiceScore

    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    event = _season_and_event(active=True)
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")
    client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, "event": str(event.pk)})
    ServiceScore.objects.create(team=team, service_points=5)

    response = _confirm(client)

    assert f"Teams have already started using their team numbers for {event}".encode() in response.content
    assert not SchoolInfo.objects.exists()


@pytest.mark.parametrize("mode", ["add", "replace"])
@pytest.mark.parametrize("changed", ["event", "season"])
def test_confirm_refuses_a_target_edited_since_the_preview(client, mode, changed):
    Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    event = _season_and_event(active=mode == "add")
    assert _upload(client, event=event.pk, mode=mode).context["preview_data"]["token"]
    if changed == "event":
        event.name = "Renamed"
        event.save(update_fields=["name", "updated_at"])
    else:
        event.season.name = "Renamed"
        event.season.save(update_fields=["name"])

    response = _confirm(client)

    assert b"changed since the preview" in response.content
    assert not SchoolInfo.objects.exists()


def test_page_error_shows_once_not_under_each_form_field(client):
    Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    _season_and_event(name="Open", active=True)
    other = _season_and_event(name="Next")

    response = _upload(client, event=str(other.pk))

    assert response.content.decode().count("is still open") == 1


def _upload(client, **fields):
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")
    return client.post(reverse("school_info_import"), {"upload": "true", "csv_file": csv, **fields})


def test_with_no_active_season_an_upload_points_at_seasons(client):
    page = _upload(client, event="new").content.decode()

    assert field_error(page, "id_event") == (
        "No season is active. Set up the season and event on the Seasons page before importing."
    )
    assert f'href="{reverse("registration_season_list")}">Set up seasons and events</a>' in page
    assert not SchoolInfo.objects.exists()


def test_a_season_activated_since_the_preview_refuses_the_import(client):
    from registration.models import Season

    Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    event = _season_and_event()
    _upload(client, event=event.pk)
    Season.objects.create(name="Other", year=2030).activate()

    response = _confirm(client)

    assert b"The active season changed since this page loaded" in response.content
    assert b"Upload Again" in response.content
    assert Event.objects.open() is None
    assert not SchoolInfo.objects.exists()


def test_an_upload_without_an_event_says_so_beside_the_event(client):
    _season_and_event()

    html = _upload(client, event="").content.decode()

    assert field_error(html, "id_event") == "Pick the event this school list is for."
    assert not SchoolInfo.objects.exists()


def test_a_refused_upload_asks_for_the_file_again(client):
    """A browser can't put a file back in its input, so a page shown again after a refusal says to pick it again."""
    csv = SimpleUploadedFile("schools.csv", b"school_name,contact_email\nExample University,coach@example.edu\n")
    response = client.post(reverse("school_info_import"), {"upload": "1", "csv_file": csv, "event": ""})
    assert "Pick the file again" in response.content.decode()


def test_each_import_mode_says_what_it_does_under_its_choice(client):
    from django.utils.html import escape

    from team.forms import IMPORT_MODES

    html = client.get(reverse("school_info_import")).content.decode()

    for value, mode in IMPORT_MODES.items():
        radio = re.search(rf'<input type="radio" name="mode" value="{value}"[^>]*>', html)
        assert radio, value
        described = re.search(r'aria-describedby="([^"]+)"', radio.group(0))
        assert described, radio.group(0)
        assert f'<p class="help-text" id="{described.group(1)}">{escape(mode.description)}</p>' in html
    assert "Replace the school list replaces" not in html


def test_without_ids_each_mode_still_shows_its_description():
    from django.utils.html import escape

    from team.forms import IMPORT_MODES, ImportEventForm

    html = str(ImportEventForm(season=None, auto_id=False)["mode"])

    assert "aria-describedby" not in html
    assert all(f'<p class="help-text">{escape(mode.description)}</p>' in html for mode in IMPORT_MODES.values())
