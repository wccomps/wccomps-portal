from django.contrib import admin
from django.db import transaction
from django.db.models import Q, QuerySet
from django.forms import ModelForm
from django.http import HttpRequest, HttpResponse
from django.template.loader import render_to_string
from django.utils.html import format_html
from registration.locks import school_list_lock
from registration.models import Event

from core.admin import PortalModelAdmin

from .models import (
    DiscordLink,
    LinkAttempt,
    LinkRateLimit,
    LinkToken,
    SchoolInfo,
    Team,
    frozen_activation_problem,
    single_account,
)


def _password_reset_button(team: Team) -> str:
    # The add page has no team yet; with several accounts per team, their passwords are managed in Authentik
    if team._state.adding or not single_account():
        return ""
    return render_to_string("admin/includes/team_password_reset.html", {"team_number": team.team_number})


class TeamAdminForm(ModelForm[Team]):
    def clean(self) -> dict[str, object]:
        cleaned = super().clean() or {}
        number = cleaned.get("team_number", self.instance.team_number)
        if cleaned.get("is_active") and isinstance(number, int) and (problem := frozen_activation_problem([number])):
            self.add_error("is_active", problem)
        return cleaned


@admin.register(Team)
class TeamAdmin(PortalModelAdmin[Team]):
    form = TeamAdminForm
    list_display = [
        "team_number",
        "team_name",
        "authentik_group",
        "is_active",
        "member_count",
        "created_at",
    ]
    list_filter = ["is_active", "created_at"]
    search_fields = ["team_name", "authentik_group"]
    ordering = ["team_number"]
    readonly_fields = ["created_at", "updated_at", "ticket_counter", "password_reset"]

    def get_readonly_fields(self, request: HttpRequest, obj: Team | None = None) -> list[str]:
        if (
            obj is not None
            and Event.objects.exclude(roster_state=Event.RosterState.SETUP)
            .filter(Q(is_active=True) | Q(team_assignments__team=obj))
            .exists()
        ):
            return [*self.readonly_fields, "team_number"]
        return self.readonly_fields

    def changeform_view(
        self,
        request: HttpRequest,
        object_id: str | None = None,
        form_url: str = "",
        extra_context: dict[str, object] | None = None,
    ) -> HttpResponse:
        if request.method == "POST":
            with transaction.atomic():
                school_list_lock()
                return super().changeform_view(request, object_id, form_url, extra_context)
        return super().changeform_view(request, object_id, form_url, extra_context)

    def has_delete_permission(self, request: HttpRequest, obj: Team | None = None) -> bool:
        # Teams are fixed slots from init_teams; deleting one would take its season history with it
        return False

    def get_queryset(self, request: HttpRequest) -> QuerySet[Team]:
        return super().get_queryset(request).with_active_member_count()  # type: ignore[attr-defined, no-any-return]

    @admin.display(description="Password")
    def password_reset(self, obj: Team) -> str:
        return _password_reset_button(obj)

    @admin.display(description="Members")
    def member_count(self, obj: Team) -> int:
        return obj.get_member_count()


@admin.register(DiscordLink)
class DiscordLinkAdmin(PortalModelAdmin[DiscordLink]):
    list_display = [
        "discord_username",
        "user",
        "team",
        "is_active",
        "linked_at",
    ]
    list_filter = ["is_active", "team", "linked_at"]
    search_fields = ["discord_username", "user__username"]
    readonly_fields = ["linked_at", "unlinked_at"]
    ordering = ["-linked_at"]

    # Links come from /link and are deactivated by unlink_discord_links; editing team or user here would put
    # DiscordLink.team out of sync with the user's Authentik group, which DiscordLink.seat() refuses on role sync.
    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: DiscordLink | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: DiscordLink | None = None) -> bool:
        return False


@admin.register(LinkToken)
class LinkTokenAdmin(PortalModelAdmin[LinkToken]):
    list_display = ["token", "discord_username", "used", "expires_at", "created_at"]
    list_filter = ["used", "expires_at"]
    search_fields = ["discord_username", "token"]
    readonly_fields = ["created_at"]
    ordering = ["-created_at"]


@admin.register(LinkAttempt)
class LinkAttemptAdmin(PortalModelAdmin[LinkAttempt]):
    list_display = [
        "discord_username",
        "authentik_username",
        "team",
        "success",
        "created_at",
    ]
    list_filter = ["success", "team", "created_at"]
    search_fields = ["discord_username", "authentik_username"]
    readonly_fields = ["created_at"]
    ordering = ["-created_at"]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False


@admin.register(LinkRateLimit)
class LinkRateLimitAdmin(PortalModelAdmin[LinkRateLimit]):
    list_display = ["discord_id", "attempted_at"]
    list_filter = ["attempted_at"]
    search_fields = ["discord_id"]
    readonly_fields = ["attempted_at"]
    ordering = ["-attempted_at"]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False


@admin.register(SchoolInfo)
class SchoolInfoAdmin(PortalModelAdmin[SchoolInfo]):
    list_display = [
        "school_display",
        "team",
        "contact_email",
        "secondary_email",
        "updated_at",
    ]
    list_select_related = ["school", "team"]
    search_fields = ["school__name", "contact_email", "team__team_name"]
    # password mirrors the team account's Authentik password for packet emails; editing it here would change
    # only this copy, so it's set solely by the credential resets in core.authentik_utils.
    exclude = ["password"]
    readonly_fields = ["team", "school", "created_at", "updated_at", "updated_by", "password_with_reset"]
    ordering = ["team__team_number"]
    actions = ["export_as_csv", "import_from_csv"]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: SchoolInfo | None = None) -> bool:
        return False

    def changeform_view(
        self,
        request: HttpRequest,
        object_id: str | None = None,
        form_url: str = "",
        extra_context: dict[str, object] | None = None,
    ) -> HttpResponse:
        if request.method == "POST":
            # Take the same lock as dispatch before reading or changing the school's current contacts.
            with transaction.atomic():
                school_list_lock()
                return super().changeform_view(request, object_id, form_url, extra_context)
        return super().changeform_view(request, object_id, form_url, extra_context)

    def save_model(self, request: HttpRequest, obj: SchoolInfo, form: ModelForm[SchoolInfo], change: bool) -> None:
        # Only what this page edits: a full save could write back a password or school changed since it loaded
        obj.save(update_fields=["contact_email", "secondary_email", "notes", "updated_at"])

    @admin.display(description="School name", ordering="school__name")
    def school_display(self, obj: SchoolInfo) -> str:
        return obj.school_name

    @admin.display(description="Password")
    def password_with_reset(self, obj: SchoolInfo) -> str:
        if obj._state.adding:
            return ""
        return format_html("<p>{}</p>{}", obj.password or "Not set yet", _password_reset_button(obj.team))

    @admin.action(description="Export as CSV")
    def export_as_csv(self, request: HttpRequest, queryset: QuerySet[SchoolInfo]) -> HttpResponse:
        from .forms import school_info_csv_response

        return school_info_csv_response(queryset.select_related("team", "school"))

    @admin.action(description="Import from CSV")
    def import_from_csv(self, request: HttpRequest, queryset: QuerySet[SchoolInfo]) -> HttpResponse:
        from django.shortcuts import redirect

        return redirect("/ops/school-info/import/")
