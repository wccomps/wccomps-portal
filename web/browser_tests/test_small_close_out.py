import csv
import json
from datetime import date
from decimal import Decimal
from io import BytesIO
from zipfile import ZipFile

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from orange_team.models import OrangeCheck
from packets.models import Packet, PacketDistribution
from playwright.sync_api import expect
from registration.models import (
    Event,
    EventArchive,
    EventResult,
    EventScoringEvidence,
    EventTeamAssignment,
    School,
    Season,
)
from registration.services import current_snapshots
from registration.tests.shown import legacy_bulk_receipt
from scoring.models import (
    InjectScore,
    OrangeTeamScore,
    ScoringExclusion,
    ScoringTemplate,
    ServiceCorrection,
    ServiceCorrectionBatch,
    ServiceDetail,
    ServiceScore,
)
from scoring.service_corrections import portal_digest

from core.models import AuditLog, CompetitionConfig, QueuedTask
from team.models import Team

from .conftest import create_session_context

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def stopped():
    season = Season.objects.create(name="Synthetic season", year=2030, is_active=True)
    event = Event.objects.create(season=season, name="Synthetic event", date=date(2030, 1, 1), is_active=True)
    CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": False})
    packet = Packet.objects.create(
        event=event,
        title="Synthetic packet",
        status="completed",
        uploaded_by="fixture",
        filename="example.pdf",
        file_data=b"%PDF-1.7",
        file_size=8,
        mime_type="application/pdf",
    )
    for slot, points in [(1, 100), (41, 200), (49, 130), (50, 150)]:
        team = Team.objects.create(team_name=f"Example {slot}", team_number=slot, is_active=slot in (49, 50))
        EventTeamAssignment.objects.create(event=event, school=School.for_name(f"School {slot}"), team=team)
        PacketDistribution.objects.create(packet=packet, team=team, email_status="sent")
        ServiceScore.objects.create(team=team, service_points=points, sla_violations=-5)
        ServiceDetail.objects.create(team=team, service_name="Example-HTTPS", points=points, sla_violations=1)
    ServiceDetail.objects.create(team=Team.objects.get(team_number=41), service_name="RestrictedOnly", points=7)
    omitted = Team.objects.get(team_number=41)
    for inject_id, points, note, grade_approved, feedback_approved in [
        ("released", 12, "Synthetic approved feedback for slot 41", True, True),
        ("draft", 8, "Synthetic unpublished feedback for slot 41", True, False),
        ("unapproved", 9, "Synthetic feedback attached to an unapproved grade", False, True),
    ]:
        InjectScore.objects.create(
            team=omitted,
            inject_id=inject_id,
            inject_name=inject_id,
            points_awarded=points,
            feedback=note,
            is_approved=grade_approved,
            feedback_approved=feedback_approved,
        )
    OrangeTeamScore.objects.create(team=omitted, points_awarded=7, description="Synthetic check", is_approved=True)
    batch = ServiceCorrectionBatch.objects.create(
        event=event,
        service_name="Example-HTTPS",
        ruling="synthetic ruling",
        manifest_sha256="a" * 64,
        baseline_sha256="b" * 64,
        portal_baseline_sha256=portal_digest("Example-HTTPS"),
        service_modifier="1.5",
    )
    ServiceCorrection.objects.create(
        batch=batch,
        team=Team.objects.get(team_number=50),
        quotient_team_id=91,
        service_credit=-10,
        sla_credit=5,
    )
    return event, packet, batch


def _save_cards(event):
    return EventResult.objects.bulk_create(
        [
            EventResult(
                event=event,
                school_id=school,
                team_number=card.standing.team.team_number,
                rank=card.standing.rank,
                total_score=card.standing.total_score,
                scorecard=card.scorecard,
            )
            for school, card in current_snapshots(event).items()
        ]
    )


def _legacy_zip(event):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("original.txt", "Synthetic retained capture")
    return EventArchive.objects.create(event=event, data=buffer.getvalue())


@pytest.mark.browser
def test_recovery_shows_the_reviewed_event_and_requires_reload_after_its_date_changes(
    gold_team_user, live_server, pw_browser
):
    from registration.services import set_team_school

    season = Season.objects.create(name="Synthetic season", year=2030, is_active=True)
    event = Event.objects.create(season=season, name="Synthetic event", date=date(2030, 1, 1))
    team = Team.objects.create(team_name="Example blue team", team_number=1, is_active=True)
    set_team_school(team, "Example University", contact_email="coach@example.test")
    ServiceScore.objects.create(team=team, service_points=100)

    with create_session_context(pw_browser, live_server, gold_team_user) as context:
        context.route(
            "**/*",
            lambda route: route.continue_() if route.request.url.startswith(live_server.url + "/") else route.abort(),
        )
        page = context.new_page()
        page.goto(live_server.url + reverse("admin_competition"))
        event.date = date(2030, 1, 2)
        event.save(update_fields=["date", "updated_at"])

        page.get_by_label("Event played").select_option(str(event.pk))
        expect(page.get_by_text("This event changed since the page loaded.", exact=False)).to_be_visible()
        close = page.get_by_role("button", name="Close Out Event", exact=True)
        expect(close).to_be_disabled()
        page.reload()
        page.get_by_label("Event played").select_option(str(event.pk))
        reviewed = page.get_by_role("strong").filter(has_text="Synthetic event (Synthetic season) — Jan. 2, 2030")
        expect(reviewed).to_be_visible()
        expect(page.get_by_text("Example University (Team 1): Rank 1,", exact=False)).to_be_visible()
        expect(close).to_be_enabled()


@pytest.mark.browser
@pytest.mark.parametrize("saved", [False, True], ids=["current", "saved-and-retained-zip"])
def test_gold_closes_stopped_event_with_inactive_assigned_scores(
    stopped, saved, gold_team_user, live_server, pw_browser, mailoutbox
):
    event, packet, batch = stopped
    if saved:
        Team.objects.filter(team_number=1).update(is_active=True)
        originals = _save_cards(event)
        legacy = _legacy_zip(event)
        legacy_bulk_receipt(event, 2, 1, "synthetic-mail-record")
        Team.objects.filter(team_number=1).update(is_active=False)
    else:
        Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.FROZEN)
        originals = []
        legacy = None
    expected = (
        {
            school: (card.standing.rank, card.standing.total_score, card.scorecard)
            for school, card in current_snapshots(event).items()
        }
        if not saved
        else {r.school_id: (r.rank, r.total_score, r.scorecard) for r in originals}
    )
    assignments = list(event.team_assignments.order_by("pk").values())
    active = list(Team.objects.order_by("pk").values_list("pk", "is_active"))
    service = list(ServiceScore.objects.order_by("pk").values_list("team_id", "service_points"))
    with create_session_context(pw_browser, live_server, gold_team_user) as context:
        context.route(
            "**/*",
            lambda route: route.continue_() if route.request.url.startswith(live_server.url + "/") else route.abort(),
        )
        page = context.new_page()
        page.on("dialog", lambda dialog: dialog.accept("yolo"))
        page.goto(live_server.url + reverse("admin_competition"))
        expect(
            page.get_by_text("Saved school scorecards" if saved else "Current official school scorecards")
        ).to_be_visible()
        expect(page.get_by_text("The roster was not locked.", exact=False)).to_have_count(0)
        expect(page.get_by_text("School 41 (Team 41): No official card")).to_be_visible()
        if saved:
            expect(page.get_by_text("School 1 (Team 1): Rank", exact=False)).to_be_visible()
            mail_notice = "1 scorecard email failed in the last recorded bulk send."
            expect(page.get_by_text(mail_notice)).to_be_visible()
            expect(page.get_by_role("link", name=mail_notice)).to_have_count(0)
            notice = page.get_by_role("link", name="1 approved inject grade has feedback awaiting approval.")
            expect(notice).to_have_attribute("href", reverse("scoring:review_inject_feedback"))
            expect(page.get_by_text("Synthetic unpublished feedback", exact=False)).to_have_count(0)
            draft = InjectScore.objects.get(inject_id="draft")
            InjectScore.objects.filter(pk=draft.pk).update(feedback_approved=True)
            page.get_by_role("button", name="Close Out Event").click()
            refusal = page.get_by_text("The Close Out preview changed.", exact=False)
            expect(refusal).to_be_visible()
            expect(page.get_by_text("Close Out keeps the card set shown below.", exact=False)).to_have_count(0)
            expect(notice).to_have_count(0)
            expect(page.get_by_role("button", name="Close Out Event")).to_be_disabled()
            event.refresh_from_db()
            assert event.is_active and not event.is_finalized
            assert EventArchive.objects.get(event=event).close_out_data is None
            assert InjectScore.objects.filter(pk=draft.pk, feedback_approved=True).exists()
            InjectScore.objects.filter(pk=draft.pk).update(feedback_approved=False)
            other = Event.objects.create(season=event.season, name="Another event", date=date(2030, 1, 2))
            Event.objects.filter(pk=event.pk).update(is_active=False)
            Event.objects.filter(pk=other.pk).update(is_active=True)
            page.get_by_role("button", name="Refresh Close Out Preview").click()
            expect(page.get_by_text("Couldn't preview Close Out.", exact=False)).to_be_visible()
            expect(refusal).to_be_visible()
            expect(page.get_by_role("button", name="Close Out Event")).to_be_disabled()
            Event.objects.filter(pk=other.pk).update(is_active=False)
            Event.objects.filter(pk=event.pk).update(is_active=True)
            page.get_by_role("button", name="Refresh Close Out Preview").click()
            expect(notice).to_be_visible()
            expect(refusal).to_have_count(0)
        else:
            expect(page.get_by_text("School 1 (Team 1): No official card")).to_be_visible()
        page.get_by_role("button", name="Close Out Event").click()
        expect(page.get_by_text(f"archived {len(expected)} school result(s)", exact=False)).to_be_visible()
        page.goto(live_server.url + reverse("registration_event_detail", args=[event.pk]))
        with page.expect_download() as download:
            page.get_by_role("link", name="Download Close Out Archive (ZIP)").click()
        [(close_out_zip,)] = EventArchive.objects.filter(event=event).values_list("close_out_data")
        assert bytes(close_out_zip) == download.value.path().read_bytes()
        with ZipFile(download.value.path()) as archive:
            rows = json.loads(archive.read("final_scores.json"))["final_scores"]
            roster = json.loads(archive.read("event_roster.json"))
            injects = json.loads(archive.read("inject_grades.json"))["inject_grades"]
            inject_csv = list(csv.DictReader(archive.read("inject_grades.csv").decode().splitlines()))
            orange = json.loads(archive.read("orange_checks.json"))["orange_checks"]
            assert not any(
                secret in archive.read(name)
                for name in archive.namelist()
                for secret in (b"Synthetic unpublished feedback", b"Synthetic feedback attached to an unapproved grade")
            )
            assert not any(b"RestrictedOnly" in archive.read(name) for name in archive.namelist())
        if legacy is not None:
            with page.expect_download() as old:
                page.get_by_role("link", name="Download Retained Archive (ZIP)").click()
            assert old.value.path().read_bytes() == bytes(legacy.data)
            kept = EventArchive.objects.get(event=event)
            assert bytes(kept.data) == bytes(legacy.data) and kept.updated_at == legacy.updated_at
    event.refresh_from_db()
    assert event.is_finalized and not event.is_active
    result_rows = list(event.results.all())
    assert {r.school_id: (r.rank, r.total_score, r.scorecard) for r in result_rows} == expected
    if saved:
        assert {r.pk for r in result_rows} == {r.pk for r in originals}
    assert {r.team_number: (r.rank, r.total_score) for r in result_rows} == {
        row["team_number"]: (row["rank"], Decimal(row["total_score"])) for row in rows
    }
    assert {r["school_id"] for r in roster if r["has_card"]} == expected.keys()
    [omitted] = [row for row in roster if row["slot"] == 41]
    assert omitted["school"] == "School 41" and not omitted["active"] and not omitted["has_card"]
    assert omitted["school_id"] not in expected
    assert {
        (row["team_number"], row["inject_id"]): (
            Decimal(row["points_awarded"]),
            row["is_approved"],
            row["approved_feedback"],
        )
        for row in injects
    } == {
        (41, "released"): (12, True, "Synthetic approved feedback for slot 41"),
        (41, "draft"): (8, True, ""),
        (41, "unapproved"): (9, False, ""),
    }
    assert {(row["Team Number"], row["Inject ID"]): row["Approved Feedback"] for row in inject_csv} == {
        ("41", "released"): "Synthetic approved feedback for slot 41",
        ("41", "draft"): "",
        ("41", "unapproved"): "",
    }
    assert [(row["team_number"], Decimal(row["points_awarded"]), row["is_approved"]) for row in orange] == [
        (41, 7, True)
    ]
    assert not InjectScore.objects.exists() and not OrangeTeamScore.objects.exists()
    credited = next(row for row in rows if row["team_number"] == 50)
    assert (credited["raw_service_credit"], credited["sla_credit"]) == (-10, 5)
    assert list(ServiceCorrection.objects.filter(batch=batch).values_list("service_credit", "sla_credit")) == [(-10, 5)]
    evidence = EventScoringEvidence.objects.get(event=event).data
    assert sorted((row["team_id"], Decimal(row["service_points"])) for row in evidence["service_scores"]) == sorted(
        service
    )
    assert any(row["service_name"] == "RestrictedOnly" for row in evidence["service_details"])
    assert list(event.team_assignments.order_by("pk").values()) == assignments
    assert list(Team.objects.order_by("pk").values_list("pk", "is_active")) == active
    assert packet.distributions.count() == 4 and not ServiceScore.objects.exists() and not mailoutbox
    viewer = Client()
    viewer.force_login(User.objects.create_user("not-gold"))
    archive_url = reverse("registration_event_archive", args=[event.pk])
    assert viewer.get(archive_url).status_code == viewer.get(archive_url + "?version=retained").status_code == 403


def _check(client, url, event):
    from registration.services import event_revision

    return client.post(url, {"action": "close_out_check", "event": event.pk, "revision": event_revision(event)}).json()


@pytest.mark.parametrize(
    "failure",
    [
        "stale",
        "missing-preview",
        "bad-card",
        "wrong-component",
        "wrong-category-bounds",
        "conflicting-cohort-min",
        "conflicting-cohort-max",
        "wrong-scaling",
        "wrong-total",
        "shared-neighbor",
        "reversed-neighbors",
        "partial-receipt",
        "archive-only",
        "saved-only",
    ],
)
def test_refusals_do_not_close_or_wipe(stopped, gold_team_user, failure, mailoutbox):
    event, _, _ = stopped
    client = Client()
    client.force_login(gold_team_user)
    action_url = reverse("admin_competition_action")
    preview = _check(client, action_url, event)["preview"]
    assert preview
    archive = None
    if failure == "stale":
        InjectScore.objects.create(
            team=Team.objects.get(team_number=50),
            inject_id="1",
            inject_name="Example",
            points_awarded=11,
            is_approved=True,
        )
    elif failure == "bad-card":
        _save_cards(event)
        event.results.update(scorecard={})
        archive = _legacy_zip(event)
    elif failure == "archive-only":
        archive = _legacy_zip(event)
    elif failure == "saved-only":
        _save_cards(event)
        ServiceScore.objects.all().delete()
        ServiceDetail.objects.all().delete()
    saved_failures = {
        "bad-card": "cannot be read",
        "wrong-component": "cannot be read",
        "wrong-category-bounds": "cannot be read",
        "conflicting-cohort-min": "Saved scorecards disagree on the recorded bounds for Services",
        "conflicting-cohort-max": "Saved scorecards disagree on the recorded bounds for Services",
        "wrong-scaling": "cannot be read",
        "wrong-total": "cannot be read",
        "shared-neighbor": "disagree on the total for Rank 2",
        "reversed-neighbors": "Saved result ranks conflict",
        "partial-receipt": "Finalize recorded 3 school results, but 2 remain",
    }
    if failure in saved_failures and failure != "bad-card":
        if failure in ("shared-neighbor", "partial-receipt"):
            Team.objects.filter(team_number=1).update(is_active=True)
        elif failure == "reversed-neighbors":
            Team.objects.filter(team_number__in=[1, 41]).update(is_active=True)
        _save_cards(event)
        archive = _legacy_zip(event)
        card = event.results.get(rank=1)
        if failure == "wrong-component":
            card.scorecard["stats"]["category_ranks"]["services"]["value"] = {"$d": "900"}
        elif failure == "wrong-category-bounds":
            category = card.scorecard["stats"]["category_ranks"]["services"]
            category["max"] = {"$d": str(Decimal(category["value"]["$d"]) - 1)}
        elif failure in ("conflicting-cohort-min", "conflicting-cohort-max"):
            lower = failure.endswith("-max")
            if lower:
                card = event.results.get(rank=2)
            category = card.scorecard["stats"]["category_ranks"]["services"]
            bound = "max" if lower else "min"
            changed = Decimal(category[bound]["$d"]) + (-1 if lower else 1)
            category[bound] = {"$d": str(changed)}
            assert Decimal(category["min"]["$d"]) <= Decimal(category["value"]["$d"]) <= Decimal(category["max"]["$d"])
        elif failure == "wrong-scaling":
            card.scorecard["scaling"]["orange_raw"] = {"$d": "10"}
            card.scorecard["scaling"]["orange_modifier"] = {"$d": "1"}
        elif failure == "wrong-total":
            card.scorecard["score"]["sla_penalties"] = {"$d": "-4"}
            card.scorecard["stats"]["category_ranks"]["sla"]["value"] = {"$d": "-4"}
        elif failure == "reversed-neighbors":
            # Keep ranks 1 and 4. Their individually plausible neighbors
            # contradict each other across the gap, without sharing a rank.
            rank_three = event.results.get(rank=3).total_score
            rank_four = event.results.get(rank=4).total_score
            altered = (rank_three + rank_four) / 2
            [neighbor] = card.scorecard["stats"]["neighbors"]
            assert neighbor["rank"] == 2
            neighbor["total_score"]["$d"] = str(altered)
            neighbor["gap"]["$d"] = str(altered - card.total_score)
            event.results.filter(rank__in=[2, 3]).delete()
        elif failure in ("shared-neighbor", "partial-receipt"):
            event.results.filter(rank=2).delete()
            if failure == "shared-neighbor":
                [neighbor] = card.scorecard["stats"]["neighbors"]
                altered = Decimal(neighbor["total_score"]["$d"]) - Decimal("0.01")
                neighbor["total_score"]["$d"] = str(altered)
                neighbor["gap"]["$d"] = str(altered - card.total_score)
            else:
                AuditLog.objects.create(
                    action="event_finalized",
                    admin_user="gold",
                    target_entity="event",
                    target_id=event.pk,
                    details={"results": 3},
                )
        card.save(update_fields=["scorecard"])
    before = [
        list(model.objects.order_by("pk").values())
        for model in (
            EventTeamAssignment,
            EventResult,
            ServiceScore,
            ServiceDetail,
            InjectScore,
            OrangeTeamScore,
            QueuedTask,
            CompetitionConfig,
        )
    ]
    if failure in ("archive-only", "saved-only"):
        reply = client.post(action_url, {"action": "cancel_event", "open_event": event.pk, "confirm": "yolo"})
        assert (
            reply.status_code == 400 and (b"retained archive" if archive else b"cannot be cancelled") in reply.content
        )
    else:
        data = {"action": "close_out_event", "event": event.pk, "confirm": "yolo"}
        if failure != "missing-preview":
            data["preview"] = preview
        if failure in saved_failures:
            check = _check(client, action_url, event)
            assert not check["preview"] and saved_failures[failure] in check["problem"]
        reply = client.post(action_url, data)
        done = json.loads(b"".join(reply.streaming_content).splitlines()[-1])
        assert not done["success"]
        expected = "Review the Close Out preview" if failure == "missing-preview" else "preview changed"
        assert saved_failures.get(failure, expected) in done["message"]
    assert before == [
        list(model.objects.order_by("pk").values())
        for model in (
            EventTeamAssignment,
            EventResult,
            ServiceScore,
            ServiceDetail,
            InjectScore,
            OrangeTeamScore,
            QueuedTask,
            CompetitionConfig,
        )
    ]
    event.refresh_from_db()
    assert event.is_active and not event.is_finalized and not mailoutbox
    assert not EventScoringEvidence.objects.exists() and not AuditLog.objects.filter(action="event_closed_out").exists()
    if archive:
        original = bytes(archive.data)
        archive.refresh_from_db()
        assert bytes(archive.data) == original and archive.close_out_data is None
    else:
        assert not EventArchive.objects.exists()


@pytest.mark.parametrize("tied", [False, True], ids=["rank-gap", "tied-partial-cohort"])
def test_valid_saved_subset_keeps_ranks_unranked_card_and_writer_rounding(stopped, gold_team_user, tied):
    event, _, batch = stopped
    Team.objects.filter(team_number__in=[1, 41]).update(is_active=True)
    team = Team.objects.get(team_number=1)
    ScoringTemplate.objects.update(service_max=300, inject_max=401)
    OrangeCheck.objects.create(title="Synthetic category maximum", max_points=100)
    OrangeTeamScore.objects.create(
        team=team, description="Synthetic fractional check", points_awarded=1, is_approved=True
    )
    if tied:
        peer = Team.objects.get(team_number=49)
        ServiceScore.objects.filter(team=peer).update(service_points=100)
        OrangeTeamScore.objects.create(team=peer, description="Synthetic tie", points_awarded=1, is_approved=True)
        batch.portal_baseline_sha256 = portal_digest(batch.service_name)
        batch.save(update_fields=["portal_baseline_sha256"])
    ScoringExclusion.objects.create(team=Team.objects.get(team_number=41))
    missing_rank = 1 if tied else 2
    cards = [card for card in _save_cards(event) if card.rank != missing_rank]
    event.results.filter(rank=missing_rank).delete()
    expected = {card.pk: (card.rank, card.total_score, card.scorecard) for card in cards}
    rounded = next(card for card in cards if card.team_number == 1)
    assert rounded.total_score == Decimal("130.67")
    parts = rounded.scorecard["score"]
    assert sum(Decimal(parts[key]["$d"]) for key in ("service_points", "orange_points", "sla_penalties")) == Decimal(
        "130.68"
    )
    assert {card.rank for card in cards} == ({2, 3, None} if tied else {1, 3, None})
    if tied:
        assert {card.total_score for card in cards if card.rank is not None} == {rounded.total_score}
    excluded = next(card for card in cards if card.rank is None)
    category = excluded.scorecard["stats"]["category_ranks"]["services"]
    assert Decimal(category["value"]["$d"]) > Decimal(category["max"]["$d"])
    client = Client()
    client.force_login(gold_team_user)
    url = reverse("admin_competition_action")
    check = _check(client, url, event)
    assert (preview := check["preview"]), check["problem"]
    reply = client.post(url, {"action": "close_out_event", "event": event.pk, "confirm": "yolo", "preview": preview})
    assert json.loads(b"".join(reply.streaming_content).splitlines()[-1])["success"]
    assert {card.pk: (card.rank, card.total_score, card.scorecard) for card in event.results.all()} == expected
