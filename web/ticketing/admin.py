from django import forms
from django.contrib import admin
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from registration.locks import SCHOOL_LIST_BUSY, try_school_list_read_lock
from registration.models import Event

from core.admin import PortalModelAdmin, PortalTabularInline
from team.models import Team

from .forms import TicketCategoryForm
from .models import (
    CommentRateLimit,
    Ticket,
    TicketAttachment,
    TicketCategory,
    TicketComment,
    TicketHistory,
)


class TicketAttachmentInline(PortalTabularInline[TicketAttachment, Ticket]):
    model = TicketAttachment
    extra = 0
    readonly_fields = ["uploaded_at", "uploaded_by", "filename", "mime_type"]
    fields = ["filename", "mime_type", "uploaded_by", "uploaded_at"]

    def has_add_permission(self, request: HttpRequest, obj: Ticket | None = None) -> bool:
        return False


class TicketCommentInline(PortalTabularInline[TicketComment, Ticket]):
    model = TicketComment
    extra = 0
    readonly_fields = ["posted_at", "author"]
    fields = ["author", "comment_text", "posted_at"]


class TicketHistoryInline(PortalTabularInline[TicketHistory, Ticket]):
    model = TicketHistory
    extra = 0
    readonly_fields = ["timestamp", "action", "actor"]
    fields = ["action", "actor", "details", "timestamp"]

    def has_add_permission(self, request: HttpRequest, obj: Ticket | None = None) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Ticket | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Ticket | None = None) -> bool:
        return False


@admin.register(TicketCategory)
class TicketCategoryAdmin(PortalModelAdmin[TicketCategory]):
    form = TicketCategoryForm
    list_display = ["display_name", "points", "get_steps_count", "variable_points", "user_creatable", "sort_order"]
    list_filter = ["variable_points", "user_creatable"]
    ordering = ["sort_order", "display_name"]
    fieldsets = (
        (None, {"fields": ("display_name", "points", "playbook", "sort_order")}),
        (
            "Ticket Fields",
            {
                "fields": ("required_fields", "optional_fields"),
            },
        ),
        (
            "Variable Points",
            {
                "fields": (
                    "variable_points",
                    "variable_cost_note",
                    "min_points",
                    "max_points",
                ),
                "description": "Configure when point costs vary per ticket.",
            },
        ),
        ("Visibility", {"fields": ("user_creatable",)}),
    )

    @admin.display(description="Playbook")
    def get_steps_count(self, obj: TicketCategory) -> str:
        count = len(obj.steps)
        return f"{count} step{'s' if count != 1 else ''}" if count else "No steps"


class _TicketAdminForm(forms.ModelForm[Ticket]):
    def clean(self) -> dict[str, object]:
        cleaned = super().clean() or {}
        if not try_school_list_read_lock():
            raise forms.ValidationError(SCHOOL_LIST_BUSY)

        # The admin wraps the POST in a transaction. Keep concurrent lifecycle changes intact.
        try:
            self.instance.refresh_from_db(from_queryset=Ticket.objects.select_for_update())
        except Ticket.DoesNotExist:
            raise forms.ValidationError("This ticket was removed while you were editing it.") from None
        team = cleaned.get("team")
        if not isinstance(team, Team):
            return cleaned
        if team.pk != self.instance.team_id:
            if self.instance.is_approved and self.instance.points_charged:
                self.add_error("team", "A ticket with an approved charge cannot be moved to another team.")
            elif Event.objects.with_locked_roster().filter(is_active=True).exists():
                self.add_error("team", "This ticket's team cannot be changed after the event roster is locked.")
        return cleaned


@admin.register(Ticket)
class TicketAdmin(PortalModelAdmin[Ticket]):
    form = _TicketAdminForm
    list_display = [
        "ticket_number",
        "team",
        "category",
        "status",
        "assigned_to",
        "points_charged",
        "created_at",
    ]
    list_filter = ["status", "category", "team"]
    search_fields = ["ticket_number", "title", "hostname", "service_name"]
    ordering = ["-created_at"]
    readonly_fields = [
        "ticket_number",
        "category",
        "status",
        "assigned_to",
        "assigned_at",
        "resolved_by",
        "resolved_at",
        "resolution_notes",
        "points_charged",
        "thread_archive_scheduled_at",
        "created_at",
        "updated_at",
    ]
    inlines = [TicketAttachmentInline, TicketCommentInline, TicketHistoryInline]
    actions = ["export_as_csv"]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Ticket | None = None) -> bool:
        return False

    fieldsets = (
        ("Identity", {"fields": ("ticket_number", "team", "status")}),
        (
            "Content",
            {
                "fields": (
                    "category",
                    "title",
                    "description",
                    "hostname",
                    "ip_address",
                    "service_name",
                )
            },
        ),
        (
            "Assignment",
            {
                "fields": (
                    "assigned_to",
                    "assigned_at",
                )
            },
        ),
        (
            "Resolution",
            {
                "fields": (
                    "resolved_by",
                    "resolved_at",
                    "resolution_notes",
                    "points_charged",
                )
            },
        ),
        (
            "Discord",
            {
                "fields": (
                    "discord_thread_id",
                    "thread_archive_scheduled_at",
                )
            },
        ),
        ("Audit", {"fields": ("created_at", "updated_at")}),
    )

    def save_model(self, request: HttpRequest, obj: Ticket, form: forms.ModelForm[Ticket], change: bool) -> None:
        fields = [*form.changed_data, "updated_at"]
        if "discord_thread_id" in fields:
            # The recorded ticket message was in the old thread.
            obj.discord_ticket_message_id = None
            fields.append("discord_ticket_message_id")
        obj.save(update_fields=fields)

    @admin.action(description="Export selected tickets as CSV")
    def export_as_csv(self, request: HttpRequest, queryset: QuerySet[Ticket]) -> HttpResponse:
        from core.csv_export import csv_writer

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="tickets.csv"'

        writer = csv_writer(response)
        writer.writerow(
            [
                "Ticket Number",
                "Team",
                "Team Number",
                "Category",
                "Title",
                "Description",
                "Status",
                "Hostname",
                "IP Address",
                "Service Name",
                "Assigned To",
                "Points Charged",
                "Created At",
                "Resolved At",
                "Resolution Notes",
            ]
        )

        for ticket in queryset:
            assigned_to_name = str(ticket.assigned_to) if ticket.assigned_to else ""
            writer.writerow(
                [
                    ticket.ticket_number,
                    ticket.team.team_name,
                    ticket.team.team_number,
                    ticket.category.display_name if ticket.category else "",
                    ticket.title,
                    ticket.description,
                    ticket.status,
                    ticket.hostname or "",
                    ticket.ip_address or "",
                    ticket.service_name or "",
                    assigned_to_name,
                    ticket.points_charged,
                    timezone.localtime(ticket.created_at).strftime("%Y-%m-%d %H:%M:%S"),
                    timezone.localtime(ticket.resolved_at).strftime("%Y-%m-%d %H:%M:%S") if ticket.resolved_at else "",
                    ticket.resolution_notes or "",
                ]
            )

        return response


@admin.register(TicketAttachment)
class TicketAttachmentAdmin(PortalModelAdmin[TicketAttachment]):
    list_display = ["filename", "ticket", "uploaded_by", "uploaded_at"]
    list_filter = ["uploaded_at"]
    search_fields = ["filename", "ticket__ticket_number"]
    ordering = ["-uploaded_at"]
    readonly_fields = ["filename", "mime_type", "uploaded_at"]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False


@admin.register(TicketComment)
class TicketCommentAdmin(PortalModelAdmin[TicketComment]):
    list_display = ["ticket", "author", "posted_at"]
    list_filter = ["posted_at"]
    search_fields = ["ticket__ticket_number", "comment_text"]
    ordering = ["-posted_at"]
    readonly_fields = ["posted_at"]


@admin.register(TicketHistory)
class TicketHistoryAdmin(PortalModelAdmin[TicketHistory]):
    list_display = ["ticket", "action", "actor", "timestamp"]
    list_filter = ["action", "timestamp"]
    search_fields = ["ticket__ticket_number"]
    ordering = ["-timestamp"]
    readonly_fields = ["timestamp"]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: TicketHistory | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: TicketHistory | None = None) -> bool:
        return False


@admin.register(CommentRateLimit)
class CommentRateLimitAdmin(PortalModelAdmin[CommentRateLimit]):
    list_display = ["ticket", "actor_key", "posted_at"]
    list_filter = ["posted_at"]
    search_fields = ["ticket__ticket_number", "actor_key"]
    ordering = ["-posted_at"]
    readonly_fields = ["posted_at"]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False
