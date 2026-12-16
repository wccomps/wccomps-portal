from datetime import timedelta
from decimal import Decimal
from typing import NamedTuple

from django.contrib.auth.models import User
from django.core.files.uploadedfile import UploadedFile
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.functional import cached_property

from core.models import Approvable
from core.stored_files import MAX_SCREENSHOT_SIZE, StoredFile
from core.utils import advisory_xact_lock, shorten
from core.validators import validate_jsonb_storable


def format_boxes_display(boxes: list[str] | str | None) -> str:
    """Format an affected_boxes field value for display."""
    if not boxes:
        return ""
    if isinstance(boxes, str):
        return boxes
    return ", ".join(boxes)


def validate_file_size(file: UploadedFile[bytes]) -> UploadedFile[bytes]:
    if file.size and file.size > MAX_SCREENSHOT_SIZE:
        from django.core.exceptions import ValidationError

        raise ValidationError(f"File size cannot exceed {MAX_SCREENSHOT_SIZE // (1024 * 1024)}MB")
    return file


class ScoringTemplate(models.Model):
    """Scoring configuration using category weights and raw maximums (scaled via calculator._get_modifiers)."""

    service_weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("40"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percentage weight for service uptime",
    )
    inject_weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("40"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percentage weight for inject responses",
    )
    orange_weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("20"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percentage weight for orange team checks",
    )

    # Maximum possible raw points in each category
    service_max = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("11454"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Maximum possible raw service points",
    )
    inject_max = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("3060"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Maximum possible raw inject points",
    )

    @cached_property
    def orange_max(self) -> Decimal:
        """Maximum possible raw orange team check points: every orange check's maximum, summed."""
        from orange_team.models import OrangeCheck

        return Decimal(OrangeCheck.objects.total_max())

    def clean(self) -> None:
        """Validate that the category weights sum to 100."""
        from django.core.exceptions import ValidationError

        total = (self.service_weight or 0) + (self.inject_weight or 0) + (self.orange_weight or 0)
        if total != Decimal("100"):
            raise ValidationError(f"Weights must sum to 100 (currently {total})")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scoring_template_updates",
    )

    class Meta:
        db_table = "scoring_template"
        get_latest_by = "pk"
        verbose_name = "Scoring Template"
        verbose_name_plural = "Scoring Templates"

    def __str__(self) -> str:
        return "Scoring Template"


class QuotientMetadataCache(models.Model):
    """Cached metadata from Quotient for populating dropdowns."""

    boxes = models.JSONField(
        default=list,
        blank=True,
        validators=[validate_jsonb_storable],
        help_text="List of boxes from Quotient metadata",
    )
    services = models.JSONField(
        default=list,
        blank=True,
        validators=[validate_jsonb_storable],
        help_text="List of services from Quotient metadata",
    )

    last_synced = models.DateTimeField(auto_now=True)
    synced_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    class Meta:
        db_table = "quotient_metadata_cache"
        verbose_name = "Quotient Metadata Cache"
        verbose_name_plural = "Quotient Metadata Caches"

    def __str__(self) -> str:
        return "Quotient Metadata Cache"


class RedTeamIPPool(models.Model):
    """Reusable pool of source IP addresses for red team members."""

    name = models.CharField(max_length=100)
    ip_addresses = models.TextField(help_text="Newline or comma-separated IP addresses used for rotating attacks")
    created_by = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="ip_pools",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "red_team_ip_pool"
        verbose_name = "Red Team IP Pool"
        verbose_name_plural = "Red Team IP Pools"
        unique_together = [["name", "created_by"]]
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.ip_count} IPs)"

    @property
    def ip_count(self) -> int:
        return len(self.get_ip_list())

    def get_ip_list(self) -> list[str]:
        if not self.ip_addresses:
            return []
        ips = []
        for line in self.ip_addresses.replace(",", "\n").split("\n"):
            ip = line.strip()
            if ip:
                ips.append(ip)
        return ips

    def contains_ip(self, ip: str) -> bool:
        return ip.strip() in self.get_ip_list()


class AttackType(models.Model):
    """Predefined attack types for red team findings."""

    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True, help_text="Help text for red teamers")
    is_active = models.BooleanField(default=True, help_text="Can be selected for new findings")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "attack_type"
        verbose_name = "Attack Type"
        verbose_name_plural = "Attack Types"
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class Outcome(NamedTuple):
    """One attack outcome a red team finding can claim: its model field and the points each affected team loses."""

    field: str
    points: int
    label: str
    description: str

    @property
    def display(self) -> str:
        return f"{self.label} (-{self.points})"


class RedTeamScore(Approvable):
    """Red team vulnerability score affecting one or more teams."""

    class AccessLevel(models.TextChoices):
        NONE = "none", "No access"
        USER = "user", "User access"
        ROOT = "root", "Root access"

    ACCESS_OUTCOMES: dict[str, Outcome] = {
        AccessLevel.USER: Outcome("access_level", 25, "User Access", "User level access obtained"),
        AccessLevel.ROOT: Outcome("access_level", 100, "Root Access", "Root/Administrator level access obtained"),
    }
    OUTCOMES: tuple[Outcome, ...] = (
        Outcome(
            "privilege_escalation", 100, "Privilege Escalation", "User escalated to Root/Admin (additional penalty)"
        ),
        Outcome("credentials_recovered", 50, "Credentials", "User IDs and passwords recovered"),
        Outcome("sensitive_files_recovered", 25, "Sensitive Files", "Config files, corporate data recovered"),
        Outcome("credit_cards_recovered", 50, "Credit Cards", "Customer credit card numbers recovered"),
        Outcome("pii_recovered", 200, "PII", "PII recovered: name, address, credit card number"),
        Outcome("encrypted_db_recovered", 25, "Encrypted DB", "Encrypted customer data/database recovered"),
        Outcome("db_decrypted", 25, "DB Decrypted", "Database was decrypted (additional penalty)"),
    )
    OUTCOME_HELP = {outcome.field: outcome.description for outcome in OUTCOMES}

    submitted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="red_scores_submitted",
    )

    attack_type = models.ForeignKey(
        AttackType,
        on_delete=models.PROTECT,
        related_name="findings",
        null=True,
        blank=True,
    )
    source_ip = models.GenericIPAddressField(
        null=True,
        blank=True,
        help_text="Red team source IP (use this OR source_ip_pool)",
    )
    source_ip_pool = models.ForeignKey(
        RedTeamIPPool,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="findings",
        help_text="Pool of rotating source IPs (use this OR source_ip)",
    )
    destination_ip_template = models.TextField(
        blank=True,
        help_text="IP template (e.g., 10.100.1X.22 where X is team number)",
    )

    # Affected infrastructure (from Quotient metadata)
    affected_boxes = models.JSONField(
        default=list,
        blank=True,
        help_text="List of affected box names",
    )
    affected_service = models.CharField(max_length=100, blank=True)

    universally_attempted = models.BooleanField(
        default=False,
        help_text="Attack was attempted against all teams",
    )
    persistence_established = models.BooleanField(
        default=False,
        help_text="Persistence was established on target",
    )

    access_level = models.CharField(
        max_length=4,
        choices=AccessLevel.choices,
        default=AccessLevel.NONE,
        db_default=AccessLevel.NONE,
        help_text="Highest access obtained",
    )
    privilege_escalation = models.BooleanField(
        default=False,
        help_text=OUTCOME_HELP["privilege_escalation"],
    )

    # Data recovery outcomes (cumulative)
    credentials_recovered = models.BooleanField(
        default=False,
        help_text=OUTCOME_HELP["credentials_recovered"],
    )
    sensitive_files_recovered = models.BooleanField(
        default=False,
        help_text=OUTCOME_HELP["sensitive_files_recovered"],
    )
    credit_cards_recovered = models.BooleanField(
        default=False,
        help_text=OUTCOME_HELP["credit_cards_recovered"],
    )
    pii_recovered = models.BooleanField(
        default=False,
        help_text=OUTCOME_HELP["pii_recovered"],
    )
    encrypted_db_recovered = models.BooleanField(
        default=False,
        help_text=OUTCOME_HELP["encrypted_db_recovered"],
    )
    db_decrypted = models.BooleanField(
        default=False,
        help_text=OUTCOME_HELP["db_decrypted"],
    )

    affected_teams = models.ManyToManyField(
        "team.Team",
        related_name="red_team_scores",
        help_text="Teams affected by this finding",
    )
    points_per_team = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Points deducted per affected team (auto-calculated from outcomes)",
    )

    notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "red_team_finding"
        verbose_name = "Red Team Score"
        verbose_name_plural = "Red Team Scores"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"RF-{self.pk}: {self.attack_type.name if self.attack_type else 'Unknown'}"

    @property
    def source_ip_display(self) -> str:
        """Return display string for source IP (single IP or pool name)."""
        if self.source_ip:
            return str(self.source_ip)
        if self.source_ip_pool:
            return f"Pool: {self.source_ip_pool.name} ({self.source_ip_pool.ip_count} IPs)"
        return "No source IP"

    @property
    def affected_boxes_display(self) -> str:
        return format_boxes_display(self.affected_boxes)

    def scored_outcomes(self) -> list[Outcome]:
        """The outcomes this finding scores: its access level's, then the others in table order."""
        access = [self.ACCESS_OUTCOMES[self.access_level]] if self.access_level in self.ACCESS_OUTCOMES else []
        return access + [outcome for outcome in self.OUTCOMES if getattr(self, outcome.field)]

    def calculate_points(self) -> Decimal:
        """Points each affected team loses for its access level and outcomes (positive; the calculator subtracts it)."""
        return sum((Decimal(outcome.points) for outcome in self.scored_outcomes()), Decimal("0"))

    @property
    def outcomes_display(self) -> list[str]:
        return [outcome.display for outcome in self.scored_outcomes()]


class RedTeamScreenshot(StoredFile):
    """Screenshots for red team findings (stored in database)."""

    DEFAULT_NAME = "screenshot.png"
    MAX_SIZE = MAX_SCREENSHOT_SIZE

    finding = models.ForeignKey(
        RedTeamScore,
        on_delete=models.CASCADE,
        related_name="screenshots",
    )
    file_data = models.BinaryField(null=True, blank=True)  # type: ignore[assignment]  # older rows lost their bytes
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "red_team_screenshot"
        ordering = ["uploaded_at"]

    def __str__(self) -> str:
        return f"{self.filename} ({self.finding})"


# Who sees and reviews every team's incident reports: White Team (the permission's groups hold Gold Team and admins)
INCIDENT_STAFF = "white_team"


class IncidentReport(Approvable):
    """Blue team incident report submission."""

    # A team's reports per window: each can carry MAX_SUBMISSION_SIZE of screenshots into Postgres
    SUBMISSION_LIMIT = 10
    SUBMISSION_WINDOW = timedelta(hours=1)

    team = models.ForeignKey(
        "team.Team",
        on_delete=models.CASCADE,
        related_name="incident_reports",
        help_text="Team submitting the incident report",
    )
    submitted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="incidents_submitted",
    )

    attack_description = models.TextField()
    source_ip = models.GenericIPAddressField()
    destination_ip = models.GenericIPAddressField(null=True, blank=True)

    affected_boxes = models.JSONField(
        default=list,
        blank=True,
        help_text="List of affected box names",
    )
    affected_service = models.CharField(max_length=100, blank=True)

    attack_detected_at = models.DateTimeField(help_text="When the attack was detected")
    attack_mitigated = models.BooleanField(
        default=False,
        help_text="Attack was successfully mitigated",
    )

    matched_to_red_score = models.ForeignKey(
        RedTeamScore,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="matched_incident_reports",
        help_text="Red team score this incident matched to",
    )
    points_returned = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0"),
        help_text="Points awarded for detecting/reporting this incident",
    )
    approval_notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "incident_report"
        verbose_name = "Incident Report"
        verbose_name_plural = "Incident Reports"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["team"]),
            models.Index(fields=["is_approved"]),
        ]

    def __str__(self) -> str:
        return f"IR-{self.pk} ({self.team.team_name}): {shorten(self.attack_description, 50)}"

    @property
    def affected_boxes_display(self) -> str:
        return format_boxes_display(self.affected_boxes)

    @classmethod
    def over_submission_limit(cls, team_id: int) -> bool:
        """Whether the team has filed SUBMISSION_LIMIT reports within SUBMISSION_WINDOW. Call it in the transaction
        that saves the report: it takes an advisory lock on the team until that ends, so submissions at once can't all
        pass."""
        advisory_xact_lock(f"incident_reports:team:{team_id}")
        since = timezone.now() - cls.SUBMISSION_WINDOW
        return cls.objects.filter(team_id=team_id, created_at__gte=since).count() >= cls.SUBMISSION_LIMIT

    @classmethod
    def limit_reached_message(cls) -> str:
        minutes = int(cls.SUBMISSION_WINDOW.total_seconds() // 60)
        return (
            f"Your team has filed {cls.SUBMISSION_LIMIT} incident reports in the last {minutes} minutes. "
            "Wait a while before filing another."
        )


class IncidentScreenshot(StoredFile):
    """Screenshots for incident reports (stored in database)."""

    DEFAULT_NAME = "screenshot.png"
    MAX_SIZE = MAX_SCREENSHOT_SIZE

    incident = models.ForeignKey(
        IncidentReport,
        on_delete=models.CASCADE,
        related_name="screenshots",
    )
    file_data = models.BinaryField(null=True, blank=True)  # type: ignore[assignment]  # older rows lost their bytes
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "incident_screenshot"
        ordering = ["uploaded_at"]

    def __str__(self) -> str:
        return f"{self.filename} ({self.incident})"


class InjectScore(Approvable):
    """White/Gold team scoring of inject submissions."""

    team = models.ForeignKey(
        "team.Team",
        on_delete=models.CASCADE,
        related_name="inject_grades",
    )

    # Inject info (inject definitions come from Quotient)
    inject_id = models.CharField(max_length=100, help_text="Quotient inject ID")
    inject_name = models.CharField(max_length=200)
    max_points = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    points_awarded = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0"))],
    )

    feedback = models.TextField(
        blank=True,
        help_text="Professional feedback shown to teams on scorecard",
    )
    feedback_approved = models.BooleanField(
        default=False,
        help_text="Whether feedback has been approved for team viewing",
    )
    feedback_approved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inject_feedback_approved",
        help_text="User who approved this feedback",
    )

    graded_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="injects_graded",
    )
    graded_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # View-layer annotations (not DB fields) — set by outlier calculation in views
    is_outlier: bool = False
    std_devs_from_mean: float = 0.0

    class Meta:
        db_table = "inject_grade"
        verbose_name = "Inject Score"
        verbose_name_plural = "Inject Scores"
        unique_together = [["team", "inject_id"]]
        ordering = ["inject_name", "team__team_number"]

    def __str__(self) -> str:
        if self.max_points:
            return f"{self.team.team_name}, {self.inject_name}: {self.points_awarded}/{self.max_points}"
        return f"{self.team.team_name}, {self.inject_name}: {self.points_awarded}"


class OrangeTeamScore(Approvable):
    """Orange team check scores from customer service evaluations."""

    team = models.ForeignKey(
        "team.Team",
        on_delete=models.CASCADE,
        related_name="orange_team_scores",
    )
    submitted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="orange_scores_submitted",
    )

    description = models.TextField(help_text="Description of the orange team check")
    points_awarded = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Points awarded for the check",
    )

    orange_check = models.ForeignKey(
        "orange_team.OrangeCheck",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="orange_scores",
        help_text="Orange check this score was created from",
    )
    independent_adjustment = models.BooleanField(
        default=True, help_text="Confirm this score is separate from a new assignment for this team and check."
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "orange_team_bonus"
        verbose_name = "Orange Team Check"
        verbose_name_plural = "Orange Team Checks"
        ordering = ["-created_at"]

    @property
    def max_points(self) -> int | None:
        """Maximum available points for the linked check; manual legacy scores have no maximum."""
        return self.orange_check.max_score if self.orange_check else None

    def __str__(self) -> str:
        if self.max_points is not None:
            return f"{self.team.team_name}, {shorten(self.description, 50)}: {self.points_awarded}/{self.max_points}"
        sign = "+" if self.points_awarded >= 0 else ""
        return f"{self.team.team_name}, {shorten(self.description, 50)}: {sign}{self.points_awarded}"


class ServiceScore(models.Model):
    """Service uptime scores from Quotient."""

    team = models.ForeignKey(
        "team.Team",
        on_delete=models.CASCADE,
        related_name="service_scores",
    )

    service_points = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0"),
    )
    sla_violations = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0"),
        help_text="SLA penalty points (stored as negative)",
    )

    synced_at = models.DateTimeField(auto_now=True)
    synced_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    class Meta:
        db_table = "service_score"
        verbose_name = "Service Score"
        verbose_name_plural = "Service Scores"
        unique_together = [["team"]]
        ordering = ["team__team_number"]

    def __str__(self) -> str:
        return f"{self.team.team_name}: {self.service_points} (SLA: {self.sla_violations})"


class ServiceDetail(models.Model):
    """Per-service uptime scores (e.g., balrog-ntp, brassknuckles-imap)."""

    team = models.ForeignKey(
        "team.Team",
        on_delete=models.CASCADE,
        related_name="service_details",
    )
    service_name = models.CharField(max_length=100, help_text="Service identifier (e.g., balrog-ntp)")
    points = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    uptime = models.DecimalField(
        max_digits=6,
        decimal_places=4,
        default=Decimal("0"),
        help_text="Uptime percentage (0.0000 to 1.0000)",
    )
    sla_violations = models.IntegerField(
        default=0,
        help_text="Number of SLA violations",
    )

    class Meta:
        db_table = "service_detail"
        verbose_name = "Service Detail"
        verbose_name_plural = "Service Details"
        unique_together = [["team", "service_name"]]
        ordering = ["service_name", "team__team_number"]

    def __str__(self) -> str:
        return f"{self.team.team_name}, {self.service_name}: {self.points}"


class ServiceCorrectionBatch(models.Model):
    event = models.ForeignKey("registration.Event", on_delete=models.PROTECT)
    service_name = models.CharField(max_length=100)
    ruling = models.SlugField(max_length=100)
    manifest_sha256 = models.CharField(max_length=64)
    baseline_sha256 = models.CharField(max_length=64)
    portal_baseline_sha256 = models.CharField(max_length=64)
    service_modifier = models.CharField(max_length=64)
    # Older rulings validated --full-void but did not record it; NULL means their intent is unknown.
    full_void = models.BooleanField(null=True)
    sync_conflict = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["event", "service_name", "ruling"], name="unique_service_correction_ruling"
            ),
            models.UniqueConstraint(
                fields=["event"],
                condition=models.Q(revoked_at__isnull=True),
                name="one_active_service_correction_per_event",
            ),
        ]


class ServiceCorrection(models.Model):
    batch = models.ForeignKey(ServiceCorrectionBatch, on_delete=models.PROTECT)
    team = models.ForeignKey("team.Team", on_delete=models.PROTECT)
    quotient_team_id = models.PositiveBigIntegerField()
    service_credit = models.IntegerField()
    sla_credit = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["batch", "team"], name="one_service_correction_per_team"),
            models.UniqueConstraint(
                fields=["batch", "quotient_team_id"], name="one_service_correction_per_quotient_id"
            ),
        ]


class ScoringExclusion(models.Model):
    """A team left off the leaderboard and out of comparative stats; its own score still computes."""

    team = models.OneToOneField("team.Team", on_delete=models.CASCADE, related_name="scoring_exclusion")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "scoring_exclusion"

    def __str__(self) -> str:
        return f"{self.team.team_name} excluded"


class ScorecardDispatch(models.Model):
    """The scorecard ledger and mail pause for one event."""

    event = models.OneToOneField("registration.Event", on_delete=models.CASCADE, related_name="scorecard_dispatch")
    legacy = models.BooleanField(default=False)
    paused_at = models.DateTimeField(null=True, blank=True)
    revision = models.PositiveIntegerField(default=0)

    @classmethod
    def with_history(cls) -> models.QuerySet[ScorecardDispatch]:
        """Dispatches other than the empty legacy markers seeded for every existing event."""
        return cls.objects.exclude(legacy=True, paused_at__isnull=True, revision=0, deliveries__isnull=True)


class ScorecardDelivery(models.Model):
    """The history for a school in a team slot at one event, even if the slot is later reassigned."""

    dispatch = models.ForeignKey(ScorecardDispatch, on_delete=models.CASCADE, related_name="deliveries")
    team = models.ForeignKey("team.Team", on_delete=models.PROTECT)
    school = models.ForeignKey("registration.School", on_delete=models.PROTECT)
    team_number = models.PositiveSmallIntegerField()
    school_name = models.CharField(max_length=255)
    payload = models.ForeignKey("ScorecardPayload", null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["dispatch", "school", "team_number"], name="scorecard_one_delivery_per_school_slot"
            )
        ]


class ScorecardPayload(models.Model):
    """Immutable contents captured for a school's scorecard email and attachment."""

    delivery = models.ForeignKey(ScorecardDelivery, on_delete=models.CASCADE, related_name="payloads")
    subject = models.TextField()
    text_body = models.TextField()
    html_body = models.TextField()
    pdf_html = models.TextField()
    fingerprint = models.CharField(max_length=64)


class ScorecardRecipient(models.Model):
    """A registration default or an explicit delivery address. Removing it keeps its attempts."""

    delivery = models.ForeignKey(ScorecardDelivery, on_delete=models.CASCADE, related_name="recipients")
    address = models.EmailField()
    address_key = models.TextField()
    enabled = models.BooleanField(default=True)
    bulk_eligible = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["delivery", "address_key"],
                condition=models.Q(enabled=True),
                name="scorecard_one_active_address",
            )
        ]


class ScorecardAttempt(models.Model):
    """An address submission and its outcome. A deliberate resend appends a new attempt."""

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        SENDING = "sending", "Sending"
        ACCEPTED = "accepted", "Accepted by mail relay"
        FAILED = "failed", "Not accepted by mail relay"
        UNKNOWN = "unknown", "Needs reconciliation"
        PAUSED = "paused", "Mail paused"
        CANCELED = "canceled", "Canceled while paused"

    class Reconciliation(models.TextChoices):
        ACCEPTED = "accepted", "Confirmed accepted"
        FAILED = "failed", "Confirmed not accepted"

    recipient = models.ForeignKey(ScorecardRecipient, on_delete=models.PROTECT, related_name="attempts")
    task = models.ForeignKey("core.QueuedTask", null=True, on_delete=models.SET_NULL, related_name="+")
    payload = models.ForeignKey(ScorecardPayload, on_delete=models.RESTRICT, related_name="attempts")
    address = models.EmailField()
    requested_by = models.CharField(max_length=255)
    requested_at = models.DateTimeField(auto_now_add=True)
    message_id = models.TextField(blank=True, db_default="")
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.QUEUED)
    detail = models.TextField(blank=True)
    reconciliation = models.CharField(max_length=8, choices=Reconciliation.choices, blank=True)
    reconciled_by = models.CharField(max_length=255, blank=True)
    reconciled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-pk"]
        indexes = [models.Index(fields=["task", "status"], name="scorecard_attempt_task_status")]
        constraints = [
            models.UniqueConstraint(
                fields=["recipient"],
                condition=models.Q(status__in=["queued", "sending", "paused"]),
                name="scorecard_one_active_attempt",
            )
        ]
