"""Scorecard enqueue requests own a repeatable-read transaction, so their world is committed."""

from collections.abc import Iterator

import pytest
from scoring.forms import ScorecardDeliveryActionForm, ScorecardDispatchForm

from core.tests.strategies import isolated_scorecard_ledger
from core.tests.views_harness import (
    ViewCase,
    World,
    any_request_is_answered_safely,
    build_world,
    echo_sweep,
    every_allowed_role_gets_in,
    form_fields,
    may,
    offline,
)

pytestmark = pytest.mark.django_db(transaction=True)

GOLD = may("gold_team")
CASES = [
    ViewCase(
        name,
        GOLD,
        methods=("POST",),
        post=lambda w: form_fields(ScorecardDispatchForm()),
        example_scope=isolated_scorecard_ledger,
    )
    for name in ("scoring:queue_scorecard_delivery", "scoring:queue_team_scorecard_delivery")
] + [
    ViewCase(
        "scoring:scorecard_delivery_action",
        GOLD,
        methods=("POST",),
        post=lambda w: form_fields(ScorecardDeliveryActionForm()),
        example_scope=isolated_scorecard_ledger,
    ),
]


@pytest.fixture
def dispatch_world() -> Iterator[World]:
    with offline():
        yield build_world()


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_any_request_is_answered_safely(case: ViewCase, dispatch_world: World) -> None:
    any_request_is_answered_safely(case, dispatch_world)


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_every_field_is_escaped_where_echoed(case: ViewCase, dispatch_world: World) -> None:
    echo_sweep(case, dispatch_world)


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_every_allowed_role_gets_in(case: ViewCase, dispatch_world: World) -> None:
    every_allowed_role_gets_in(case, dispatch_world)
