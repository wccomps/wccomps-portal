import json
import logging
from collections.abc import Generator, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from smtplib import (
    SMTPAuthenticationError,
    SMTPConnectError,
    SMTPDataError,
    SMTPHeloError,
    SMTPRecipientsRefused,
    SMTPSenderRefused,
)

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.core.signing import Signer
from django.db import DatabaseError, close_old_connections, transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from registration.locks import SCHOOL_LIST_LOCK_ID, school_list_lock
from registration.models import Event
from registration.stage import ACTIONS, Action, Stage, event_stage

from core.authentik_utils import enable_team_account, set_team_password
from core.models import CompetitionConfig
from core.utils import advisory_lock, ndjson_done
from core.utils import ndjson_progress as _progress
from team.models import SchoolInfo, Team, single_account, team_username

from .models import RELEASED_STATUS, Packet, PacketDistribution, email_accepted

logger = logging.getLogger(__name__)

NOT_A_DRAFT = "Only a draft packet can be distributed"
NO_OPEN_EVENT = f"No event is open. {ACTIONS[Action.IMPORT].instruction} Then release the packet."
EARLIER_EVENT_PACKET = (
    "This packet belongs to an earlier event and team numbers have been reassigned since: upload it again as a new "
    "packet for the open event."
)
NO_EVENT_OPEN = (
    "No event is open, so team numbers may have changed since this packet was released. "
    "Upload the packet again once the next school list is imported."
)
UNRECORDED_EVENT_PACKET = (
    "This packet was released before events were recorded and team numbers may have changed since: "
    "upload it again as a new packet for the open event."
)
NOT_RELEASED = "Only a released packet can be sent again. Use Distribute to release a draft."
NO_DISTRIBUTION_WORK = "No eligible distributions to complete. Check Distribution Status for any unconfirmed sends."


def packet_recipients() -> QuerySet[Team]:
    return Team.objects.filter(is_active=True, school_info__isnull=False)


def teams_with_incomplete_distribution(packets: QuerySet[Packet]) -> QuerySet[Team]:
    """No distribution record or no confirmed submission for a packet that uses email."""
    complete = PacketDistribution.objects.filter(packet=OuterRef("pk"), team=OuterRef(OuterRef("pk"))).filter(
        Q(packet__send_via_email=False) | email_accepted()
    )
    return packet_recipients().filter(Exists(packets.exclude(Exists(complete))))


def _create_distributions_for_teams(packet: Packet) -> list[PacketDistribution]:
    """Create missing distributions while the caller holds the roster and packet locks."""
    teams = packet_recipients().exclude(id__in=packet.distributions.values("team_id"))
    return PacketDistribution.objects.bulk_create(
        PacketDistribution(packet=packet, team=team, web_access_enabled=packet.web_access_enabled) for team in teams
    )


@transaction.atomic
def begin_distribution(packet: Packet) -> list[PacketDistribution]:
    """Bind the draft to the open event and create its recipient rows under the school list lock."""
    school_list_lock(shared=True)
    packet.refresh_from_db(
        fields=["status", "send_via_email", "web_access_enabled"], from_queryset=Packet.objects.select_for_update()
    )
    if packet.status != "draft":
        raise ValueError(NOT_A_DRAFT)
    event = Event.objects.open()
    if event is None:
        raise ValueError(NO_OPEN_EVENT)
    distributions = _create_distributions_for_teams(packet)
    if not distributions:
        raise ValueError("No active teams on the school list. Add eligible teams before releasing the packet.")
    packet.event = event
    packet.status = RELEASED_STATUS
    packet.actual_distribution_time = timezone.now()
    packet.save(update_fields=["event", "status", "actual_distribution_time", "updated_at"])
    return distributions


def cancel_draft(packet: Packet) -> bool:
    return bool(
        Packet.objects.filter(pk=packet.pk, status="draft").update(status="cancelled", updated_at=timezone.now())
    )


def _resend_refusal(packet: Packet) -> str | None:
    """Check under the school list lock: team numbers can be reassigned between events."""
    if not packet.is_released:
        return NOT_RELEASED
    event = Event.objects.open()
    if event is None:
        return NO_EVENT_OPEN
    if packet.event_id is None:
        return UNRECORDED_EVENT_PACKET
    if packet.event_id != event.pk:
        return EARLIER_EVENT_PACKET
    return None


def team_packet_url() -> str:
    """The absolute address of the team packet page, for emails."""
    return settings.BASE_URL.rstrip("/") + reverse("team_packet")


class PacketNotSentError(ValueError):
    """Known send failure with a message safe to show to operators."""


class PacketEmailOutcomeError(Exception):
    """Submission is unconfirmed, or succeeded but could not be fully recorded."""


_CHECK_DELIVERY = "Email submission or recording is unconfirmed. Check delivery before resending."
_SEND_IN_PROGRESS = "A packet email for this team is already being sent."
_NOT_STARTED = "Email was not sent. Could not prepare the distribution."
_DISTRIBUTION_CHANGED = "The distribution changed before this send. Check its current status before resending."
_ROSTER_CHANGED = "The event, team slot, school or contacts changed. Reload the packet page before resending."
_SMTP_REFUSALS = (
    SMTPConnectError,
    SMTPDataError,
    SMTPHeloError,
    SMTPRecipientsRefused,
    SMTPSenderRefused,
)


def _submit_email(email: EmailMultiAlternatives) -> None:
    try:
        sent = email.send(fail_silently=False)
    except SMTPAuthenticationError as e:
        raise PacketNotSentError("Mail relay authentication failed.") from e
    except _SMTP_REFUSALS as e:
        raise PacketNotSentError("The mail relay refused the email.") from e
    except Exception as e:
        # The connection may have dropped after the relay accepted the message.
        raise PacketEmailOutcomeError("Email submission was not confirmed. Check delivery before resending.") from e
    if sent == 0:
        raise PacketNotSentError("The mail backend did not send the email.")


def packet_resend_token(packet: Packet, team: Team, school: SchoolInfo | None) -> str:
    return Signer(salt="packets.resend").signature(
        json.dumps(
            (
                packet.pk,
                packet.event_id,
                team.pk,
                team.team_number,
                team.school_revision,
                (school.pk, school.contact_email, school.secondary_email) if school is not None else None,
            )
        )
    )


def _claim_send(
    dist: PacketDistribution,
    resend: tuple[str, tuple[str, str]] | None,
) -> str | SchoolInfo:
    packet = Packet.objects.only("status", "event").get(pk=dist.packet_id)
    if refusal := _resend_refusal(packet):
        return refusal

    schools = SchoolInfo.objects.filter(team_id=dist.team_id).select_related("team")
    if resend is None:
        schools = schools.filter(team__is_active=True)
    school = schools.first()
    if school is None:
        if resend is not None:
            return f"Team {dist.team.team_number} has no school on file. Add it on the School Info page first."
        return f"Team {dist.team.team_number} is no longer on the active school list."
    if resend is not None:
        token, _ = resend
        if not constant_time_compare(token, packet_resend_token(packet, school.team, school)):
            return _ROSTER_CHANGED
    elif (
        packet.event_id != dist.packet.event_id
        or school.team.team_number != dist.team.team_number
        or school.team.school_revision != dist.team.school_revision
    ):
        return _ROSTER_CHANGED

    # Commit before any network call; a crash leaves an unconfirmed attempt, never an automatic retry.
    current = PacketDistribution.objects.filter(
        pk=dist.pk,
        packet_id=dist.packet_id,
        team_id=dist.team_id,
        email_status=dist.email_status,
        email_attempts=dist.email_attempts,
    )
    with transaction.atomic(durable=True):
        if not current.update(
            email_status="unconfirmed", email_error_message=_CHECK_DELIVERY, email_attempts=F("email_attempts") + 1
        ):
            return _DISTRIBUTION_CHANGED
        if resend is not None:
            school.contact_email, school.secondary_email = resend[1]
            school.save(update_fields=["contact_email", "secondary_email"])
    return school


class PacketDistributionService:
    def _team_password(self, team: Team, school: SchoolInfo | None) -> str:
        if school is None:
            raise PacketNotSentError(f"Team {team.team_number} has no school info; import the school list first")
        if school.password:
            return school.password
        with transaction.atomic():
            # A test email can also set the password; recheck the same school row under its lock.
            stored = SchoolInfo.objects.select_for_update().values_list("password", flat=True).get(pk=school.pk)
            if stored:
                return stored
            password, _ = set_team_password(team.team_number, actor="packet distribution")
        if password is None:
            raise PacketNotSentError(
                f"Failed to set Authentik password for team {team.team_number}. "
                "Ask a Portal admin to check the audit log."
            )
        return password

    def _build_packet_email(
        self,
        packet: Packet,
        team: Team,
        school: SchoolInfo | None,
        recipients: list[str],
        subject: str,
    ) -> EmailMultiAlternatives:
        from core.services.competition import competition_schedule_context

        # Only a single-account team's credentials go in the email; with several, the region hands them out itself
        username, password = (
            (team_username(team.team_number), self._team_password(team, school)) if single_account() else (None, None)
        )
        raw_extras = packet.team_extras.get(str(team.team_number), {}) if packet.team_extras else {}
        team_extras = {k.replace("_", " ").title(): v for k, v in raw_extras.items()}
        context: dict[str, object] = {
            "packet": packet,
            "team": team,
            "username": username,
            "password": password,
            "team_extras": team_extras,
            "portal_url": team_packet_url(),
            "ORG_NAME": settings.ORG_NAME,
            "ORG_SHORT_NAME": settings.ORG_SHORT_NAME,
            **competition_schedule_context(),
        }

        text_content = render_to_string("packets/emails/packet_notification.txt", context)
        html_content = render_to_string("packets/emails/packet_notification.html", context)

        email = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=recipients,
            reply_to=[settings.DEFAULT_REPLY_TO_EMAIL] if settings.DEFAULT_REPLY_TO_EMAIL else None,
        )
        email.attach_alternative(html_content, "text/html")
        email.attach(packet.filename, bytes(packet.file_data), packet.mime_type)
        return email

    def resend_to_team(
        self,
        packet: Packet,
        team: Team,
        primary_email: str,
        secondary_email: str = "",
        *,
        review_token: str,
    ) -> str | None:
        """Send the packet to one team again at these addresses, saving them as the team's contacts.

        Returns an operator-facing refusal or send error, or None on success.
        """
        try:
            dist = PacketDistribution.objects.filter(packet=packet, team=team).first()
        except DatabaseError:
            logger.exception("Could not load distribution for packet %s, team %s", packet.pk, team.pk)
            return _NOT_STARTED
        if dist is None:
            return f"No distribution record for Team {team.team_number}."
        dist.packet, dist.team = packet, team
        return self._send_one(dist, (review_token, (primary_email, secondary_email)))

    def send_test_packet_email(self, packet: Packet, team: Team, email: str) -> None:
        """Send a test packet email to a specific address without creating distribution records."""
        with advisory_lock(SCHOOL_LIST_LOCK_ID, wait=True, shared=True):
            school = SchoolInfo.objects.filter(team=team).first()
            msg = self._build_packet_email(
                packet, team, school, [email], f"[TEST] {settings.ORG_SHORT_NAME}: {packet.title}"
            )
        _submit_email(msg)

        logger.info(f"Sent test email for packet {packet.id} (team {team.team_number}) to {email}")

    def _send_one(
        self,
        dist: PacketDistribution,
        resend: tuple[str, tuple[str, str]] | None = None,
    ) -> str | None:
        outcome: str | None = _NOT_STARTED
        try:
            # Keep the roster stable through SMTP without holding the claim transaction open.
            with (
                advisory_lock(SCHOOL_LIST_LOCK_ID, wait=True, shared=True),
                advisory_lock(f"packet-team:{dist.team_id}") as team_locked,
            ):
                if not team_locked:
                    return _SEND_IN_PROGRESS
                school = _claim_send(dist, resend)
                if isinstance(school, str):
                    return school
                outcome = self._send_claimed(dist, school)
        except DatabaseError:
            logger.exception("Packet %s, team %s: distribution database error", dist.packet_id, dist.team_id)
        return outcome

    def _send_claimed(self, dist: PacketDistribution, school: SchoolInfo) -> str | None:
        packet, team = dist.packet, school.team
        recipients = school.emails
        try:
            if not recipients:
                raise PacketNotSentError(f"No email address for team {team.team_number}")
            email = self._build_packet_email(
                packet, team, school, recipients, f"{settings.ORG_SHORT_NAME}: {packet.title}"
            )
            stage = event_stage()
            if (
                stage.stage == Stage.READY
                and not stage.running
                and not CompetitionConfig.get_config().started_this_window
            ):
                enable_team_account(team.team_number, actor="packet distribution")
            _submit_email(email)
        except PacketEmailOutcomeError as e:
            logger.warning("Packet %s, team %s: %s", dist.packet_id, dist.team_id, e)
            return str(e)
        except Exception as e:
            error = str(e) if isinstance(e, PacketNotSentError) else "Email was not sent."
            logger.warning("Packet %s, team %s send failed (%s)", dist.packet_id, dist.team_id, type(e).__name__)
            # A failed deliberate resend does not resolve a prior unconfirmed submission.
            if dist.email_status != "unconfirmed":
                try:
                    dist.mark_as_failed(error)
                except Exception:
                    logger.exception(
                        "Could not record packet %s email failure for team %s", dist.packet_id, dist.team_id
                    )
                    return "Email was not sent, but the failure could not be recorded."
            return error

        try:
            dist.mark_as_sent(", ".join(recipients))
        except Exception:
            logger.exception("Could not record packet %s email acceptance for team %s", dist.packet_id, dist.team_id)
            return (
                "The mail backend accepted the email, but the result could not be recorded. "
                "Check delivery before resending."
            )
        return None

    def _parallel_send(self, distributions: list[PacketDistribution]) -> Iterator[tuple[int, str | None]]:
        _ = distributions[0].packet.file_data  # load deferred bytes once before worker threads share the packet

        def send_in_thread(dist: PacketDistribution) -> str | None:
            try:
                return self._send_one(dist)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=10) as executor:
            futures = {executor.submit(send_in_thread, dist): dist.team.team_number for dist in distributions}
            for future in as_completed(futures):
                yield futures[future], future.result()

    def _stream_parallel_send(self, distributions: list[PacketDistribution]) -> Generator[str, None, tuple[int, int]]:
        total = len(distributions)
        errors = 0
        for done, (number, error) in enumerate(self._parallel_send(distributions), 1):
            if error is None:
                yield _progress(f"Sent to Team {number}", done, total)
            else:
                errors += 1
                yield _progress(f"Team {number}: {error}", done, total, ok=False)
        return total - errors, errors

    def stream_distribute_packet(self, packet: Packet) -> Iterator[str]:
        try:
            distributions = begin_distribution(packet)
        except ValueError as e:
            yield ndjson_done(str(e), success=False)
            return

        if packet.send_via_email:
            sent, errors = yield from self._stream_parallel_send(distributions)
            message = (
                f"Packet released. Emails sent: {sent}; errors: {errors}. Refresh to review Distribution Status."
                if errors
                else f"Packet released. Emails sent: {sent}."
            )
        else:
            errors = 0
            message = f"Packet released for {len(distributions)} teams."
        yield ndjson_done(message, errors == 0)

    @transaction.atomic
    def _prepare_completion(self, packet: Packet) -> tuple[list[PacketDistribution], list[PacketDistribution]]:
        school_list_lock(shared=True)
        packet.refresh_from_db(
            fields=["status", "event", "send_via_email", "web_access_enabled", "team_extras"],
            from_queryset=Packet.objects.select_for_update(),
        )
        if refusal := _resend_refusal(packet):
            raise ValueError(refusal)
        emails = []
        if packet.send_via_email:
            emails = list(
                packet.distributions.filter(team__in=packet_recipients(), email_status__in=("pending", "failed"))
                .exclude(email_accepted())
                .select_related("team")
            )
            for dist in emails:
                dist.packet = packet
        return _create_distributions_for_teams(packet), emails

    def stream_complete_distribution(self, packet: Packet) -> Iterator[str]:
        try:
            new_distributions, emails = self._prepare_completion(packet)
        except ValueError as e:
            yield ndjson_done(str(e), success=False)
            return

        errors = 0
        summaries = []
        if packet.send_via_email:
            emails.extend(new_distributions)
            if emails:
                sent, errors = yield from self._stream_parallel_send(emails)
                summaries.append(f"Emails sent: {sent}; errors: {errors}")
        if new_distributions:
            summaries.append(f"New distribution records: {len(new_distributions)}")
        if packet.team_extras:
            no_extras = sorted(
                dist.team.team_number
                for dist in new_distributions
                if str(dist.team.team_number) not in packet.team_extras
            )
            if no_extras:
                summaries.append(f"No per-team extras for {', '.join(f'Team {n}' for n in no_extras)}")
        message = ". ".join(summaries) + "." if summaries else NO_DISTRIBUTION_WORK
        yield ndjson_done(message, errors == 0)
