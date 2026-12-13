"""Test helpers: a new event as a page posts it."""

from datetime import date

from core.models import AuditLog
from registration.models import Event, Season
from registration.services import CloseOutOutcome, NewEvent, NewSeason, close_out_capture, close_out_event


def new_event(name: str, day: date, event_type: str, season: NewSeason | None = None) -> NewEvent:
    """A NewEvent as a page would post it now: with the id of the season it shows as active."""
    active = Season.objects.active()
    return NewEvent(name, day, event_type, active.pk if active else None, season)


def close_reviewed_event(target: Event | NewEvent, actor: str) -> CloseOutOutcome:
    event = Event.objects.open()
    capture = close_out_capture(event)
    return close_out_event(
        target, actor, preview=capture.preview(event), roster_reviewed=capture.requires_roster_review
    )


def legacy_bulk_receipt(event: Event | None, sent: int, failed: int, fingerprint: str) -> None:
    event_id = event.pk if event else None
    AuditLog.objects.create(
        action="scorecards_emailed",
        admin_user="gold",
        target_entity="event",
        target_id=event_id or 0,
        details={"event": event_id, "teams": sent, "failed": failed, "scorecards_hash": fingerprint},
    )
