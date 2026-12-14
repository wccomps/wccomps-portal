from django.contrib import admin, messages
from django.db.models import QuerySet
from django.forms import ModelForm
from django.http import HttpRequest

from core.admin import PortalModelAdmin, PortalTabularInline

from .models import (
    Event,
    EventTeamAssignment,
    RegistrationContact,
    RegistrationEventEnrollment,
    Season,
    TeamRegistration,
)
from .services import event_delete_problem, season_delete_problem


class RegistrationContactInline(PortalTabularInline[RegistrationContact, TeamRegistration]):
    model = RegistrationContact
    extra = 0


class RegistrationEventEnrollmentInline(PortalTabularInline[RegistrationEventEnrollment, TeamRegistration]):
    model = RegistrationEventEnrollment
    extra = 0
    readonly_fields = ["event", "enrolled_at"]

    def has_add_permission(self, request: HttpRequest, obj: TeamRegistration | None = None) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: TeamRegistration | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: TeamRegistration | None = None) -> bool:
        return False


@admin.register(TeamRegistration)
class TeamRegistrationAdmin(PortalModelAdmin[TeamRegistration]):
    list_display = [
        "school_name",
        "status",
        "submitted_at",
        "approved_at",
        "approved_by",
    ]
    list_filter = ["status", "submitted_at", "approved_at"]
    search_fields = ["school_name", "contacts__email", "contacts__name"]
    readonly_fields = [
        "school",
        "school_name",
        "submitted_at",
        "status",
        "approved_at",
        "approved_by",
        "rejection_reason",
    ]
    ordering = ["-submitted_at"]
    inlines = [RegistrationContactInline, RegistrationEventEnrollmentInline]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: TeamRegistration | None = None) -> bool:
        return False

    def save_model(
        self, request: HttpRequest, obj: TeamRegistration, form: ModelForm[TeamRegistration], change: bool
    ) -> None:
        obj.save(update_fields=form.changed_data)


@admin.register(Season)
class SeasonAdmin(PortalModelAdmin[Season]):
    list_display = ["name", "year", "is_active", "created_at"]
    list_filter = ["is_active"]
    ordering = ["-year"]
    # Season.activate is the only writer: it takes the school list lock and deactivates the others
    readonly_fields = ["is_active"]
    actions = ["activate_season"]
    fieldsets = [
        (
            None,
            {
                "fields": ["name", "year", "is_active"],
                "description": 'To make a season the active one, tick it on the Seasons list and run "Make the '
                'selected season the active one" from the Action menu, or check Active Season on its portal page.',
            },
        )
    ]

    @admin.action(description="Make the selected season the active one")
    def activate_season(self, request: HttpRequest, queryset: QuerySet[Season]) -> None:
        if queryset.count() != 1:
            self.message_user(request, "Select exactly one season to activate.", level=messages.ERROR)
            return
        season = queryset.get()
        season.activate()
        self.message_user(request, f"{season} is now the active season.")

    def has_delete_permission(self, request: HttpRequest, obj: Season | None = None) -> bool:
        # The admin also asks per selected object in a bulk delete; the registration pages say why
        if obj is not None and season_delete_problem(obj):
            return False
        return super().has_delete_permission(request, obj)


class EventTeamAssignmentInline(PortalTabularInline[EventTeamAssignment, Event]):
    """Shown only: assignments are set through registration.services."""

    model = EventTeamAssignment
    extra = 0

    def has_add_permission(self, request: HttpRequest, obj: Event | None = None) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Event | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Event | None = None) -> bool:
        return False


@admin.register(Event)
class EventAdmin(PortalModelAdmin[Event]):
    list_display = [
        "name",
        "season",
        "event_type",
        "date",
        "registration_open",
        "is_active",
        "is_finalized",
    ]
    list_filter = ["season", "event_type", "registration_open", "is_active", "is_finalized"]
    ordering = ["season", "date"]
    inlines = [EventTeamAssignmentInline]
    # Opening an event here would skip recording the school list at it; the school list import and Close Out open
    # events. Only Close Out writes is_finalized, under the school list lock, after freezing the results.
    readonly_fields = ["is_active", "is_finalized", "roster_state"]

    def has_delete_permission(self, request: HttpRequest, obj: Event | None = None) -> bool:
        # The admin also asks per selected object in a bulk delete; the registration pages say why
        if obj is not None and event_delete_problem(obj):
            return False
        return super().has_delete_permission(request, obj)

    def save_model(self, request: HttpRequest, obj: Event, form: ModelForm[Event], change: bool) -> None:
        if not change:
            super().save_model(request, obj, form, change)
            return
        # A full save could undo a transition made while this form was open.
        kept = ("id", "is_active", "is_finalized", "roster_state")
        obj.save(update_fields=[f.name for f in Event._meta.concrete_fields if f.name not in kept])


@admin.register(RegistrationContact)
class RegistrationContactAdmin(PortalModelAdmin[RegistrationContact]):
    list_display = ["name", "email", "role", "registration"]
    list_filter = ["role"]
    search_fields = ["name", "email", "registration__school_name"]
