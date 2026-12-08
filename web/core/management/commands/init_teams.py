from django.core.management.base import BaseCommand
from django.db import transaction
from registration.locks import school_list_lock
from registration.models import Event

from team.models import MAX_TEAMS, Team, default_team_name, team_group_name


class Command(BaseCommand):
    help = "Initialize teams in the database"

    @transaction.atomic
    def handle(self, *args: str, **options: object) -> None:
        created_count = 0
        updated_count = 0
        school_list_lock()
        event = Event.objects.open()
        roster_locked = event is not None and event.roster_is_locked

        for team_num in range(1, MAX_TEAMS + 1):
            team_name = default_team_name(team_num)
            authentik_group = team_group_name(team_num)

            _team, created = Team.objects.get_or_create(
                team_number=team_num,
                defaults={
                    "team_name": team_name,
                    "authentik_group": authentik_group,
                    "is_active": not roster_locked,
                },
            )

            if created:
                created_count += 1
                self.stdout.write(self.style.SUCCESS(f"Created {team_name}"))
            else:
                updated_count += 1
                self.stdout.write(self.style.WARNING(f"{team_name} already exists"))

        self.stdout.write(
            self.style.SUCCESS(f"\nInitialization complete: {created_count} created, {updated_count} already existed")
        )
