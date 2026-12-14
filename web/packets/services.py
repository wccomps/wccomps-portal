import logging
from collections.abc import Collection, Generator, Iterator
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
from django.db import DatabaseError, close_old_connections, transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.template.loader import render_to_string
from django.urls import reverse
from registration.locks import school_list_lock
from registration.models import Event
from registration.stage import ACTIONS, Action, Stage, event_stage

from core.authentik_utils import enable_team_account, set_team_password
from core.models import CompetitionConfig
from core.utils import advisory_lock, ndjson_done
from core.utils import ndjson_progress as _progress
from team.models import SchoolInfo, Team, single_account, team_username

from .models import Packet, PacketDistribution

logger = logging.getLogger(__name__)

NOT_A_DRAFT = "Only a draft packet can be distributed"
NO_OPEN_EVENT = f"No event is open. {ACTIONS[Action.IMPORT].instruction} Then send the packet."
EARLIER_EVENT_PACKET = (
    "This packet belongs to an earlier event and team numbers have been reassigned since: upload it again as a new "
    "packet for the open event."
)
NO_EVENT_OPEN = (
    "No event is open, so team numbers may have changed since this packet was sent. Upload the packet again once the "
    "next school list is imported."
)
UNRECORDED_EVENT_PACKET = (
    "This packet was sent before events were recorded and team numbers may have changed since: upload it again as a "
    "new packet for the open event."
)
NOT_SENT_YET = "Only a sent packet can be sent to new teams: send it with Distribute first."
NO_NEW_DISTRIBUTIONS = "No new distribution records were added. Check existing records in Distribution Status."


def packet_recipients() -> QuerySet[Team]:
    """The teams a packet send reaches: the active teams on the school list."""
    return Team.objects.filter(is_active=True).exclude(school_info=None)


def teams_without_delivered_copy(packets: QuerySet[Packet]) -> QuerySet[Team]:
    """No distribution record or no confirmed submission for a packet that uses email."""
    delivered = PacketDistribution.objects.filter(packet=OuterRef("pk"), team=OuterRef(OuterRef("pk"))).filter(
        Q(packet__send_via_email=False) | Q(email_status__in=PacketDistribution.DONE_STATUSES)
    )
    return packet_recipients().filter(Exists(packets.exclude(Exists(delivered))))


def _create_distributions_for_teams(packet: Packet) -> list[PacketDistribution]:
    """Create the packet's distributions for the recipients that have none, and return them.

    Callers hold the school list lock, so the list can't change between choosing the teams and creating the rows."""
    teams = packet_recipients().exclude(id__in=PacketDistribution.objects.filter(packet=packet).values("team_id"))
    distributions = PacketDistribution.objects.bulk_create(
        PacketDistribution(packet=packet, team=team, web_access_enabled=packet.web_access_enabled) for team in teams
    )
    if distributions:
        logger.info(f"Created {len(distributions)} distributions for packet {packet.id}")
    return distributions


@transaction.atomic
def begin_distribution(packet: Packet) -> list[PacketDistribution]:
    """Start sending a draft packet, making the open event its event, and return the distributions it created for
    the teams on the school list; ValueError says why it can't start.

    Under the school list lock, released when this returns and before any email goes out, so a send can't start
    while the school list or the open event is changing.
    """
    school_list_lock()
    packet.refresh_from_db(fields=["status"])
    if not packet.is_ready_for_distribution():
        raise ValueError(NOT_A_DRAFT)
    event = Event.objects.open()
    if event is None:
        raise ValueError(NO_OPEN_EVENT)
    if packet.event_id != event.pk:
        packet.event = event
        packet.save(update_fields=["event", "updated_at"])
    packet.mark_as_distributing()
    distributions = _create_distributions_for_teams(packet)
    if not distributions or not packet.send_via_email:
        packet.complete_if_done()
    return distributions


@transaction.atomic
def check_resendable(packet: Packet) -> str | None:
    """Why the packet can't be sent again, or None. Team numbers are reshuffled between events, so a resend is only
    safe while the packet's own event is open: refused when no event is open, when the packet has no event, or when
    its event is an earlier one.

    Checked under the school list lock, so it doesn't read an event an import is opening. The lock goes with the
    caller's transaction: callers send their emails after it, outside the lock."""
    school_list_lock()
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


class _PacketEmailOutcomeError(Exception):
    """Submission is unconfirmed, or succeeded but could not be fully recorded."""


_CHECK_DELIVERY = "Email submission or recording is unconfirmed. Check delivery before resending."
_SEND_IN_PROGRESS = "An email for this packet and team is already being sent."
_CLAIM_NOT_RECORDED = "Email was not sent because the attempt could not be recorded."
_DISTRIBUTION_CHANGED = "The distribution changed before this send. Check its current status before resending."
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
        raise _PacketEmailOutcomeError("Email submission was not confirmed. Check delivery before resending.") from e
    if sent == 0:
        raise PacketNotSentError("The mail backend did not send the email.")


def _send_key(packet_id: int, team_id: int) -> str:
    return f"packet-email:{packet_id}:{team_id}"


def _claim_send(dist: PacketDistribution) -> bool:
    # Keep ambiguous sends out of bulk retries even if the process exits or the sent write fails.
    return bool(
        PacketDistribution.objects.filter(
            pk=dist.pk,
            email_status=dist.email_status,
            email_error_message=dist.email_error_message,
            updated_at=dist.updated_at,
        ).update(email_status="pending", email_error_message=_CHECK_DELIVERY)
    )


class PacketDistributionService:
    def distribute_packet(self, packet: Packet) -> int:
        """Wait for admin distribution to finish and return the number of emails with errors."""
        distributions = begin_distribution(packet)
        if not distributions or not packet.send_via_email:
            return 0
        return sum(error is not None for _, error in self._parallel_send(distributions))

    def _team_password(self, team: Team) -> str:
        """The team account's password for this competition, setting a new one in Authentik on first use.

        The team's school info row stays locked until the new password is stored on it, so concurrent sends set it
        once and all carry it."""
        with transaction.atomic():
            school_info = SchoolInfo.objects.select_for_update().filter(team=team).first()
            if school_info is None:
                raise ValueError(f"Team {team.team_number} has no school info; import the school list first")
            if school_info.password:
                return school_info.password
            password, error = set_team_password(team.team_number, actor="packet distribution")
            if password is not None:
                logger.info(f"Generated credentials for team {team.team_number}")
                return password
        # Outside the transaction, so the failed attempt's audit row commits
        raise ValueError(f"Failed to set Authentik password for team {team.team_number}: {error}")

    def _build_packet_email(
        self,
        packet: Packet,
        team: Team,
        recipients: list[str],
        subject: str,
    ) -> EmailMultiAlternatives:
        from core.services.competition import competition_schedule_context

        # Only a single-account team's credentials go in the email; with several, the region hands them out itself
        username, password = (
            (team_username(team.team_number), self._team_password(team)) if single_account() else (None, None)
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

    def send_packet_email(self, distribution: PacketDistribution, override_emails: list[str] | None = None) -> None:
        """Send packet email to a team, or to override_emails instead of the SchoolInfo addresses.

        While the open event has no scores and no start has run in the current window, a packet carrying credentials
        first turns the team account on, so they work when it arrives; the controlled applications stay closed until
        the start. Not once the competition runs, ran or was played: a stop turns the accounts off, and a resend
        before Close Out mustn't turn one back on. A failure to turn it on is logged and audited and doesn't hold the
        email."""
        packet = distribution.packet
        team = distribution.team

        recipients = override_emails or team.school_emails
        if not recipients:
            raise PacketNotSentError(f"No email address for team {team.team_number}")

        email = self._build_packet_email(
            packet,
            team,
            recipients,
            f"{settings.ORG_SHORT_NAME}: {packet.title}",
        )
        stage = event_stage()
        if stage.stage == Stage.READY and not stage.running and not CompetitionConfig.get_config().started_this_window:
            enable_team_account(team.team_number, actor="packet distribution")
        _submit_email(email)

        sent_to = ", ".join(recipients)
        try:
            distribution.mark_as_sent(sent_to)
            packet.complete_if_done()
        except Exception as e:
            raise _PacketEmailOutcomeError(
                "The mail backend accepted the email, but the result could not be fully recorded. "
                "Check delivery before resending."
            ) from e
        logger.info(f"Sent packet {packet.id} to team {team.team_number} at {sent_to}")

    def resend_to_team(self, packet: Packet, team: Team, primary_email: str, secondary_email: str = "") -> str | None:
        """Send the packet to one team again at these addresses, saving them as the team's contacts.

        Returns an operator-facing refusal or send error, or None on success.
        """
        with advisory_lock(_send_key(packet.pk, team.pk)) as locked:
            if not locked:
                return f"Team {team.team_number}: {_SEND_IN_PROGRESS}"
            # Commit the claim and contacts together, releasing the school list lock before sending.
            try:
                with transaction.atomic():
                    if refusal := check_resendable(packet):
                        return refusal
                    dist = PacketDistribution.objects.filter(packet=packet, team=team).first()
                    if dist is None:
                        return f"No distribution record for Team {team.team_number}."
                    school_info = SchoolInfo.objects.filter(team=team).first()
                    if school_info is None:
                        return f"Team {team.team_number} has no school on file. Add it on the School Info page first."
                    if not _claim_send(dist):
                        return f"Team {team.team_number}: {_DISTRIBUTION_CHANGED}"
                    school_info.contact_email = primary_email
                    school_info.secondary_email = secondary_email
                    school_info.save(update_fields=["contact_email", "secondary_email"])
            except DatabaseError:
                logger.exception("Could not claim packet %s, team %s for sending", packet.pk, team.pk)
                return f"Team {team.team_number}: {_CLAIM_NOT_RECORDED}"

            error = self._send_claimed(dist, [e for e in (primary_email, secondary_email) if e])
            return f"Team {team.team_number}: {error}" if error is not None else None

    def send_test_packet_email(self, packet: Packet, team: Team, email: str) -> None:
        """Send a test packet email to a specific address without creating distribution records."""
        msg = self._build_packet_email(packet, team, [email], f"[TEST] {settings.ORG_SHORT_NAME}: {packet.title}")
        _submit_email(msg)

        logger.info(f"Sent test email for packet {packet.id} (team {team.team_number}) to {email}")

    def _send_one(self, dist: PacketDistribution) -> str | None:
        with advisory_lock(_send_key(dist.packet_id, dist.team_id)) as locked:
            if not locked:
                return _SEND_IN_PROGRESS
            try:
                if not _claim_send(dist):
                    return _DISTRIBUTION_CHANGED
            except DatabaseError:
                logger.exception("Could not claim packet %s, team %s for sending", dist.packet_id, dist.team_id)
                return _CLAIM_NOT_RECORDED
            return self._send_claimed(dist)

    def _send_claimed(self, dist: PacketDistribution, override_emails: list[str] | None = None) -> str | None:
        try:
            self.send_packet_email(dist, override_emails)
        except _PacketEmailOutcomeError as e:
            logger.warning("Packet %s, team %s: %s", dist.packet_id, dist.team_id, e)
            return str(e)
        except Exception as e:
            error = str(e) if isinstance(e, PacketNotSentError) else "Email was not sent."
            logger.warning("Packet %s, team %s send failed (%s)", dist.packet_id, dist.team_id, type(e).__name__)
            try:
                dist.mark_as_failed(error)
            except Exception:
                logger.exception(f"Could not record packet email failure: packet {dist.packet_id}, team {dist.team_id}")
                return "Email was not sent, but the failure could not be recorded."
            return error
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

        if distributions and packet.send_via_email:
            sent, errors = yield from self._stream_parallel_send(distributions)
            message = f"Sent {sent}, {errors} with errors" if errors else f"Distributed to {sent} teams"
        else:
            errors = 0
            message = f"Distributed to {len(distributions)} teams" if distributions else "No teams to distribute to"
        yield ndjson_done(message, errors == 0)

    def stream_resend(self, packet: Packet, status_filter: str, only: Collection[int] | None = None) -> Iterator[str]:
        if refusal := check_resendable(packet):
            yield ndjson_done(refusal, success=False)
            return
        matching = PacketDistribution.objects.filter(packet=packet, email_status=status_filter)
        if only is not None:
            matching = matching.filter(pk__in=only)
        if status_filter == "pending":
            matching = matching.filter(email_error_message="", packet__send_via_email=True)
        dists = list(matching.select_related("team"))
        for dist in dists:
            dist.packet = packet
        if not dists:
            yield ndjson_done(f"No {status_filter} distributions eligible for retry")
            return

        sent, errors = yield from self._stream_parallel_send(dists)
        yield ndjson_done(f"Resent {sent}, {errors} with errors" if errors else f"Resent to {sent} teams", errors == 0)

    @transaction.atomic
    def _distributions_for_new_teams(self, packet: Packet) -> list[PacketDistribution]:
        """Create the packet's distributions for teams on the school list without one, and return them.

        ValueError says why not: the packet wasn't sent yet, or check_resendable's refusal. The status is read under
        the school list lock, so a first send of the packet has created its distributions by then, and the list can't
        change between the checks and the new distributions."""
        refusal = check_resendable(packet)  # Takes the lock, before the status is read
        packet.refresh_from_db(fields=["status"])
        if not packet.is_sent:
            raise ValueError(NOT_SENT_YET)
        if refusal:
            raise ValueError(refusal)
        return _create_distributions_for_teams(packet)

    def stream_send_to_new_teams(self, packet: Packet) -> Iterator[str]:
        """Send a sent packet to the teams added to the school list since, which have no distribution of it.

        Its event must still be the open one. The emails go out after the school list lock is released;
        completes a distributing packet if every distribution is then done."""
        try:
            distributions = self._distributions_for_new_teams(packet)
        except ValueError as refused:
            yield ndjson_done(str(refused), success=False)
            return
        if not distributions:
            yield ndjson_done(NO_NEW_DISTRIBUTIONS)
            return
        if not packet.send_via_email:
            packet.complete_if_done()
            sent, errors = len(distributions), 0
        else:
            sent, errors = yield from self._stream_parallel_send(distributions)
        message = f"Sent {sent}, {errors} with errors" if errors else f"Sent to {sent} new team(s)"
        # Extras uploaded before these teams had their numbers have none for them
        numbers = sorted(dist.team.team_number for dist in distributions)
        if packet.team_extras and (no_extras := [n for n in numbers if str(n) not in packet.team_extras]):
            message += f". No per-team extras for {', '.join(f'Team {n}' for n in no_extras)}."
        yield ndjson_done(message, errors == 0)
