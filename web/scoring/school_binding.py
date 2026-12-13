from collections.abc import Iterable

from django.utils.crypto import salted_hmac
from registration.models import EventTeamAssignment

from team.models import SchoolInfo, Team


def school_binding(event_id: int | None, teams: Iterable[Team]) -> str:
    """Sign the score target slots and both sources of school ownership, without exposing school data."""
    slots = sorted((team.pk, team.team_number, team.is_active, team.school_revision) for team in teams)
    ids = [slot[0] for slot in slots]
    schools = dict(SchoolInfo.objects.filter(team_id__in=ids).values_list("team_id", "school_id"))
    assignments = (
        dict(EventTeamAssignment.objects.filter(event_id=event_id, team_id__in=ids).values_list("team_id", "school_id"))
        if event_id is not None
        else {}
    )
    binding = [(slot, schools.get(slot[0]), assignments.get(slot[0])) for slot in slots]
    return salted_hmac("scoring-school-binding", repr((event_id, binding)), algorithm="sha256").hexdigest()
