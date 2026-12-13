from django import forms
from django.contrib import admin
from django.forms.models import model_to_dict
from django.http import HttpRequest
from django.urls import reverse
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.html import format_html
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

    def get_readonly_fields(self, request: HttpRequest, obj: OrangeCheck | None = None) -> tuple[str, ...]:
        return ("points", "criterion_type") if _has_grading_work(obj) else ()

    def has_add_permission(self, request: HttpRequest, obj: OrangeCheck | None = None) -> bool:
        return not _has_grading_work(obj) and super().has_add_permission(request, obj)

    def has_delete_permission(self, request: HttpRequest, obj: OrangeCheck | None = None) -> bool:
        return not _has_grading_work(obj) and super().has_delete_permission(request, obj)


def _has_grading_work(check: OrangeCheck | None) -> bool:
    return bool(check and check.assignments.with_grading_work().exists())


class OrangeAssignmentResultInline(PortalTabularInline[OrangeAssignmentResult, OrangeAssignment]):
    model = OrangeAssignmentResult
    extra = 0

    def has_add_permission(self, request: HttpRequest, obj: OrangeAssignment | None = None) -> bool:
        return not (obj and obj.status_info.scored) and super().has_add_permission(request, obj)

    def has_change_permission(self, request: HttpRequest, obj: OrangeAssignment | None = None) -> bool:
        return not (obj and obj.status_info.scored) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request: HttpRequest, obj: OrangeAssignment | None = None) -> bool:
        return not (obj and obj.status_info.scored) and super().has_delete_permission(request, obj)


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

    def get_readonly_fields(self, request: HttpRequest, obj: OrangeCheck | None = None) -> tuple[str, ...]:
        return ("max_points", "rubric_editor") if _has_grading_work(obj) else ()

    @admin.display(description="Scoring rubric")
    def rubric_editor(self, obj: OrangeCheck) -> str:
        return format_html(
            '<a href="{}">Edit the rubric in the Orange Team portal</a>',
            reverse("orange_team:check_edit", args=[obj.pk]),
        )


def _grading_version(assignment: OrangeAssignment) -> str:
    event_id = Event.objects.filter(is_active=True).values_list("pk", flat=True).first()
    roster = school_binding(event_id, Team.objects.all())
    state = (roster, assignment.pk, model_to_dict(assignment))
    return salted_hmac("orange-admin-edit", repr(state), algorithm="sha256").hexdigest()


class _AssignmentAdminForm(forms.ModelForm[OrangeAssignment]):
    roster = forms.CharField(widget=forms.HiddenInput)

    def get_initial_for_field(self, field: forms.Field, field_name: str) -> object:
        if field_name == "roster":
            return _grading_version(self.instance)
        return super().get_initial_for_field(field, field_name)

    def clean(self) -> dict[str, object]:
        cleaned = super().clean() or {}
        if not try_school_list_read_lock():
            raise forms.ValidationError(SCHOOL_LIST_BUSY)
        current = (
            OrangeAssignment.objects.select_for_update().filter(pk=self.instance.pk).first()
            if self.instance.pk
            else self.instance
        )
        if current is None or not constant_time_compare(cleaned.get("roster", ""), _grading_version(current)):
            raise forms.ValidationError("The assignment or team roster changed. Reload before saving.")
        team = current.team if current.status_info.scored else cleaned.get("team")
        if current.pk and team != current.team:
            raise forms.ValidationError("The team changed. Reload before grading.")
        if team and Event.objects.omitted_slots().filter(pk=team.pk).exists():
            field = "team" if "team" in self.fields else None
            self.add_error(field, "This team has no school in the locked event roster.")
        return cleaned


@admin.register(OrangeAssignment)
class OrangeAssignmentAdmin(PortalModelAdmin[OrangeAssignment]):
    form = _AssignmentAdminForm
    list_display = ("orange_check", "user", "team", "status", "score", "submitted_at")
    list_filter = ("status",)
    search_fields = ("user__username", "team__team_name")
    inlines = [OrangeAssignmentResultInline]

    def get_readonly_fields(self, request: HttpRequest, obj: OrangeAssignment | None = None) -> tuple[str, ...]:
        fields = ("status", "submitted_at", "reviewed_at", "reviewed_by")
        if obj and obj.status_info.scored:
            return (*fields, "orange_check", "team", "user", "score")
        return (*fields, "orange_check") if obj else fields

    def save_model(
        self, request: HttpRequest, obj: OrangeAssignment, form: forms.ModelForm[OrangeAssignment], change: bool
    ) -> None:
        if obj.status_info.scored:
            obj.save(update_fields=["notes", "evaluator_notes"])
        else:
            super().save_model(request, obj, form, change)


@admin.register(OrangeFollowUp)
class OrangeFollowUpAdmin(PortalModelAdmin[OrangeFollowUp]):
    list_display = ("user", "assignment", "remind_at", "dismissed")
    list_filter = ("dismissed",)
