"""The lifecycle table: for each stage, whether the competition runs and what is done, the one next action."""

from decimal import Decimal

import pytest
from scoring.models import ServiceScore

from core.models import AuditLog
from registration.models import Event, Season
from registration.stage import ACTIONS, Action, EventStage, Stage, event_stage
from team.models import Team


def _stage(stage, *, running=False, packets_sent=False, scorecard_coverage_complete=False):
    event = Event(name="Inv", season=Season(name="2026", year=2026)) if stage in (Stage.READY, Stage.PLAYED) else None
    reading = EventStage(
        stage=stage,
        event=event,
        running=running,
        live_data=stage != Stage.IDLE,
        closed_out_before=False,
        packets_sent=packets_sent,
    )
    reading.__dict__["scorecard_coverage_complete"] = scorecard_coverage_complete
    return reading


@pytest.mark.parametrize(
    ("stage", "facts", "action"),
    [
        (Stage.IDLE, {}, Action.IMPORT),
        (Stage.READY, {}, Action.SEND_PACKETS),
        (Stage.READY, {"packets_sent": True}, Action.START),
        (Stage.READY, {"packets_sent": True, "running": True}, Action.STOP),
        (Stage.PLAYED, {"running": True}, Action.STOP),
        (Stage.PLAYED, {}, Action.FINISH),
        (Stage.PLAYED, {"scorecard_coverage_complete": True}, Action.CLOSE_OUT),
        (Stage.UNRECORDED, {}, Action.CLOSE_OUT),
        (Stage.UNRECORDED, {"scorecard_coverage_complete": True}, Action.CLOSE_OUT),
        (Stage.LEFTOVERS, {}, Action.CLEAR),
        (Stage.IDLE, {"running": True}, Action.STOP),
    ],
)
def test_each_stage_has_one_next_action(stage, facts, action):
    read = _stage(stage, **facts)

    assert read.next_action == action
    assert read.next_step == ACTIONS[action].instruction.format(event=read.event)


def test_every_action_says_what_to_do_and_names_its_link():
    for action in Action:
        assert ACTIONS[action].instruction.endswith(".") and ACTIONS[action].link_label


@pytest.mark.django_db
def test_released_packet_counts_but_bulk_mail_totals_do_not_complete_finish(current_event):
    from packets.models import Packet

    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    ServiceScore.objects.create(team=team, service_points=Decimal(1))
    stage = event_stage()
    assert not stage.packets_sent
    assert stage.next_action == Action.FINISH

    Packet.objects.create(
        title="P",
        file_data=b"x",
        filename="p.pdf",
        mime_type="application/pdf",
        file_size=1,
        status="completed",
        event=current_event,
    )
    AuditLog.objects.create(
        action="scorecards_emailed",
        admin_user="gold",
        target_entity="event",
        target_id=current_event.pk,
        details={"event": current_event.pk},
    )
    stage = event_stage()
    assert stage.packets_sent
    assert stage.next_action == Action.FINISH


@pytest.mark.django_db
def test_an_eventless_bulk_record_does_not_identify_the_competition():
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    ServiceScore.objects.create(team=team, service_points=Decimal(1))
    AuditLog.objects.create(
        action="scorecards_emailed", admin_user="gold", target_entity="event", target_id=0, details={"event": None}
    )

    stage = event_stage()
    assert not stage.scorecard_coverage_complete
    assert stage.next_action == Action.CLOSE_OUT
