import random
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import cached_property

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from registration.locks import SCHOOL_LIST_BUSY, try_school_list_read_lock
from registration.models import Event
from scoring.models import OrangeTeamScore

from orange_team.forms import CriterionInput
from orange_team.models import (
    OrangeAssignment,
    OrangeAssignmentResult,
    OrangeCheck,
    OrangeCheckCriterion,
)
from team.models import Team


def _lock_check(check: OrangeCheck) -> None:
    """Hold the check row for the transaction: the one point auto-assign and a rubric edit order on."""
    check.refresh_from_db(from_queryset=OrangeCheck.objects.select_for_update(), fields=["max_points"])


def auto_assign_check(
    check: OrangeCheck,
    checked_in_users: list[User],
    teams: list[Team],
) -> int:
    if not checked_in_users:
        return 0
    n = len(checked_in_users)
    count = 0
    with transaction.atomic():
        _lock_check(check)
        criteria = list(check.criteria.all())
        existing = {a.team_id: a for a in check.assignments.select_for_update().order_by("pk")}
        assignable = [
            team for team in teams if (current := existing.get(team.id)) is None or current.status_info.unstarted
        ]
        shuffled_teams = random.sample(assignable, len(assignable))
        shuffled_users = random.sample(checked_in_users, n)
        for j, team in enumerate(shuffled_teams):
            current = existing.get(team.id)
            assignee = shuffled_users[j % n]
            if current is not None:
                if current.user_id != assignee.id:
                    current.user = assignee
                    current.save(update_fields=["user"])
                    count += 1
                continue
            # get_or_create (not create): a concurrent run or double-submit that already
            # inserted this (check, team) resolves to one row instead of an IntegrityError.
            assignment, created = OrangeAssignment.objects.get_or_create(
                orange_check=check, team=team, defaults={"user": assignee}
            )
            if created:
                OrangeAssignmentResult.objects.bulk_create(
                    OrangeAssignmentResult(assignment=assignment, criterion=c) for c in criteria
                )
                count += 1
    return count


def rebalance_unstarted(check: OrangeCheck, checked_in_users: list[User]) -> int:
    if not checked_in_users:
        return 0
    n = len(checked_in_users)
    count = 0
    with transaction.atomic():
        locked = check.assignments.select_for_update(of=("self",)).order_by("pk")
        unstarted = [a for a in locked if a.status_info.unstarted]
        shuffled_assignments = random.sample(unstarted, len(unstarted))
        shuffled_users = random.sample(checked_in_users, n)
        for i, assignment in enumerate(shuffled_assignments):
            assignee = shuffled_users[i % n]
            if assignment.user_id != assignee.id:
                assignment.user = assignee
                assignment.save(update_fields=["user"])
                count += 1
    return count


class _ScoringRoster:
    @cached_property
    def omitted(self) -> dict[int, int]:
        return dict(Event.objects.omitted_slots().order_by().values_list("pk", "team_number"))

    def problem(self, team_id: int) -> str | None:
        if (team_number := self.omitted.get(team_id)) is not None:
            return f"Team {team_number:02d} has no school in the locked event roster."
        return None

    def grading_problem(self, team: Team, revision: str) -> str | None:
        if revision != str(team.school_revision):
            return "The school for this team changed. Reload and check the assignment before grading."
        return self.problem(team.pk)

    def approve_assignment(self, assignment: OrangeAssignment, approver: User) -> str | None:
        if problem := self.problem(assignment.team_id):
            return problem
        if not (approved := assignment.status_info.moves.get("approve")):
            return "Only submitted assignments can be approved."
        if OrangeTeamScore.objects.filter(
            orange_check_id=assignment.orange_check_id, team_id=assignment.team_id, independent_adjustment=False
        ).exists():
            return "An earlier score exists for this team and check. Reconcile it in admin before approving."
        assignment.status = approved
        assignment.reviewed_by = approver
        assignment.reviewed_at = timezone.now()
        assignment.save(update_fields=["status", "reviewed_by", "reviewed_at"])
        return None

    def approve_manual(self, item: OrangeTeamScore, approver: User) -> str | None:
        if problem := self.problem(item.team_id):
            return problem
        item.approve(approver)
        return None


@contextmanager
def scoring_roster() -> Iterator[_ScoringRoster | None]:
    """Hold the school-list lock until the transaction commits; yield None if it is busy."""
    with transaction.atomic():
        yield _ScoringRoster() if try_school_list_read_lock() else None


def save_manual_score(item: OrangeTeamScore, changed_fields: Sequence[str]) -> str | None:
    with scoring_roster() as roster:
        if roster is None:
            return SCHOOL_LIST_BUSY
        if item._state.adding:
            if problem := roster.problem(item.team_id):
                return problem
            item.save()
            return None

        stored = OrangeTeamScore.objects.select_for_update().only("team", "is_approved", "independent_adjustment")
        current = stored.filter(pk=item.pk).first()
        if current is None:
            return "This adjustment was removed while you were editing it."
        if current.is_approved and {"team", "orange_check", "submitted_by", "points_awarded"}.intersection(
            changed_fields
        ):
            return "This adjustment has already been approved. Reload it before editing."
        if (
            current.independent_adjustment
            and "independent_adjustment" in changed_fields
            and not item.independent_adjustment
        ):
            return "This historical adjustment has already been reconciled."
        if problem := roster.problem(item.team_id if "team" in changed_fields else current.team_id):
            return problem
        if changed_fields:
            item.save(update_fields=[*changed_fields, "updated_at"])
    return None


def update_check_criteria(
    check: OrangeCheck, criteria: list[CriterionInput], fields: Mapping[str, object]
) -> str | None:
    with scoring_roster() as roster:
        if roster is None:
            return SCHOOL_LIST_BUSY
        _lock_check(check)
        assignments = list(check.assignments.select_for_update(of=("self",)).order_by("pk"))
        blocked = (
            Event.objects.omitted_slots()
            .filter(
                Q(pk__in=check.assignments.with_grading_work().values("team_id"))
                | Q(pk__in=check.orange_scores.values("team_id"))
            )
            .first()
        )
        if blocked:
            return f"Team {blocked.team_number:02d} has no school in the locked event roster."

        existing = {c.pk: c for c in check.criteria.select_for_update()}
        grading_changed = {c.pk: (c.points, c.criterion_type) for c in existing.values()} != {
            c["id"]: (c["points"], c["criterion_type"]) for c in criteria
        } or (not criteria and fields.get("max_points", check.max_points) != check.max_points)
        if grading_changed and any(assignment.uses_historical_score for assignment in assignments):
            # No reliable way to tell a copied historical score from a linked adjustment.
            return "Cannot change how this check is scored because it has historically approved scores."

        for name, value in fields.items():
            setattr(check, name, value)
        check.save(update_fields=fields)
        posted_ids = {c["id"] for c in criteria if c["id"] in existing}
        check.criteria.exclude(pk__in=posted_ids).delete()
        for c in criteria:
            criterion = existing.get(c["id"]) if c["id"] is not None else None
            if criterion is None:
                criterion = OrangeCheckCriterion(orange_check=check)
            criterion.label = c["label"]
            criterion.points = c["points"]
            criterion.criterion_type = c["criterion_type"]
            criterion.sort_order = c["sort_order"]
            retained = criterion.pk is not None
            criterion.save()
            if retained:
                if grading_changed:
                    criterion.reconcile_results()
                continue
            OrangeAssignmentResult.objects.bulk_create(
                OrangeAssignmentResult(assignment=a, criterion=criterion) for a in assignments
            )

        if grading_changed:
            for assignment in assignments:
                if not assignment.status_info.unstarted:
                    if criteria:
                        assignment.score = assignment.calculate_score()
                        assignment.save(update_fields=["score"])
                    elif assignment.score is not None and assignment.score > check.max_points:
                        assignment.score = check.max_points
                        assignment.save(update_fields=["score"])
    return None
