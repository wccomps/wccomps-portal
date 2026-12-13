"""Close Out Event freezes the results, deletes the live data, closes the event and queues the Discord cleanup in one
transaction: all of it or nothing."""

import hashlib
import io
import json
import threading
import zipfile
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import OperationalError, connection
from django.urls import reverse
from django.utils import timezone
from packets.models import Packet
from scoring.export import DATASETS
from scoring.models import InjectScore, OrangeTeamScore, QuotientMetadataCache, RedTeamScore, ServiceScore

from core.models import AuditLog, CompetitionConfig, QueuedAnnouncement, QueuedTask
from registration.models import Event, EventArchive, EventResult, EventScoringEvidence, School, Season
from registration.services import (
    CloseOutError,
    NewSeason,
    SchoolChange,
    SchoolListRow,
    clear_leftover_data,
    close_out_capture,
    close_out_event,
    import_problem,
    import_school_list,
    set_team_school,
)
from registration.stage import Stage, event_stage
from registration.tests.shown import close_reviewed_event, new_event
from team.models import DiscordLink, SchoolInfo, Team
from ticketing.models import Ticket, TicketAttachment, TicketComment, TicketHistory

# close_out_event must be the outermost transaction, as in production
pytestmark = pytest.mark.django_db(transaction=True)


def _oct_3():
    return new_event("Invitational 1", date(2026, 10, 3), "invitational")


@pytest.fixture
def event():
    season = Season.objects.create(name="2026", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Inv", event_type="invitational", date=date(2026, 10, 3), is_active=True
    )
    for number, points in ((1, 300), (2, 200)):
        team = Team.objects.create(team_number=number, team_name=f"Team {number:02d}", is_active=True)
        ServiceScore.objects.create(team=team, service_points=Decimal(points))
        set_team_school(team, f"School {number}", contact_email=f"c{number}@example.edu")
    return event


def _cleanups():
    return list(QueuedTask.objects.filter(task_type="reconcile_teams"))


def _assert_nothing_written(event=None, scores=2):
    assert not EventResult.objects.exists()
    assert not EventArchive.objects.exists()
    assert _cleanups() == []
    assert not AuditLog.objects.filter(action="event_closed_out").exists()
    assert ServiceScore.objects.count() == scores
    if event is not None:
        event.refresh_from_db()
        assert event.is_active and not event.is_finalized


def test_live_card_needs_review_of_the_exact_school_before_mail_or_close_out(event, client, gold_team_user):
    from scoring.dispatch import dispatch_overview

    event.roster_state = Event.RosterState.LEGACY
    event.save(update_fields=["roster_state"])
    preview = close_out_capture(event).preview(event)
    assignment = event.team_assignments.get(team__team_number=1)
    assignment.needs_score_review = True
    assignment.save(update_fields=["needs_score_review"])
    with pytest.raises(CloseOutError, match="Verify"):
        close_out_event(event, "gold", preview=preview, roster_reviewed=True)
    _assert_nothing_written(event)
    assert not dispatch_overview().rows[0].can_send_team

    client.force_login(gold_team_user)
    url = reverse("registration_event_detail", args=[event.pk])
    token = client.get(url).context["score_review"]
    School.objects.filter(pk=assignment.school_id).update(name="Corrected School")
    client.post(url, {"score_review": token})
    assert event.team_assignments.get(pk=assignment.pk).needs_score_review
    current = client.get(url).context["score_review"]
    for _ in range(2):
        client.post(url, {"score_review": current})
    assert AuditLog.objects.filter(action="score_owners_verified", target_id=event.pk).count() == 1
    assert dispatch_overview().rows[0].can_send_team
    assert close_reviewed_event(event, "gold").results == 2


def test_close_out_freezes_wipes_closes_and_queues_the_cleanup(event):
    Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.FROZEN)
    now = timezone.now()
    CompetitionConfig.objects.update_or_create(
        pk=1, defaults={"competition_start_time": now, "competition_end_time": now, "start_message": "VM: admin/pw"}
    )
    QuotientMetadataCache.objects.create()
    QueuedAnnouncement.objects.create(team=Team.objects.get(team_number=1), message="Hi", sender_name="gold")
    _link_team(Team.objects.get(team_number=1))

    outcome = close_reviewed_event(event, "gold")

    assert outcome.results == 2
    results = list(EventResult.objects.filter(event=event))
    assert [(r.school.name, r.team_number, r.rank) for r in results] == [("School 1", 1, 1), ("School 2", 2, 2)]
    assert results[0].total_score == Decimal(300)
    assert outcome.wiped.deleted["ServiceScore"] == 2
    assert not ServiceScore.objects.exists()
    event.refresh_from_db()
    assert not event.is_active and event.is_finalized
    assert event.roster_state == Event.RosterState.FROZEN
    assert Event.objects.open() is None
    # The school list and the event's assignments stay
    assert SchoolInfo.objects.count() == 2
    assert event.team_assignments.count() == 2
    [cleanup] = _cleanups()
    # The bot does only the Discord side for a close-out: every database reset is in this transaction
    assert cleanup.payload == {"requested_by": "gold", "open_event_id": None}
    config = CompetitionConfig.get_config()
    assert (config.competition_start_time, config.competition_end_time, config.start_message) == (None, None, "")
    assert not QuotientMetadataCache.objects.exists()
    assert not QueuedAnnouncement.objects.exists()
    log = AuditLog.objects.get(action="event_closed_out")
    assert log.target_id == event.pk
    assert log.details["results"] == 2
    assert log.details["deleted_counts"] == {"ServiceScore": 2, "BlueTeamDiscordLink": 1, "QueuedAnnouncement": 1}
    assert not AuditLog.objects.filter(action__in=["event_finalized", "event_cleared"]).exists()
    # The cleared schedule shows at once: the teardown report queues its own refresh later
    assert QueuedTask.objects.filter(task_type="competition_status_changed").count() == 1


def test_the_archive_is_taken_before_the_wipe(event):
    close_reviewed_event(event, "gold")

    with zipfile.ZipFile(io.BytesIO(EventArchive.objects.get(event=event).close_out_data)) as zipped:
        names = set(zipped.namelist())
        final_scores = zipped.read(f"{DATASETS['final_scores'].filename}.csv").decode()
    assert names == {
        "event_roster.json",
        *(f"{d.filename}.{ext}" for d in DATASETS.values() for ext in ("csv", "json")),
    }
    # Ranked from the live scores: after the wipe no team has a rank
    assert final_scores.splitlines()[1].startswith("1,")


def test_the_archive_keeps_each_tickets_thread_history_and_attachment_records(event, client, gold_team_user):
    """A ticket's comments are its chat thread as the portal recorded it: the archive keeps them, the history and
    what each attachment was, and its download serves them once the wipe has deleted them."""
    blue = User.objects.create_user("blue1")
    ticket = Ticket.objects.create(ticket_number="T001-001", team=Team.objects.get(team_number=1), title="Help")
    TicketComment.objects.create(ticket=ticket, author=blue, comment_text="Yes, start the call", discord_message_id=7)
    TicketComment.objects.create(ticket=ticket, author=None, comment_text="Done from the page")
    TicketHistory.objects.create(ticket=ticket, action="claimed", actor=gold_team_user, details={"points": 100})
    TicketAttachment.with_file(b"screenshot", "proof.png", ticket=ticket, uploaded_by="blue1").save()

    close_reviewed_event(event, "gold")

    assert not TicketComment.objects.exists() and not TicketAttachment.objects.exists()
    client.force_login(gold_team_user)
    response = client.get(reverse("registration_event_archive", kwargs={"event_id": event.pk}))
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as zipped:
        comments = json.loads(zipped.read("ticket_comments.json"))["ticket_comments"]
        history = json.loads(zipped.read("ticket_history.json"))["ticket_history"]
        [attachment] = json.loads(zipped.read("ticket_attachments.json"))["ticket_attachments"]
        history_csv = zipped.read("ticket_history.csv").decode()
    assert [(c["ticket_number"], c["author"], c["source"], c["comment_text"]) for c in comments] == [
        ("T001-001", "blue1", "discord", "Yes, start the call"),
        ("T001-001", "Unknown", "web", "Done from the page"),
    ]
    actions = [(h["action"], h["actor"], h["details"]) for h in history]
    assert actions == [("claimed", gold_team_user.username, {"points": 100})]
    assert '"{""points"": 100}"' in history_csv
    assert (attachment["filename"], attachment["size"], attachment["sha256"]) == (
        "proof.png",
        len(b"screenshot"),
        hashlib.sha256(b"screenshot").hexdigest(),
    )


def test_the_event_page_offers_only_an_archive_that_exists(event, client, gold_team_user):
    client.force_login(gold_team_user)
    url = reverse("registration_event_archive", kwargs={"event_id": event.pk})

    assert client.get(url).status_code == 404
    assert url not in client.get(reverse("registration_event_detail", kwargs={"event_id": event.pk})).content.decode()
    close_reviewed_event(event, "gold")
    assert url in client.get(reverse("registration_event_detail", kwargs={"event_id": event.pk})).content.decode()


def test_results_follow_a_real_school_rename(event):
    team = Team.objects.get(team_number=2)
    set_team_school(team, "Renamed University", contact_email="c@example.edu", change=SchoolChange.RENAME)

    close_reviewed_event(event, "gold")

    assert EventResult.objects.get(event=event, team_number=2).school.name == "Renamed University"


def test_results_are_the_schools_assigned_at_the_event(event):
    """The event's assignments decide, as the close-out checks read them: a school assigned at the event with no school
    list row still gets its result."""
    SchoolInfo.objects.filter(team__team_number=2).delete()

    close_reviewed_event(event, "gold")

    assert sorted(EventResult.objects.filter(event=event).values_list("school__name", flat=True)) == [
        "School 1",
        "School 2",
    ]


def test_unreadable_saved_card_refuses_instead_of_regenerating(event):
    Event.objects.filter(pk=event.pk).update(is_finalized=True)
    EventResult.objects.create(
        event=event, school=School.for_name("School 1"), team_number=1, rank=2, total_score=1, scorecard={}, version=1
    )

    with pytest.raises(CloseOutError, match="A saved scorecard cannot be read"):
        close_reviewed_event(event, "gold")
    assert EventResult.objects.filter(event=event, team_number=1, scorecard={}).exists()
    assert ServiceScore.objects.count() == 2 and not EventArchive.objects.filter(event=event).exists()


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (
            lambda event: CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": True}),
            "^The competition is running. When the competition ends, stop it with Stop Competition",
        ),
        (
            lambda event: InjectScore.objects.create(
                team=Team.objects.create(team_number=3, team_name="Team 03"),
                inject_id="1",
                inject_name="Memo",
                points_awarded=Decimal(5),
            ),
            "Team 3 has scores but no school",
        ),
        (lambda event: event.team_assignments.all().delete(), "no schools on its list"),
    ],
    ids=["running", "scored-team-without-school", "no-schools"],
)
def test_a_refusal_writes_nothing(event, setup, message):
    setup(event)
    scores = ServiceScore.objects.count()

    with pytest.raises(CloseOutError, match=message):
        close_reviewed_event(event, "gold")

    _assert_nothing_written(event, scores)


def test_close_out_ends_the_timers_series(event):
    """Otherwise the timer would carry on retrying a stop into the next event."""
    CompetitionConfig.objects.update_or_create(
        pk=1,
        defaults={"timer_series_enable": False, "timer_series_attempt": 2, "timer_series_started": timezone.now()},
    )

    close_reviewed_event(event, "gold")

    config = CompetitionConfig.get_config()
    assert (config.timer_series_enable, config.timer_series_attempt, config.timer_series_started) == (None, 0, None)


def test_a_close_out_while_a_start_or_stop_runs_is_refused(event):
    """A stop running alongside would sync service scores back into the data the close-out clears."""
    from core.services.competition import COMPETITION_RUN_LOCK_ID

    held, release = threading.Event(), threading.Event()

    def run_in_progress() -> None:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(%s)", [COMPETITION_RUN_LOCK_ID])
            held.set()
            release.wait(10)
        finally:
            connection.close()

    holder = threading.Thread(target=run_in_progress)
    holder.start()
    held.wait(10)
    try:
        with pytest.raises(CloseOutError, match="A competition start or stop is running"):
            close_reviewed_event(event, "gold")
    finally:
        release.set()
        holder.join(10)
    _assert_nothing_written(event)


def test_a_finding_for_an_unassigned_team_does_not_silently_close_a_frozen_event(event):
    Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.FROZEN)
    unlisted = Team.objects.create(team_number=3, team_name="Team 03", is_active=True)
    finding = RedTeamScore.objects.create(points_per_team=Decimal(10), submitted_by=User.objects.create_user("red"))
    finding.affected_teams.add(unlisted)

    with pytest.raises(CloseOutError, match="Team 3 has scores but no school.*reconcile the unmatched scores"):
        close_reviewed_event(event, "gold")
    _assert_nothing_written(event)


def test_an_event_closed_since_the_page_loaded_is_refused(event):
    Event.objects.filter(pk=event.pk).update(is_active=False)

    with pytest.raises(CloseOutError, match="is no longer open. Reload the page"):
        close_reviewed_event(event, "gold")
    assert not EventResult.objects.exists()
    assert _cleanups() == []
    assert ServiceScore.objects.count() == 2


def test_a_new_event_is_refused_once_an_event_is_open(event):
    with pytest.raises(CloseOutError, match="was opened since the page loaded. Reload the page"):
        close_reviewed_event(new_event("Invitational 2", date(2026, 11, 3), "invitational"), "gold")
    assert Event.objects.count() == 1
    _assert_nothing_written(event)


@pytest.mark.parametrize("failing", ["registration.services.wipe_competition_data", "core.models.QueuedTask.enqueue"])
def test_a_failure_after_the_freeze_writes_nothing(event, failing):
    omitted = Team.objects.get(team_number=2)
    Team.objects.filter(pk=omitted.pk).update(is_active=False)
    inject = InjectScore.objects.create(
        team=omitted,
        inject_id="1",
        inject_name="Synthetic",
        points_awarded=12,
        is_approved=True,
        feedback="Synthetic approved feedback",
        feedback_approved=True,
    )
    orange = OrangeTeamScore.objects.create(
        team=omitted,
        description="Synthetic check",
        points_awarded=7,
        is_approved=True,
    )
    with patch(failing, side_effect=RuntimeError("boom")), pytest.raises(RuntimeError):
        close_reviewed_event(event, "gold")

    _assert_nothing_written(event)
    assert not EventScoringEvidence.objects.exists()
    inject.refresh_from_db()
    orange.refresh_from_db()
    assert (inject.team_id, inject.points_awarded, inject.feedback, inject.feedback_approved) == (
        omitted.pk,
        12,
        "Synthetic approved feedback",
        True,
    )
    assert (orange.team_id, orange.points_awarded, orange.is_approved) == (omitted.pk, 7, True)


def _sent_packet(**fields):
    return Packet.objects.create(
        title="Rules",
        file_data=b"x",
        filename="r.pdf",
        mime_type="application/pdf",
        file_size=1,
        uploaded_by="gold",
        **fields,
    )


def test_with_no_event_open_it_creates_and_closes_the_event_for_the_current_school_list():
    """The Oct 3 event ran without an import: no event was ever opened or finalized."""
    season = Season.objects.create(name="2026", year=2026, is_active=True)
    first = Team.objects.create(team_number=5, team_name="Team 05", is_active=True)
    second = Team.objects.create(team_number=6, team_name="Team 06", is_active=True)
    set_team_school(first, "Example University", contact_email="c@example.edu")
    set_team_school(second, "School Two", contact_email="c2@example.edu")
    sent = _sent_packet(status="completed")
    sending = _sent_packet(status="distributing")
    draft = _sent_packet(status="draft")
    earlier = Event.objects.create(season=season, name="Earlier", event_type="qualifier", date=date(2026, 9, 1))
    stamped = _sent_packet(status="completed", event=earlier)
    ServiceScore.objects.create(team=first, service_points=Decimal(100))
    assert event_stage().stage == Stage.UNRECORDED

    outcome = close_reviewed_event(_oct_3(), "gold")

    event = outcome.event
    assert outcome.results == 2
    event.refresh_from_db()
    assert not event.is_active and event.is_finalized
    assert event.season == season
    assert (event.name, event.date, event.event_type) == ("Invitational 1", date(2026, 10, 3), "invitational")
    assert not event.registration_open
    assert sorted(event.team_assignments.values_list("team__team_number", "school__name")) == [
        (5, "Example University"),
        (6, "School Two"),
    ]
    assert {(result.team_number, result.school.name) for result in event.results.select_related("school")} == {
        (5, "Example University"),
        (6, "School Two"),
    }
    for packet, owner in ((sent, event), (sending, event), (draft, None), (stamped, earlier)):
        packet.refresh_from_db()
        assert packet.event == owner
    assert not ServiceScore.objects.exists()
    assert len(_cleanups()) == 1
    assert SchoolInfo.objects.get(team=first).school_name == "Example University"
    assert event_stage().stage == Stage.IDLE


def test_with_no_event_open_a_failure_writes_nothing():
    Season.objects.create(name="2026", year=2026, is_active=True)
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    set_team_school(team, "Example University", contact_email="c@example.edu")
    ServiceScore.objects.create(team=team, service_points=Decimal(100))

    with (
        patch("registration.services.wipe_competition_data", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError),
    ):
        close_reviewed_event(_oct_3(), "gold")

    assert not Event.objects.exists()
    _assert_nothing_written(scores=1)


def test_with_no_event_open_it_needs_an_active_season():
    Season.objects.create(name="2025", year=2025, is_active=False)
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    set_team_school(team, "Example University", contact_email="c@example.edu")
    ServiceScore.objects.create(team=team, service_points=1)

    with pytest.raises(CloseOutError, match="No season is active"):
        close_reviewed_event(_oct_3(), "gold")
    assert not Event.objects.exists()
    _assert_nothing_written(scores=1)


def test_close_out_does_not_start_a_new_season():
    old = Season.objects.create(name="2026", year=2026, is_active=True)
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    set_team_school(team, "Example University", contact_email="c@example.edu")
    ServiceScore.objects.create(team=team, service_points=1)

    with pytest.raises(CloseOutError) as refused:
        close_reviewed_event(new_event("Inv", date(2027, 10, 2), "invitational", NewSeason("2027", 2027)), "gold")
    assert str(refused.value) == "Close Out records the scores in the active season; it doesn't start a new season."
    assert list(Season.objects.all()) == [old] and old.is_active
    _assert_nothing_written(scores=1)


def test_with_no_event_open_a_name_used_in_the_season_is_refused():
    season = Season.objects.create(name="2026", year=2026, is_active=True)
    Event.objects.create(season=season, name="Invitational 1", event_type="qualifier", date=date(2026, 9, 1))
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    set_team_school(team, "Example University", contact_email="c@example.edu")
    ServiceScore.objects.create(team=team, service_points=1)

    with pytest.raises(CloseOutError, match="already has an event named Invitational 1"):
        close_reviewed_event(_oct_3(), "gold")
    assert Event.objects.count() == 1
    _assert_nothing_written(scores=1)


def test_with_no_event_open_and_no_live_data_there_is_nothing_to_close_out(event):
    close_reviewed_event(event, "gold")

    with pytest.raises(CloseOutError, match="Nothing to close out"):
        close_reviewed_event(new_event("Invitational 2", date(2026, 11, 3), "invitational"), "gold")
    assert list(Event.objects.all()) == [event]
    assert len(_cleanups()) == 1


def _link_team(team):
    user = User.objects.create_user(f"blue{team.team_number}")
    DiscordLink.objects.create(team=team, discord_id=team.team_number, discord_username="blue", user=user)


def test_an_open_event_with_no_scores_is_refused_even_once_teams_linked(event):
    """Right after an import: one confirmation would freeze an all-zero event for good and tear down Discord."""
    ServiceScore.objects.all().delete()
    _link_team(Team.objects.get(team_number=1))

    assert event_stage().stage == Stage.READY
    with pytest.raises(CloseOutError, match="No team has scores yet"):
        close_reviewed_event(event, "gold")
    _assert_nothing_written(event, scores=0)


def _closed_out_with_a_late_score(event):
    close_reviewed_event(event, "gold")
    ServiceScore.objects.create(team=Team.objects.get(team_number=1), service_points=Decimal(7))


def test_scores_after_a_close_out_can_be_recorded_at_a_new_event(event):
    """An event that ran without an import after the first close-out is not leftovers."""
    _closed_out_with_a_late_score(event)

    assert event_stage().stage == Stage.UNRECORDED
    outcome = close_reviewed_event(new_event("Invitational 2", date(2026, 11, 3), "invitational"), "gold")

    assert outcome.results == 2
    assert EventResult.objects.get(event=outcome.event, team_number=1).total_score > 0
    assert len(_cleanups()) == 2


def test_clearing_unrecorded_scores_after_a_close_out_keeps_the_schedule_and_lets_the_import_through(event):
    _closed_out_with_a_late_score(event)
    Team.objects.filter(team_number=2).update(ticket_counter=4)
    now = timezone.now()
    CompetitionConfig.objects.update_or_create(
        pk=1, defaults={"competition_start_time": now, "competition_end_time": now}
    )
    new = new_event("Qual", date(2026, 11, 7), "qualifier")
    assert "not recorded at any event yet" in import_problem(new)

    wiped = clear_leftover_data("gold")

    assert wiped.deleted["ServiceScore"] == 1
    assert wiped.ticket_counters_reset == 1
    assert event_stage().stage == Stage.IDLE
    # A start may already be scheduled for the next event
    config = CompetitionConfig.get_config()
    assert (config.competition_start_time, config.competition_end_time) == (now, now)
    details = AuditLog.objects.get(action="leftover_data_cleared").details
    assert details["deleted_counts"] == {"ServiceScore": 1}
    assert details["ticket_counters_reset"] == 1
    assert EventResult.objects.filter(event=event).count() == 2
    rows = [SchoolListRow(team_number=2, school_name="Example University", contact_email="c@example.edu")]
    import_school_list(new, rows, "gold")
    assert Event.objects.open().name == "Qual"


def test_live_data_with_no_scores_is_leftovers_to_clear(event):
    Event.objects.filter(pk=event.pk).update(is_active=False)
    ServiceScore.objects.all().delete()
    _link_team(Team.objects.get(team_number=1))

    assert event_stage().stage == Stage.LEFTOVERS
    assert "Clear leftover data" in import_problem(new_event("Qual", date(2026, 11, 7), "qualifier"))
    with pytest.raises(CloseOutError, match="Nothing to close out"):
        close_reviewed_event(new_event("Qual", date(2026, 11, 7), "qualifier"), "gold")

    assert clear_leftover_data("gold").deleted["BlueTeamDiscordLink"] == 1
    assert event_stage().stage == Stage.IDLE


@pytest.mark.parametrize("pgcode", ["40001", "40P01"])
def test_clearing_leftovers_refuses_a_conflict_like_close_out(event, pgcode):
    _closed_out_with_a_late_score(event)

    class CouldNotSerializeError(Exception):
        pgcode = ""

    cause = CouldNotSerializeError()
    cause.pgcode = pgcode
    failure = OperationalError("could not serialize access, or a deadlock")
    failure.__cause__ = cause

    with (
        patch("registration.services.wipe_competition_data", side_effect=failure),
        pytest.raises(CloseOutError, match="Something changed while closing out"),
    ):
        clear_leftover_data("gold")
    assert ServiceScore.objects.exists()


def test_clearing_leftovers_is_refused_while_the_competition_runs(event):
    _closed_out_with_a_late_score(event)
    CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": True})

    with pytest.raises(
        CloseOutError,
        match="^The competition is running. When the competition ends, stop it with Stop Competition",
    ):
        clear_leftover_data("gold")
    assert ServiceScore.objects.count() == 1


def test_with_an_event_open_its_data_is_not_leftovers(event):
    assert event_stage().stage == Stage.PLAYED
    with pytest.raises(CloseOutError, match="Close Out Event"):
        clear_leftover_data("gold")
    assert ServiceScore.objects.count() == 2


def test_after_a_close_out_a_replace_import_opens_the_next_event(event):
    new = new_event("Qual", date(2026, 11, 7), "qualifier")
    assert "Close Out Event" in import_problem(new)
    close_reviewed_event(event, "gold")
    rows = [SchoolListRow(team_number=2, school_name="Example University", contact_email="c@example.edu")]

    assert import_problem(new) == ""
    import_school_list(new, rows, "gold")

    opened = Event.objects.open()
    assert opened.name == "Qual"
    assert list(opened.team_assignments.values_list("school__name", flat=True)) == ["Example University"]
    assert EventResult.objects.filter(event=event).count() == 2
    assert event.team_assignments.count() == 2


def test_scores_never_recorded_point_the_import_at_close_out_and_cannot_be_cleared(event):
    Event.objects.filter(pk=event.pk).update(is_active=False)

    assert event_stage().stage == Stage.UNRECORDED
    assert "Close Out Event" in import_problem(new_event("Qual", date(2026, 11, 7), "qualifier"))
    with pytest.raises(CloseOutError, match="Close out the event with Close Out Event"):
        clear_leftover_data("gold")
    assert ServiceScore.objects.count() == 2


def test_two_close_outs_at_once_close_it_out_once(event):
    errors: list[Exception] = []
    preview = close_out_capture(event).preview(event)

    def run():
        try:
            close_out_event(event, "gold", preview=preview, roster_reviewed=True)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        finally:
            connection.close()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(errors) == 1 and isinstance(errors[0], CloseOutError)
    assert "no longer open" in str(errors[0])
    assert EventResult.objects.filter(event=event).count() == 2
    assert len(_cleanups()) == 1


def _while_closing_out(change):
    """Patch the wipe so another connection commits change between the freeze and the wipe."""
    from registration import services

    real_wipe = services.wipe_competition_data

    def wipe():
        def run():
            try:
                change()
            finally:
                connection.close()

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        return real_wipe()

    return patch("registration.services.wipe_competition_data", wipe)


def test_a_score_changed_while_closing_out_refuses_and_writes_nothing(event):
    """At READ COMMITTED the wipe would delete the new points without their being frozen."""
    with (
        _while_closing_out(lambda: ServiceScore.objects.filter(team__team_number=2).update(service_points=400)),
        pytest.raises(CloseOutError, match="^Something changed while closing out; nothing was changed. Try again.$"),
    ):
        close_reviewed_event(event, "gold")

    _assert_nothing_written(event)
    assert ServiceScore.objects.get(team__team_number=2).service_points == 400


def test_a_row_created_while_closing_out_stays_as_live_data(event):
    def grade():
        InjectScore.objects.create(
            team=Team.objects.get(team_number=1), inject_id="9", inject_name="Late", points_awarded=5
        )

    with _while_closing_out(grade):
        close_reviewed_event(event, "gold")

    assert list(InjectScore.objects.values_list("inject_id", flat=True)) == ["9"]
    assert event_stage().stage == Stage.UNRECORDED


@pytest.mark.parametrize("pgcode", ["40001", "40P01"])
def test_a_serialization_failure_or_deadlock_inside_a_callers_transaction_is_a_refusal(event, pgcode):
    class CouldNotSerializeError(Exception):
        pgcode = ""

    cause = CouldNotSerializeError()
    cause.pgcode = pgcode
    failure = OperationalError("could not serialize access, or a deadlock")
    failure.__cause__ = cause

    with (
        patch("registration.services.wipe_competition_data", side_effect=failure),
        pytest.raises(CloseOutError, match="Something changed while closing out"),
    ):
        close_reviewed_event(event, "gold")
    _assert_nothing_written(event)
