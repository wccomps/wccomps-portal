"""A packet distribution row's Resend posts that row's email fields, which sit in other cells of the row."""

from urllib.parse import parse_qs

import pytest
from django.urls import reverse

from core.tests.roles import role_user

from .conftest import create_session_context
from .table_data import seed_table_data

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


def test_resend_posts_the_rows_emails(live_server, pw_browser):
    user = role_user("admin")
    data = seed_table_data(user)
    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()
    page.route("**/resend/**", lambda route: route.abort())
    try:
        page.goto(f"{live_server.url}{reverse('packet_detail', kwargs={'packet_id': data['packet'].pk})}")
        page.get_by_label("Primary email for Team 1").fill("ops@example.edu")
        page.get_by_label("Secondary email for Team 1").fill("second@example.edu")
        with page.expect_request(lambda r: "/resend/" in r.url and r.method == "POST") as posted:
            page.get_by_role("button", name="Resend").first.click()
        fields = parse_qs(posted.value.post_data or "")
        assert fields["primary_email"] == ["ops@example.edu"]
        assert fields["secondary_email"] == ["second@example.edu"]
        assert fields["event_id"] == [str(data["packet"].event_id)]
        assert fields["school_revision"] == ["0"]
        assert fields["school_info_id"] == [str(data["packet"].distributions.get().team.school_info.pk)]
    finally:
        context.close()
