"""The previewed Close Out and legacy receipt records used by lifecycle tests."""

from core.models import AuditLog
from registration.models import Event
from registration.services import CloseOutOutcome, close_out_capture, close_out_event


def close_reviewed_event(target: Event, actor: str) -> CloseOutOutcome:
    event = Event.objects.open()
    capture = close_out_capture(event)
    return close_out_event(
        target,
        actor,
        preview=capture.preview(event, recovery_target=target if event is None else None),
        roster_reviewed=event is None or capture.requires_roster_review,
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
