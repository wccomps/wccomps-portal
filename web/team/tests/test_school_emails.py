"""School contact addresses exclude blanks."""

import pytest
from registration.models import School

from team.models import SchoolInfo, Team

pytestmark = pytest.mark.django_db


def test_school_info_emails_both():
    team = Team.objects.create(team_number=1, team_name="Team 01")
    info = SchoolInfo.objects.create(
        team=team,
        school=School.for_name("Example University"),
        contact_email="primary@example.edu",
        secondary_email="secondary@example.edu",
    )
    assert info.emails == ["primary@example.edu", "secondary@example.edu"]


def test_school_info_emails_primary_only():
    team = Team.objects.create(team_number=2, team_name="Team 02")
    info = SchoolInfo.objects.create(
        team=team,
        school=School.for_name("Example University"),
        contact_email="primary@example.edu",
        secondary_email="",
    )
    assert info.emails == ["primary@example.edu"]
