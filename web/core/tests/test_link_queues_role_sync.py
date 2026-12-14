"""Linking queues the member's role sync, after setting up an active team's Discord role and channels."""

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from core.models import QueuedTask
from core.queued_tasks import SetupTeamInfrastructure, SyncMemberRoles, TaskPayload
from core.services.linking import finalize_link
from team.models import LinkToken, Team

pytestmark = pytest.mark.django_db


def _link(team: Team | None) -> list[TaskPayload]:
    User.objects.create(username="linker")
    token = LinkToken.objects.create(
        token="t" * 32, discord_id=4242, discord_username="linker", expires_at=timezone.now() + timedelta(minutes=5)
    )
    finalize_link(token, 4242, "linker", "linker", team)
    return [
        t.typed_payload() for t in QueuedTask.objects.exclude(task_type="log_to_channel").order_by("created_at", "id")
    ]


def test_active_team_is_set_up_before_the_member_is_synced():
    team = Team.objects.create(team_number=9, team_name="Team 09")

    setup, sync = _link(team)
    assert isinstance(setup, SetupTeamInfrastructure)
    assert setup.team_number == 9
    assert not setup.recreate
    assert sync == SyncMemberRoles(discord_id=4242)


def test_inactive_team_only_syncs_the_member():
    """The sync grants nothing for an inactive team's seat, so there's nothing to set up."""
    team = Team.objects.create(team_number=9, team_name="Team 09", is_active=False)

    assert _link(team) == [SyncMemberRoles(discord_id=4242)]


def test_non_team_link_only_syncs_the_member():
    assert _link(None) == [SyncMemberRoles(discord_id=4242)]
