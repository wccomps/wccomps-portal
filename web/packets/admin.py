from typing import cast

from django import forms
from django.contrib import admin
from django.db.models import Model, QuerySet
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from django.utils.html import format_html
from django_stubs_ext import WithAnnotations

from core.admin import InspectionOnly, PortalModelAdmin, PortalTabularInline

from .models import SENT_STATUSES, DistributionStats, Packet, PacketDistribution, PacketQuerySet


class _PacketStatusFilter(admin.SimpleListFilter):
    title = "status"
    parameter_name = "status__exact"
    status_field = "status"

    def lookups(self, request: HttpRequest, model_admin: admin.ModelAdmin[Model]) -> list[tuple[str, str]]:
        return list(Packet.STATUS_CHOICES.items())

    def queryset(self, request: HttpRequest, queryset: QuerySet[Model]) -> QuerySet[Model] | None:
        value = self.value()
        if value in SENT_STATUSES:
            return queryset.filter(**{f"{self.status_field}__in": SENT_STATUSES})
        if value:
            return queryset.filter(**{self.status_field: value})
        return None


class _DistributionPacketStatusFilter(_PacketStatusFilter):
    title = "packet status"
    parameter_name = "packet__status__exact"
    status_field = "packet__status"


class PacketDistributionInline(InspectionOnly[Packet], PortalTabularInline[PacketDistribution, Packet]):
    model = PacketDistribution
    extra = 0
    fields = [
        "team",
        "email_status",
        "email_sent_to",
        "email_sent_at",
        "download_count",
        "downloaded_at",
    ]


@admin.register(Packet)
class PacketAdmin(PortalModelAdmin[Packet]):
    list_display = [
        "title",
        "release_state",
        "distribution_stats_display",
        "file_info",
        "created_at",
        "uploaded_by",
    ]
    list_filter = [_PacketStatusFilter, "send_via_email", "web_access_enabled", "created_at"]
    search_fields = ["title", "filename", "uploaded_by", "notes"]
    # Sending sets event and status (set here, they would skip the open event checks); StoredFile sets the file columns
    readonly_fields = [
        "event",
        "release_state",
        "send_via_email",
        "actual_distribution_time",
        "created_at",
        "updated_at",
        "filename",
        "file_size",
        "mime_type",
        "distribution_stats_display",
    ]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False  # a packet comes in through the upload page, which stores its file as StoredFile says

    fieldsets = [
        (
            "Packet Information",
            {
                "fields": [
                    "title",
                    "event",
                    "release_state",
                    "filename",
                    "mime_type",
                    "file_size",
                    "notes",
                    "uploaded_by",
                ]
            },
        ),
        (
            "Distribution Settings",
            {
                "fields": [
                    "send_via_email",
                    "web_access_enabled",
                    "actual_distribution_time",
                ]
            },
        ),
        (
            "Statistics",
            {
                "fields": ["distribution_stats_display"],
            },
        ),
        (
            "Timestamps",
            {
                "fields": ["created_at", "updated_at"],
                "classes": ["collapse"],
            },
        ),
    ]
    inlines = [PacketDistributionInline]
    actions = ["export_distribution_report"]

    def save_model(self, request: HttpRequest, obj: Packet, form: forms.ModelForm[Packet], change: bool) -> None:
        if form.changed_data:
            obj.save(update_fields=[*form.changed_data, "updated_at"])

    def has_delete_permission(self, request: HttpRequest, obj: Packet | None = None) -> bool:
        """Only drafts: a sent packet reached the teams, and the school list guards count it as sent."""
        return super().has_delete_permission(request, obj) and (obj is None or obj.status == "draft")

    def get_queryset(self, request: HttpRequest) -> QuerySet[Packet]:
        return cast(PacketQuerySet, super().get_queryset(request)).with_distribution_stats()

    @admin.display(description="Status", ordering="status")
    def release_state(self, obj: Packet) -> str:
        return obj.release_label

    @admin.display(description="File")
    def file_info(self, obj: Packet) -> str:
        size_kb = obj.file_size / 1024
        size_str = f"{size_kb:.1f} KB" if size_kb < 1024 else f"{size_kb / 1024:.1f} MB"
        return format_html(
            "{}<br><small>{} ({})</small>",
            obj.filename,
            obj.mime_type,
            size_str,
        )

    @admin.display(description="Distribution Stats")
    def distribution_stats_display(self, obj: WithAnnotations[Packet, DistributionStats]) -> str:
        return format_html(
            '<table style="width: 100%;"><tr>'
            "<td><strong>Total:</strong> {}</td>"
            "<td><strong>Sent:</strong> {}</td>"
            "</tr><tr>"
            "<td><strong>Failed:</strong> {}</td>"
            "<td><strong>Downloaded:</strong> {}</td>"
            "</tr></table>",
            obj.total_distributions,
            obj.sent_count,
            obj.failed_count,
            obj.downloaded_count,
        )

    @admin.action(description="Export distribution report to CSV")
    def export_distribution_report(self, request: HttpRequest, queryset: QuerySet[Packet]) -> HttpResponse:
        from core.csv_export import csv_writer

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="packet_distribution_report.csv"'

        writer = csv_writer(response)
        writer.writerow(
            [
                "Packet Title",
                "Team Number",
                "Team Name",
                "Email Status",
                "Email Sent To",
                "Email Sent At",
                "Downloaded",
                "Download Count",
                "Last Downloaded",
            ]
        )

        for packet in queryset:
            for dist in packet.distributions.select_related("team").order_by("team__team_number"):
                writer.writerow(
                    [
                        packet.title,
                        dist.team.team_number,
                        dist.team.team_name,
                        dist.email_status,
                        dist.email_sent_to,
                        dist.email_sent_at.isoformat() if dist.email_sent_at else "",
                        "Yes" if dist.downloaded_at else "No",
                        dist.download_count,
                        dist.last_downloaded_at.isoformat() if dist.last_downloaded_at else "",
                    ]
                )

        return response


@admin.register(PacketDistribution)
class PacketDistributionAdmin(PortalModelAdmin[PacketDistribution]):
    list_display = [
        "packet",
        "team",
        "email_status",
        "email_sent_to",
        "email_sent_at",
        "download_info",
    ]
    list_filter = [
        "email_status",
        "web_access_enabled",
        _DistributionPacketStatusFilter,
        "email_sent_at",
        "downloaded_at",
    ]
    search_fields = [
        "packet__title",
        "team__team_name",
        "team__team_number",
        "email_sent_to",
        "downloaded_by",
    ]
    readonly_fields = [
        "packet",
        "team",
        "email_status",
        "email_sent_to",
        "email_sent_at",
        "email_error_message",
        "downloaded_at",
        "last_downloaded_at",
        "download_count",
        "downloaded_by",
        "created_at",
        "updated_at",
    ]
    fieldsets = [
        (
            "Basic Information",
            {
                "fields": ["packet", "team"],
            },
        ),
        (
            "Email Delivery",
            {
                "fields": [
                    "email_status",
                    "email_sent_to",
                    "email_sent_at",
                    "email_error_message",
                ]
            },
        ),
        (
            "Web Access",
            {
                "fields": [
                    "web_access_enabled",
                    "downloaded_at",
                    "download_count",
                    "last_downloaded_at",
                    "downloaded_by",
                ]
            },
        ),
        (
            "Timestamps",
            {
                "fields": ["created_at", "updated_at"],
                "classes": ["collapse"],
            },
        ),
    ]

    def lookup_allowed(self, lookup: str, value: str, request: HttpRequest) -> bool:
        return lookup == _DistributionPacketStatusFilter.parameter_name or super().lookup_allowed(
            lookup, value, request
        )

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: PacketDistribution | None = None) -> bool:
        return False

    def save_model(
        self, request: HttpRequest, obj: PacketDistribution, form: forms.ModelForm[PacketDistribution], change: bool
    ) -> None:
        if form.changed_data:
            obj.save(update_fields=["web_access_enabled", "updated_at"])

    @admin.display(description="Downloads")
    def download_info(self, obj: PacketDistribution) -> str:
        if obj.download_count > 0:
            return format_html(
                "{} download(s)<br><small>Last: {}</small>",
                obj.download_count,
                timezone.localtime(obj.last_downloaded_at).strftime("%Y-%m-%d %H:%M")
                if obj.last_downloaded_at
                else "Never",
            )
        return "Not downloaded"
