from django import forms
from django.contrib import admin
from django.utils.crypto import constant_time_compare
from registration.locks import SCHOOL_LIST_BUSY, try_school_list_read_lock
from registration.models import Event
from scoring.school_binding import school_binding

from core.admin import PortalModelAdmin, PortalTabularInline
from orange_team.models import (
    OrangeAssignment,
    OrangeAssignmentResult,
    OrangeCheck,
    OrangeCheckCriterion,
    OrangeCheckIn,
    OrangeFollowUp,
)
from team.models import Team


class OrangeCheckCriterionInline(PortalTabularInline[OrangeCheckCriterion, OrangeCheck]):
    model = OrangeCheckCriterion
    extra = 1


class OrangeAssignmentResultInline(PortalTabularInline[OrangeAssignmentResult, OrangeAssignment]):
    model = OrangeAssignmentResult
    extra = 0


@admin.register(OrangeCheckIn)
class OrangeCheckInAdmin(PortalModelAdmin[OrangeCheckIn]):
    list_display = ("user", "checked_in_at", "checked_out_at", "is_active")
    list_filter = ("is_active",)
    search_fields = ("user__username",)


@admin.register(OrangeCheck)
class OrangeCheckAdmin(PortalModelAdmin[OrangeCheck]):
    list_display = ("title", "scheduled_at", "created_by", "created_at")
    search_fields = ("title",)
    inlines = [OrangeCheckCriterionInline]


def _grading_roster() -> str:
    event_id = Event.objects.filter(is_active=True).values_list("pk", flat=True).first()
    return school_binding(event_id, Team.objects.all())


class _AssignmentAdminForm(forms.ModelForm[OrangeAssignment]):
    roster = forms.CharField(widget=forms.HiddenInput, initial=_grading_roster)

    def clean(self) -> dict[str, object]:
        cleaned = super().clean() or {}
        if not try_school_list_read_lock():
            raise forms.ValidationError(SCHOOL_LIST_BUSY)
        team = cleaned.get("team")
        if not constant_time_compare(cleaned.get("roster", ""), _grading_roster()) or (
            self.instance.pk and team != self.instance.team
        ):
            raise forms.ValidationError("The team or school changed. Reload before grading.")
        if team and Event.objects.omitted_slots().filter(pk=team.pk).exists():
            self.add_error("team", "This team has no school in the locked event roster.")
        return cleaned


@admin.register(OrangeAssignment)
class OrangeAssignmentAdmin(PortalModelAdmin[OrangeAssignment]):
    form = _AssignmentAdminForm
    list_display = ("orange_check", "user", "team", "status", "score", "submitted_at")
    list_filter = ("status",)
    search_fields = ("user__username", "team__team_name")
    inlines = [OrangeAssignmentResultInline]


@admin.register(OrangeFollowUp)
class OrangeFollowUpAdmin(PortalModelAdmin[OrangeFollowUp]):
    list_display = ("user", "assignment", "remind_at", "dismissed")
    list_filter = ("dismissed",)
