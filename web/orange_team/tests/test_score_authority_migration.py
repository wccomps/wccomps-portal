import pytest
from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from scoring.models import OrangeTeamScore
from scoring.views.leaderboard import _scorecard_context

from orange_team.models import OrangeAssignment, OrangeCheck
from team.models import Team

BEFORE = [("orange_team", "0012_orangeassignmentresult_points_awarded_and_more")]
AFTER = [("orange_team", "0013_assignment_score_authority")]


@pytest.mark.django_db(transaction=True)
def test_cutover_keeps_historical_scores_without_assuming_where_they_came_from(gold_team_user):
    check = OrangeCheck.objects.create(title="Phone test", max_points=20)
    team = Team.objects.create(team_number=1, team_name="Team 01")
    pending_team = Team.objects.create(team_number=2, team_name="Team 02")
    grader = gold_team_user
    reviewed_at = timezone.now()
    historical = OrangeTeamScore.objects.create(
        team=team,
        orange_check=check,
        description="Edited award",
        points_awarded=7,
        is_approved=True,
        approved_by=grader,
        approved_at=reviewed_at,
    )

    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        before = executor.migrate(BEFORE).apps.get_model("orange_team", "OrangeAssignment")
        before.objects.create(orange_check_id=check.pk, team_id=team.pk, user_id=grader.pk, status="approved", score=10)
        pending = before.objects.create(
            orange_check_id=check.pk, team_id=pending_team.pk, user_id=grader.pk, status="submitted", score=5
        )
        MigrationExecutor(connection).migrate(AFTER)

        historical.refresh_from_db()
        assert (historical.description, historical.points_awarded, historical.approved_by, historical.approved_at) == (
            "Edited award",
            7,
            grader,
            reviewed_at,
        )
        assert _scorecard_context(team.team_number)["orange_total"] == 7
        assert _scorecard_context(pending_team.team_number)["orange_total"] == 0

        OrangeAssignment.objects.filter(pk=pending.pk).update(status="approved")
        assert _scorecard_context(pending_team.team_number)["orange_total"] == 5
        with pytest.raises(IrreversibleError, match="published Orange assignment scores"):
            MigrationExecutor(connection).migrate(BEFORE)
    finally:
        MigrationExecutor(connection).migrate(latest)
