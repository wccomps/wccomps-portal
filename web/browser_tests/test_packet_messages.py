"""Packet page messages show their real outcome: a failure is red and stays up, not a green box."""

from smtplib import SMTPAuthenticationError
from unittest.mock import patch

import pytest
from django.urls import reverse
from packets.models import Packet, PacketDistribution
from registration.models import School

from core.tests.roles import role_user
from team.models import SchoolInfo, Team

from .conftest import create_session_context

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


def test_failed_test_email_shows_a_red_message_that_stays(live_server, pw_browser):
    Team.objects.create(team_number=1, team_name="Team 1", is_active=True)
    packet = Packet.objects.create(
        title="Packet", file_data=b"x", filename="p.pdf", mime_type="application/pdf", file_size=1, uploaded_by="gold"
    )
    user = role_user("admin")
    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()

    try:
        page.clock.install()
        with (
            patch("packets.services.PacketDistributionService._team_password", return_value="test-password"),
            patch("packets.services.EmailMultiAlternatives.send", side_effect=SMTPAuthenticationError(535, b"private")),
        ):
            page.goto(live_server.url + reverse("packet_detail", args=[packet.id]))
            page.get_by_label("Email:", exact=True).fill("gold@example.com")
            with page.expect_response(lambda r: f"/packets/{packet.id}/action/" in r.url):
                page.get_by_role("button", name="Send Test").click()

            alert = page.locator("[role=alert]", has_text="Mail relay authentication failed.")
            alert.wait_for()
            assert "private" not in alert.inner_text()
            assert "alert--error" in (alert.get_attribute("class") or "")
            page.clock.run_for(6000)
            assert alert.is_visible(), "a failure must stay on screen past the 5s auto-clear"
    finally:
        context.close()


def test_complete_distribution_updates_the_real_table_without_resending_unconfirmed_mail(
    live_server, pw_browser, gold_team_user, current_event
):
    packet = Packet.with_file(
        b"%PDF", "rules.pdf", event=current_event, status="completed", title="Rules", uploaded_by="gold"
    )
    packet.save()
    for number in (1, 2):
        team = Team.objects.create(team_number=number, team_name=f"Team {number}", is_active=True)
        SchoolInfo.objects.create(
            team=team,
            school=School.for_name(f"School {number}"),
            contact_email=f"team{number}@example.edu",
            password="test-password",
        )
        if number == 1:
            PacketDistribution.objects.create(packet=packet, team=team, email_status="unconfirmed")
    context = create_session_context(pw_browser, live_server, gold_team_user)
    page = context.new_page()
    questions = []
    page.once("dialog", lambda dialog: (questions.append(dialog.message), dialog.accept()))
    action = live_server.url + reverse("packet_action", args=[packet.pk])
    try:
        with (
            patch("packets.services.enable_team_account"),
            patch("packets.services.EmailMultiAlternatives.send", autospec=True, return_value=1) as submit,
        ):
            page.goto(live_server.url + reverse("packet_detail", args=[packet.pk]))
            page.get_by_text("Released", exact=True).wait_for()
            distributions = page.get_by_role("table", name="Distribution status by team")
            assert distributions.get_by_role("button", name="Resend", exact=True).count() == 1
            with page.expect_response(lambda response: response.url == action):
                page.get_by_role("button", name="Complete Distribution").click()
            assert len(questions) == 1 and "known not to have been accepted" in questions[0]
            page.get_by_role("alert").filter(has_text="Emails sent: 1; errors: 0").wait_for()
            row = distributions.get_by_role("row").filter(has_text="Team 2")
            row.get_by_text("Accepted", exact=True).wait_for()
            assert row.get_by_role("button", name="Resend", exact=True).is_visible()
            old_row = distributions.get_by_role("row").filter(has_text="Team 1")
            assert old_row.get_by_text("Check delivery", exact=True).is_visible()
            assert page.get_by_text("1 accepted at least once", exact=True).is_visible()
            assert page.get_by_text("1 unconfirmed", exact=True).is_visible()

        submit.assert_called_once()
        assert submit.call_args.args[0].to == ["team2@example.edu"]
    finally:
        context.close()
