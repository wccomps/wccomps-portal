from typing import cast

from django import forms
from django.contrib import admin
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from django.utils.html import format_html
from django_stubs_ext import WithAnnotations

from core.admin import InspectionOnly, PortalModelAdmin, PortalTabularInline

from .models import DistributionStats, Packet, PacketDistribution, PacketQuerySet, email_accepted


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
        "status",
        "distribution_stats_display",
        "file_info",
        "created_at",
        "uploaded_by",
    ]
    list_filter = ["status", "send_via_email", "web_access_enabled", "created_at"]
    search_fields = ["title", "filename", "uploaded_by", "notes"]
    # Release sets event and status under the roster lock; StoredFile sets the file columns.
    readonly_fields = [
        "event",
        "status",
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
                    "status",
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
        """Keep released packets because the school-list guards depend on their release record."""
        return super().has_delete_permission(request, obj) and (obj is None or obj.status == "draft")

    def get_queryset(self, request: HttpRequest) -> QuerySet[Packet]:
        return cast(PacketQuerySet, super().get_queryset(request)).with_distribution_stats()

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
            "<td><strong>Accepted (ever):</strong> {}</td>"
            "</tr><tr>"
            "<td><strong>Latest failed:</strong> {}</td>"
            "<td><strong>Unconfirmed:</strong> {}</td>"
            "</tr><tr>"
            "<td><strong>Pending:</strong> {}</td>"
            "<td><strong>Downloaded:</strong> {}</td>"
            "</tr></table>",
            obj.total_distributions,
            obj.ever_accepted_count,
            obj.failed_count,
            obj.unconfirmed_count,
            obj.pending_count,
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
                "Email Accepted (ever)",
            ]
        )

        for packet in queryset:
            distributions = packet.distributions.annotate(accepted=email_accepted()).order_by("team__team_number")
            rows = distributions.values_list(
                "team__team_number",
                "team__team_name",
                "email_status",
                "email_sent_to",
                "email_sent_at",
                "downloaded_at",
                "download_count",
                "last_downloaded_at",
                "accepted",
            )
            for number, name, status, address, sent, downloaded, count, last, accepted in rows:
                writer.writerow(
                    [
                        packet.title,
                        number,
                        name,
                        status,
                        address,
                        sent.isoformat() if sent else "",
                        "Yes" if downloaded else "No",
                        count,
                        last.isoformat() if last else "",
                        "Yes" if accepted else "No",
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
        "packet__status",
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
