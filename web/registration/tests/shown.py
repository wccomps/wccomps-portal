"""Test helpers: a new event as a page posts it."""

from datetime import date

from registration.models import Event, Season
from registration.services import CloseOutOutcome, NewEvent, NewSeason, close_out_capture, close_out_event


def new_event(name: str, day: date, event_type: str, season: NewSeason | None = None) -> NewEvent:
    """A NewEvent as a page would post it now: with the id of the season it shows as active."""
    active = Season.objects.active()
    return NewEvent(name, day, event_type, active.pk if active else None, season)


def close_reviewed_event(target: Event | NewEvent, actor: str) -> CloseOutOutcome:
    event = Event.objects.open()
    return close_out_event(target, actor, preview=close_out_capture(event).preview(event))
