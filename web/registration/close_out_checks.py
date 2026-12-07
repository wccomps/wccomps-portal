"""What a close-out would freeze unfinished, shown before confirming (never blocking), and the record of the
scorecards Email Scorecards sent, which those checks compare with the scores."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from orange_team.models import OrangeAssignment
from scoring.calculator import Standing
from scoring.models import IncidentReport, InjectScore, OrangeTeamScore, RedTeamScore

from ticketing.models import Ticket

from .models import Event
from .stage import ScorecardsEmailed

if TYPE_CHECKING:
    from .services import CloseOutCapture


@dataclass(frozen=True)
class CloseOutWarning:
    """A sentence about unfinished work, and the URL name of the page where it is finished."""

    text: str
    url_name: str | None = None


@dataclass(frozen=True)
class UnfinishedWork:
    count: Callable[[], int]
    one: str
    many: str
    url_name: str


UNFINISHED_WORK = (
    UnfinishedWork(
        lambda: InjectScore.objects.filter(is_approved=False).count(),
        "inject grade is not approved",
        "inject grades are not approved",
        "scoring:inject_grades_review",
    ),
    UnfinishedWork(
        lambda: InjectScore.objects.filter(is_approved=True, feedback_approved=False).exclude(feedback="").count(),
        "approved inject grade has feedback awaiting approval",
        "approved inject grades have feedback awaiting approval",
        "scoring:review_inject_feedback",
    ),
    UnfinishedWork(
        lambda: Ticket.objects.filter(status__in=[Ticket.STATUS_OPEN, Ticket.STATUS_CLAIMED]).count(),
        "ticket is not resolved",
        "tickets are not resolved",
        "ticket_list",
    ),
    UnfinishedWork(
        lambda: Ticket.objects.filter(status=Ticket.STATUS_RESOLVED, is_approved=False).count(),
        "resolved ticket is not approved",
        "resolved tickets are not approved",
        "ops_review_tickets",
    ),
    UnfinishedWork(
        lambda: IncidentReport.objects.filter(is_approved=False).count(),
        "incident report is not reviewed",
        "incident reports are not reviewed",
        "scoring:review_incidents",
    ),
    UnfinishedWork(
        lambda: RedTeamScore.objects.filter(is_approved=False).count(),
        "red team finding is not approved",
        "red team findings are not approved",
        "scoring:red_team_findings",
    ),
    UnfinishedWork(
        lambda: OrangeTeamScore.objects.filter(is_approved=False).count(),
        "orange check score is not approved",
        "orange check scores are not approved",
        "scoring:review_orange",
    ),
    UnfinishedWork(
        lambda: OrangeAssignment.objects.unfinished().count(),
        "orange assignment is not scored and reviewed",
        "orange assignments are not scored and reviewed",
        "orange_team:check_list",
    ),
)


def _sentence(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}."


def close_out_warnings(event: Event | None, capture: CloseOutCapture | None = None) -> list[CloseOutWarning]:
    """Advisory notices on the same capture as the confirmation preview."""
    warnings = [
        CloseOutWarning(_sentence(count, work.one, work.many), work.url_name)
        for work in UNFINISHED_WORK
        if (count := work.count())
    ]
    warnings.extend(_scorecard_warnings(event, capture))
    return warnings


def scorecards_fingerprint(event: Event | None, standings: list[Standing] | None = None) -> str:
    """A hash of every school's scorecard from standings (by default, computed now)."""
    from .services import current_snapshots

    scorecards = {
        school_id: (snapshot.standing.team.team_number, snapshot.scorecard)
        for school_id, snapshot in current_snapshots(event, standings).items()
    }
    return _fingerprint(scorecards)


def _fingerprint(scorecards: dict[int, tuple[int, dict[str, object]]]) -> str:
    # Round-trip so int keys become strings: sort_keys raises on a dict mixing int and str keys
    normalized = json.dumps(json.loads(json.dumps(scorecards)), sort_keys=True)
    return hashlib.sha256(normalized.encode()).hexdigest()


def _scorecard_warnings(event: Event | None, capture: CloseOutCapture | None) -> list[CloseOutWarning]:
    link = "scoring:email_scorecards"
    if event is None:
        return [
            CloseOutWarning(
                "Finish grading before Close Out. Scorecard delivery needs an open event and a school roster."
            )
        ]
    from scoring.dispatch import card_fingerprint
    from scoring.dispatch_coverage import dispatch_coverage

    cohort = (
        None
        if capture is None
        else {(school, score.team_number) for school, (score, _) in capture.cards.items() if score.rank is not None}
    )
    if (coverage := dispatch_coverage(event, ranked=cohort)) is not None:
        from .services import close_out_capture

        warnings = []
        if coverage.outstanding:
            warnings.append(
                CloseOutWarning(
                    _sentence(
                        coverage.outstanding,
                        "address still needs delivery review",
                        "addresses still need delivery review",
                    ),
                    link,
                )
            )
        if coverage.without_address:
            warnings.append(
                CloseOutWarning(
                    _sentence(
                        coverage.without_address, "team has no scorecard address", "teams have no scorecard address"
                    ),
                    link,
                )
            )
        if coverage.untracked:
            warnings.append(
                CloseOutWarning(
                    _sentence(
                        coverage.untracked,
                        "ranked school has no delivery record",
                        "ranked schools have no delivery record",
                    ),
                    link,
                )
            )
        frozen = capture if capture is not None else close_out_capture(event)
        current = {
            school: card_fingerprint(score.team_number, card)
            for school, (score, card) in frozen.cards.items()
            if score.rank is not None
        }
        if any(versions != {current.get(school)} for school, versions in coverage.accepted.items()):
            warnings.append(CloseOutWarning("An accepted scorecard differs from the card being closed out.", link))
        if set(current) - coverage.accepted.keys() and coverage.complete:
            warnings.append(CloseOutWarning("A ranked school has no recorded scorecard acceptance.", link))
        return warnings
    saved = capture.saved if capture is not None else event.results.exists()
    emailed = ScorecardsEmailed.latest(event)
    if emailed is None:
        if saved:
            return []
        return [CloseOutWarning("No bulk scorecard send is recorded for this event.", link)]
    warnings = []
    if failed := emailed.failed:
        one = "scorecard email failed in the last recorded bulk send"
        many = "scorecard emails failed in the last recorded bulk send"
        warnings.append(CloseOutWarning(_sentence(failed, one, many), None if saved else link))
    if not saved:
        fingerprint = (
            scorecards_fingerprint(event)
            if capture is None
            else _fingerprint({school: (score.team_number, card) for school, (score, card) in capture.cards.items()})
        )
        if emailed.scorecards_hash != fingerprint:
            warnings.append(CloseOutWarning("The current scorecards differ from the last recorded bulk send.", link))
    return warnings
