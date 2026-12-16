from datetime import datetime
from decimal import Decimal
from typing import Literal, TypedDict, cast

from django.db.models import CharField, DecimalField, F, OuterRef, QuerySet, Subquery, TextField, Value
from django.db.models.expressions import BaseExpression
from django.db.models.functions import Cast, Coalesce, Concat
from orange_team.models import OrangeAssignment, OrangeCheck

from .models import OrangeTeamScore


class OrangeScoreRow(TypedDict):
    source: Literal["adjustment", "assignment"]
    id: int
    team_number: int
    team_name: str
    check_title: str | None
    description: str
    max_points: int | None
    points_awarded: Decimal
    is_approved: bool
    approved_by_name: str | None
    approved_at: datetime | None
    submitted_by_name: str | None
    submitted_at: datetime | None
    created_at: datetime


def orange_score_rows(
    adjustments: QuerySet[OrangeTeamScore], assignments: QuerySet[OrangeAssignment], *, search: str = ""
) -> QuerySet[OrangeTeamScore, OrangeScoreRow]:
    """Project separately stored scores and published assignments into one read-only list."""
    checks = OrangeCheck.objects.with_max_score().filter(pk=OuterRef("orange_check_id"))
    details: dict[str, F | BaseExpression] = {
        "check_title": F("orange_check__title"),
        "max_points": Subquery(checks.values(maximum=F("annotated_max_score"))),
        "team_number": F("team__team_number"),
        "team_name": F("team__team_name"),
    }
    entered = adjustments.order_by().annotate(
        **details,
        source=Value("adjustment", output_field=CharField()),
        approved_by_name=F("approved_by__username"),
        submitted_by_name=F("submitted_by__username"),
        submitted_at=F("created_at"),
    )
    published = assignments.order_by().annotate(
        **details,
        source=Value("assignment", output_field=CharField()),
        description=Concat(Value("Check: "), F("check_title"), output_field=TextField()),
        points_awarded=Cast(Coalesce("score", 0), DecimalField(max_digits=12, decimal_places=2)),
        is_approved=Value(True),
        approved_by_name=F("reviewed_by__username"),
        approved_at=F("reviewed_at"),
        submitted_by_name=F("user__username"),
    )
    if search:
        entered = entered.filter(description__icontains=search)
        published = published.filter(description__icontains=search)
    columns = tuple(OrangeScoreRow.__annotations__)
    return cast(
        "QuerySet[OrangeTeamScore, OrangeScoreRow]",
        entered.values(*columns).union(published.values(*columns), all=True),
    )
