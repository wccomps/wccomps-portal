from contextlib import suppress
from functools import wraps
from typing import TYPE_CHECKING, cast

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.exceptions import DisallowedModelAdminToField
from django.contrib.admin.options import TO_FIELD_VAR
from django.contrib.admin.widgets import RelatedFieldWidgetWrapper
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Model, QuerySet
from django.forms.models import BaseInlineFormSet
from django.forms.utils import pretty_name
from django.http import HttpRequest, HttpResponse, HttpResponseBase
from django.urls import reverse

if TYPE_CHECKING:
    from django.contrib.admin.sites import _ViewType

from .auth_utils import uses_django_admin
from .models import (
    AuditLog,
    BotState,
    CompetitionConfig,
    QueuedTask,
    UserGroups,
)
from .queued_tasks import SendScorecardTeam


class AuthentikAdminSite(admin.AdminSite):
    """Admin site that checks Authentik groups for access."""

    site_header = f"{settings.SITE_NAME} Administration"
    site_title = f"{settings.SITE_NAME} Admin"
    index_title = "Competition Management"
    site_url = "/ops/tickets/"

    def has_permission(self, request: HttpRequest) -> bool:
        return uses_django_admin(request.user)

    def _refuse(self, request: HttpRequest) -> None:
        """The 403 for a signed-in non-admin: the login form is no use, signing in is Authentik's."""
        if request.user.is_authenticated and not self.has_permission(request):
            raise PermissionDenied

    def login(self, request: HttpRequest, extra_context: dict[str, object] | None = None) -> HttpResponse:
        """Signing in is Authentik's: a visitor goes to the portal's sign-in, keeping where the admin sent them."""
        if not request.user.is_authenticated:
            return redirect_to_login(request.GET.get(REDIRECT_FIELD_NAME) or reverse("admin:index"))
        self._refuse(request)
        return super().login(request, extra_context)

    # The stubs bound _ViewType by Callable[..., HttpResponseBase], whose ... mypy counts as explicit Any
    def admin_view(self, view: _ViewType, cacheable: bool = False) -> _ViewType:  # type: ignore[explicit-any]
        inner = super().admin_view(view, cacheable)

        @wraps(inner)
        def refusing(request: HttpRequest, *args: object, **kwargs: object) -> HttpResponseBase:
            # Django refuses a _to_field it can't reference with a 400, but its change and delete pages look an empty
            # one up as a field named "" and fail with a 500. Read as Django reads it: POST, then GET.
            # test_view_regressions' canary fails once Django fixes it; then drop the _to_field check.
            self._refuse(request)
            if request.POST.get(TO_FIELD_VAR, request.GET.get(TO_FIELD_VAR)) == "":
                raise DisallowedModelAdminToField("An empty _to_field cannot be referenced.")
            return inner(request, *args, **kwargs)

        return cast("_ViewType", refusing)  # type: ignore[explicit-any]


class PortalModelAdmin[ModelT: Model](admin.ModelAdmin[ModelT]):
    """Every portal model's admin (test_every_admin_is_a_portal_model_admin checks)."""

    # The stubs say text, but a form's initial value is any value its field takes (a datetime for a date widget)
    def get_changeform_initial_data(self, request: HttpRequest) -> dict[str, object]:  # type: ignore[override]
        """An add form's values from its query (Django's prefill), as Django gives them, but where a widget reads the
        value and fails the page (a 500) on one its field refuses: a date-and-time field gets the text read as a date
        and time, and a related record's field keeps the value only when it names a record (a number past Python's
        digit limit failed the select)."""
        fields = self.get_form(request).base_fields
        initial: dict[str, object] = {}
        for name, value in super().get_changeform_initial_data(request).items():
            field = fields.get(name)
            if isinstance(field, forms.DateTimeField | forms.SplitDateTimeField):
                with suppress(ValidationError):
                    initial[name] = forms.DateTimeField().clean(value)
            elif isinstance(field, forms.ModelChoiceField):
                with suppress(ValidationError):
                    field.clean(value)
                    initial[name] = value
            else:
                initial[name] = value
        return initial


class InspectionOnly[ObjectT: Model]:
    """Deny writes while retaining Django's view permission on an admin or inline."""

    def has_add_permission(self, request: HttpRequest, obj: ObjectT | None = None) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: ObjectT | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: ObjectT | None = None) -> bool:
        return False


class LabelledInlineFormSet[ModelT: Model, ParentT: Model](BaseInlineFormSet[ModelT, ParentT, forms.ModelForm[ModelT]]):
    """A tabular inline's fields sit under column headings with no label of their own: each takes its field's label
    (its column's heading) as its aria-label, the delete checkbox too."""

    def add_fields(self, form: forms.ModelForm[ModelT], index: int | None) -> None:
        super().add_fields(form, index)
        for name, field in form.fields.items():
            # A foreign key's select renders as the admin wrapper's inner widget: a copied wrapper's own attrs are still
            # the original inner widget's, which this form doesn't render
            widget = field.widget.widget if isinstance(field.widget, RelatedFieldWidgetWrapper) else field.widget
            if not widget.is_hidden:
                widget.attrs.setdefault("aria-label", str(field.label or pretty_name(name)))


class PortalTabularInline[ModelT: Model, ParentT: Model](admin.TabularInline[ModelT, ParentT]):
    """Every portal tabular inline (test_every_tabular_inline_labels_its_fields checks)."""

    # The class object can't carry the inline's type parameters, which the stubs type formset by
    formset = cast("type[LabelledInlineFormSet[ModelT, ParentT]]", LabelledInlineFormSet)


@admin.register(AuditLog)
class AuditLogAdmin(InspectionOnly[AuditLog], PortalModelAdmin[AuditLog]):
    list_display = ["action", "admin_user", "target_entity", "target_id", "created_at"]
    list_filter = ["action", "target_entity"]
    search_fields = ["admin_user", "action"]
    ordering = ["-created_at"]
    readonly_fields = ["created_at"]


@admin.register(QueuedTask)
class QueuedTaskAdmin(PortalModelAdmin[QueuedTask]):
    list_display = ["task_type", "status", "retry_count", "created_at", "completed_at"]
    list_filter = ["status", "task_type"]
    search_fields = ["task_type", "error_message"]
    ordering = ["-created_at"]
    readonly_fields = ["result", "created_at", "completed_at"]

    actions = ["retry_failed_tasks"]

    @staticmethod
    def _active_scorecard_task(task_type: str, status: str) -> bool:
        return task_type == SendScorecardTeam.task_type and status in ("pending", "processing")

    def has_change_permission(self, request: HttpRequest, obj: QueuedTask | None = None) -> bool:
        if obj is not None and obj.task_type == SendScorecardTeam.task_type:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request: HttpRequest, obj: QueuedTask | None = None) -> bool:
        if obj is not None and self._active_scorecard_task(obj.task_type, obj.status):
            return False
        return super().has_delete_permission(request, obj)

    @transaction.atomic
    def delete_model(self, request: HttpRequest, obj: QueuedTask) -> None:
        state = (
            QueuedTask.objects.select_for_update(no_key=True)
            .filter(pk=obj.pk)
            .values_list("task_type", "status")
            .first()
        )
        if state is not None and self._active_scorecard_task(*state):
            raise PermissionDenied
        super().delete_model(request, obj)

    @transaction.atomic
    def delete_queryset(self, request: HttpRequest, queryset: QuerySet[QueuedTask]) -> None:
        # The confirmation page is not a lock. Recheck the exact rows being deleted.
        ids = []
        for pk, task_type, status in (
            queryset.select_for_update(no_key=True).order_by("pk").values_list("pk", "task_type", "status")
        ):
            if self._active_scorecard_task(task_type, status):
                raise PermissionDenied
            ids.append(pk)
        super().delete_queryset(request, queryset.filter(pk__in=ids))

    @admin.action(description="Retry failed tasks")
    def retry_failed_tasks(self, request: HttpRequest, queryset: QuerySet[QueuedTask]) -> None:
        from django.utils import timezone
        from registration.services import START_MESSAGE_SCRUBBED

        failed = queryset.filter(status="failed").exclude(task_type=SendScorecardTeam.task_type)
        scrubbed = failed.filter(task_type="broadcast_message", payload__message=START_MESSAGE_SCRUBBED)
        skipped = scrubbed.count()
        updated = failed.exclude(pk__in=scrubbed.values("pk")).update(
            status="pending",
            retry_count=0,
            next_retry_at=timezone.now(),
            error_message="",
        )
        note = f"; {skipped} start broadcasts scrubbed when the event ended are not retried" if skipped else ""
        self.message_user(request, f"{updated} tasks reset for retry{note}")
        if queryset.filter(status="failed", task_type=SendScorecardTeam.task_type).exists():
            self.message_user(
                request,
                "Review the team on Scorecard Delivery. Reconcile unknown outcomes before sending again.",
                messages.WARNING,
            )


@admin.register(BotState)
class BotStateAdmin(PortalModelAdmin[BotState]):
    list_display = ["key", "value", "updated_at"]
    search_fields = ["key", "value"]
    ordering = ["key"]
    readonly_fields = ["key", "value", "updated_at"]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False  # Managed by Discord bot

    def has_delete_permission(self, request: HttpRequest, obj: BotState | None = None) -> bool:
        return False  # Internal bot state


@admin.register(CompetitionConfig)
class CompetitionConfigAdmin(PortalModelAdmin[CompetitionConfig]):
    list_display = [
        "competition_status",
        "competition_start_time",
        "competition_end_time",
        "applications_enabled",
        "max_team_members",
    ]
    # Start and stop write the run state, the setup page and the bot the settings; a stale post would undo them
    readonly_fields = [
        "created_at",
        "updated_at",
        "controlled_applications",
        "max_team_members",
        "competition_start_time",
        "competition_end_time",
        "applications_enabled",
    ]

    fieldsets = (
        (
            "Competition Timing",
            {
                "fields": (
                    "competition_start_time",
                    "competition_end_time",
                    "applications_enabled",
                ),
                "description": "Set the schedule on the Competition setup page: the bot enables the applications "
                "at the start time and disables them at the end time.",
            },
        ),
        (
            "Application Control",
            {
                "fields": ("controlled_applications",),
                "description": (
                    "The Authentik applications Start and Stop turn on and off for the blue teams. Edit the list on the"
                    " Competition setup page."
                ),
            },
        ),
        (
            "Team Settings",
            {
                "fields": ("max_team_members",),
                "description": "Maximum number of members allowed per team.",
            },
        ),
        (
            "System Info",
            {
                "fields": ("created_at", "updated_at"),
                "description": "Audit and system information.",
            },
        ),
    )

    @admin.display(description="Status")
    def competition_status(self, obj: CompetitionConfig) -> str:

        if obj.applications_enabled:
            return "Active"
        if obj.schedule_will_start():
            return "Scheduled"
        if obj.end_passed():
            return "Ended"
        return "Not Scheduled"

    def save_model(
        self, request: HttpRequest, obj: CompetitionConfig, form: forms.ModelForm[CompetitionConfig], change: bool
    ) -> None:
        """Only the fields the form changed, so a start or stop written while this saves stays."""
        if change:
            obj.save(update_fields=[*form.changed_data, "updated_at"])
        else:
            super().save_model(request, obj, form, change)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return not CompetitionConfig.objects.exists()

    def has_delete_permission(self, request: HttpRequest, obj: CompetitionConfig | None = None) -> bool:
        return False  # Singleton - never delete


@admin.register(UserGroups)
class UserGroupsAdmin(PortalModelAdmin[UserGroups]):
    list_display = ["user", "authentik_id", "group_count"]
    search_fields = ["user__username", "authentik_id"]
    readonly_fields = ["user", "authentik_id", "groups"]

    @admin.display(description="Groups")
    def group_count(self, obj: UserGroups) -> str:
        return str(len(obj.groups))

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False  # Created by OAuth flow

    def has_delete_permission(self, request: HttpRequest, obj: UserGroups | None = None) -> bool:
        # Deleting strips the user's permissions; their next login makes a new account and renames
        # the old one aside (with its Discord links), so prefer letting the group refresh update it.
        return True
