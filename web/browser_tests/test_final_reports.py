import re
from datetime import date, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile

import pytest
from django.template.loader import render_to_string
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect
from registration import final_reports
from registration.models import Event, EventArchive, EventResult, EventTeamAssignment, FinalReport, School, Season
from registration.services import current_snapshots
from scoring.models import (
    InjectScore,
    ScoringTemplate,
    ServiceCorrection,
    ServiceCorrectionBatch,
    ServiceDetail,
    ServiceScore,
)

from core.models import AuditLog
from team.models import Team

from .conftest import create_session_context

pytestmark = pytest.mark.django_db(transaction=True)


def _url(result, action="manage", **kwargs):
    return reverse(
        f"registration_final_report_{action}",
        kwargs={
            "event_id": result.event_id,
            "result_id": result.pk,
            **kwargs,
        },
    )


@pytest.fixture
def results():
    season = Season.objects.create(name="Synthetic Season", year=2030)
    event = Event.objects.create(
        season=season,
        name="Synthetic Invitational",
        event_type="invitational",
        date=date(2030, 1, 1),
    )
    schools = [School.for_name(name) for name in ("North Example", "South Example")]
    event.open()
    ScoringTemplate.objects.create(service_max=100, inject_max=100)
    for number, school in enumerate(schools, 1):
        team = Team.objects.create(team_number=number, team_name=f"Example Team {number}", is_active=True)
        EventTeamAssignment.objects.create(event=event, school=school, team=team)
        points = 100 if number == 1 else 25
        ServiceScore.objects.create(team=team, service_points=points, sla_violations=-5)
        ServiceDetail.objects.create(team=team, service_name="Synthetic-HTTPS", points=points, sla_violations=1)
    original_team = Team.objects.get(team_number=1)
    batch = ServiceCorrectionBatch.objects.create(
        event=event, service_name="Synthetic-HTTPS", ruling="synthetic-credit", service_modifier="1", full_void=False
    )
    ServiceCorrection.objects.create(
        batch=batch, team=original_team, quotient_team_id=7, service_credit=4, sla_credit=5
    )
    InjectScore.objects.create(
        team=original_team,
        inject_id="1",
        inject_name="Synthetic inject",
        points_awarded=8,
        max_points=10,
        feedback="Approved synthetic feedback",
        is_approved=True,
        feedback_approved=True,
    )
    snapshots = current_snapshots(event)
    event.is_finalized = True
    event.save(update_fields=["is_finalized"])
    event.close()
    Team.objects.update(is_active=False)
    results = []
    for school in schools:
        snapshot = snapshots[school.pk]
        snapshot.scorecard["stats"]["insights"] = ["Do not expose peer insight"]
        results.append(
            EventResult.objects.create(
                event=event,
                school=school,
                team_number=snapshot.standing.team.team_number,
                rank=snapshot.standing.rank,
                total_score=snapshot.standing.total_score,
                scorecard=snapshot.scorecard,
            )
        )
    return results


def _grant(html):
    match = re.search(rb'id="private-report-link"[^>]*#([0-9a-f]{32}:[A-Za-z0-9_-]{43})', html)
    assert match is not None
    return match[1].decode()


def _prepare(gold, result):
    assert gold.post(_url(result), {"action": "prepare"}).status_code == 302
    return result.final_reports.get(issued_at__isnull=True)


def _release(gold, result, draft):
    assert gold.post(_url(result), {"action": "release", "report_id": draft.pk}).status_code == 302
    return _grant(gold.get(_url(result)).content)


def test_report_boundaries_and_replacement(results, gold_team_user, blue_team_user, monkeypatch, caplog, settings):
    settings.BASE_URL = "https://public.example.test"
    original, sibling = results
    gold = Client()
    gold.force_login(gold_team_user)
    school = Client()
    endpoint = reverse("registration_final_report_download")
    draft = _prepare(gold, original)
    preview = _url(original, "preview", report_id=draft.pk)
    first_pdf = gold.get(preview).content
    assert first_pdf.startswith(b"%PDF-") and first_pdf == bytes(draft.pdf)
    assert gold.get(_url(sibling, "preview", report_id=draft.pk)).status_code == 404
    assert gold.post(_url(sibling), {"action": "release", "report_id": draft.pk}).status_code == 404
    assert gold.get(_url(original, "preview", report_id=uuid4())).status_code == 404
    assert b"private-report-link" not in gold.get(_url(original)).content
    assert school.get(preview).status_code == 302
    blue = Client()
    blue.force_login(blue_team_user)
    assert blue.get(preview).status_code == 403
    assert blue.post(_url(original), {"action": "prepare"}).status_code == 403
    assert school.post(_url(original), {"action": "prepare"}).status_code == 302
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(gold_team_user)
    assert csrf.post(_url(original), {"action": "release", "report_id": draft.pk}).status_code == 403

    grant = _release(gold, original, draft)
    draft.refresh_from_db()
    assert draft.expires_at - draft.issued_at == timedelta(days=14)
    assert _grant(gold.get(_url(original)).content) == grant
    assert original.final_reports.count() == 1
    for _ in range(2):
        response = school.post(endpoint, {"grant": grant})
        assert response.content == first_pdf
        assert "no-store" in response.headers["Cache-Control"]
        assert response.headers["Referrer-Policy"] == "no-referrer"
    assert school.post(endpoint, {"grant": f"{sibling.pk:032x}:{grant.split(':')[1]}"}).status_code == 404
    assert (settings.BASE_URL + endpoint + "#").encode() in gold.get(_url(original)).content
    assert school.post(endpoint, {"grant": grant, "result_id": sibling.pk}).content == first_pdf
    assert school.get(endpoint).status_code == 200 and grant.encode() not in school.get(endpoint).content
    with monkeypatch.context() as clock:
        clock.setattr(
            final_reports, "timezone", SimpleNamespace(now=lambda: draft.expires_at - timedelta(microseconds=1))
        )
        assert school.post(endpoint, {"grant": grant}).content == first_pdf
        clock.setattr(final_reports.timezone, "now", lambda: draft.expires_at)
        expired = school.post(endpoint, {"grant": grant})
        assert expired.status_code == 404 and "no-store" in expired.headers["Cache-Control"]
        expired_gold = gold.get(_url(original))
        assert expired_gold.status_code == 200 and b"private-report-link" not in expired_gold.content

    # The next event may use the same slot; identify the report from the original event result, not the live roster.
    next_event = Event.objects.create(
        season=original.event.season,
        name="Next Synthetic Event",
        event_type="qualifier",
        date=date(2030, 2, 1),
        is_active=True,
    )
    EventTeamAssignment.objects.create(event=next_event, school=sibling.school, team=Team.objects.get(team_number=1))
    assert school.post(endpoint, {"grant": grant}).content == first_pdf
    replacement = _prepare(gold, original)
    original.scorecard["stats"]["inject_stats"][0]["feedback"] = "Corrected feedback"
    original.save(update_fields=["scorecard"])
    assert gold.post(_url(original), {"action": "release", "report_id": replacement.pk}).status_code == 400
    assert school.post(endpoint, {"grant": grant}).content == first_pdf
    replacement = _prepare(gold, original)
    new_grant = _release(gold, original, replacement)
    assert new_grant != grant
    assert school.post(endpoint, {"grant": grant}).status_code == 404
    assert school.post(endpoint, {"grant": new_grant}).content == bytes(replacement.pdf) != first_pdf
    assert gold.post(_url(original), {"action": "revoke", "report_id": draft.pk}).status_code == 404
    assert gold.post(_url(original), {"action": "revoke", "report_id": replacement.pk}).status_code == 302
    assert school.post(endpoint, {"grant": new_grant}).status_code == 404
    assert original.final_reports.count() == 2
    assert sibling.final_reports.count() == 0
    audit = list(AuditLog.objects.filter(action__startswith="final_report_").values_list("action", "details"))
    assert sorted(a for a, _ in audit) == [
        "final_report_issued",
        "final_report_issued",
        "final_report_revoked",
        "final_report_revoked",
    ]
    for secret in (grant, new_grant):
        assert secret not in str(audit) and secret not in caplog.text


def test_school_report_template_explains_its_correction_without_peer_data(results, gold_team_user):
    original, _ = results
    gold = Client()
    gold.force_login(gold_team_user)
    with patch("scoring.scorecard_pdf.render_to_string", wraps=render_to_string) as rendered:
        _prepare(gold, original)
    template, context = rendered.call_args.args
    html = render_to_string(template, context)
    assert "112.00 points" in html
    assert "Synthetic-HTTPS (synthetic-credit)" in html
    assert "+4 raw service points at a multiplier of 1" in html and "+5 SLA points restored" in html
    assert "Unadjusted service detail" in html
    assert re.search(r"<td>Synthetic-HTTPS</td><td>100(?:\.00)?</td><td>1</td>", html)
    assert re.search(r"<td>Services</td><td>40(?:\.00)?%</td><td>100(?:\.00)?</td><td>1(?:\.0+)?</td>", html)
    assert re.search(r"<td>Synthetic inject</td><td>8(?:\.00)?</td><td>10(?:\.00)?</td>", html)
    assert "Approved synthetic feedback" in html
    assert "Do not expose peer insight" not in html and "South Example" not in html


def test_closed_and_valid_snapshot_required(results, gold_team_user):
    result = results[0]
    gold = Client()
    gold.force_login(gold_team_user)
    result.event.is_finalized = False
    result.event.save(update_fields=["is_finalized"])
    assert gold.post(_url(result), {"action": "prepare"}).status_code == 404
    result.event.is_finalized = True
    result.event.save(update_fields=["is_finalized"])
    result.scorecard = {}
    result.save(update_fields=["scorecard"])
    assert gold.post(_url(result), {"action": "prepare"}).status_code == 400
    assert not FinalReport.objects.exists()


@pytest.mark.parametrize("rename", ["event", "school"])
def test_rename_requires_a_fresh_preview_without_retargeting_the_issued_pdf(results, gold_team_user, rename):
    original, _ = results
    gold = Client()
    gold.force_login(gold_team_user)
    issued = _prepare(gold, original)
    grant = _release(gold, original, issued)
    pending = _prepare(gold, original)
    model = Event if rename == "event" else School
    key = original.event_id if rename == "event" else original.school_id
    model.objects.filter(pk=key).update(name="Renamed synthetic display")
    payload = {"action": "release", "report_id": pending.pk}
    assert gold.post(_url(original), payload).status_code == 400
    endpoint = reverse("registration_final_report_download")
    assert Client().post(endpoint, {"grant": grant}).content == bytes(issued.pdf)
    fresh = _prepare(gold, original)
    assert fresh.pk != pending.pk and bytes(fresh.pdf) != bytes(pending.pdf)
    original.scorecard["score"]["service_points"] = {"$d": "999"}
    original.save(update_fields=["scorecard"])
    assert gold.post(_url(original), {"action": "prepare"}).status_code == 400
    assert gold.post(_url(original), {"action": "release", "report_id": fresh.pk}).status_code == 400
    assert original.final_reports.filter(issued_at__isnull=True).get().pk == fresh.pk
    assert Client().post(endpoint, {"grant": grant}).content == bytes(issued.pdf)


@pytest.mark.browser
def test_gold_approves_preview_and_anonymous_browser_downloads_same_bytes(
    live_server,
    pw_browser,
    gold_team_user,
    results,
    settings,
):
    settings.BASE_URL = live_server.url
    original = results[0]
    requests = []

    def allow_local(route):
        request = route.request
        if not request.url.startswith(live_server.url + "/"):
            route.abort()
            return
        requests.append((request.method, request.url, request.headers.get("referer")))
        route.continue_()

    with create_session_context(pw_browser, live_server, gold_team_user) as context:
        context.route("**/*", allow_local)
        context.grant_permissions(["clipboard-read", "clipboard-write"])
        gold = context.new_page()
        event_url = live_server.url + reverse("registration_event_detail", args=[original.event_id])
        reports = gold.get_by_role("link", name="Final School Reports")
        retained = gold.get_by_role("link", name="Download Retained Archive (ZIP)")
        gold.goto(event_url)
        expect(reports).to_be_visible()
        expect(retained).to_have_count(0)

        old_zip = BytesIO()
        with ZipFile(old_zip, "w") as archive:
            archive.writestr("synthetic.txt", "Retained archive fixture")
        EventArchive.objects.create(event=original.event, data=old_zip.getvalue())
        Event.objects.filter(pk=original.event_id).update(is_finalized=False)
        gold.reload()
        expect(reports).to_have_count(0)
        with gold.expect_download() as old:
            retained.click()
        assert old.value.path().read_bytes() == old_zip.getvalue()

        Event.objects.filter(pk=original.event_id).update(is_finalized=True)
        gold.reload()
        expect(retained).to_be_visible()
        gold.get_by_role("link", name="Final School Reports").click()
        gold.get_by_role("link", name="North Example", exact=False).click()
        gold.get_by_role("button", name="Prepare PDF Preview").click()
        with gold.expect_download() as preview:
            gold.get_by_role("link", name="Download PDF Preview").click()
        preview_pdf = preview.value.path().read_bytes()
        gold.get_by_role("button", name="Approve PDF and Release Link").click()
        gold.get_by_role("button", name="Copy Private Link").click()
        expect(gold.get_by_role("status").filter(has_text="Private link copied")).to_be_visible()
        link = gold.evaluate("navigator.clipboard.readText()")
        assert urlsplit(link).fragment
        gold.reload()
        expect(gold.get_by_label("Private report URL")).to_have_value(link)
        expect(gold.get_by_text("14 days from issue", exact=False)).to_be_visible()
    with create_session_context(pw_browser, live_server, None) as context:
        context.route("**/*", allow_local)
        page = context.new_page()
        page.goto(link)
        expect(
            page.get_by_text("This link expires 14 days after the organizer issues it, unless they revoke it sooner.")
        ).to_be_visible()
        expect(page.get_by_role("button", name="Download Final PDF")).to_be_visible()
        assert not urlsplit(page.url).fragment
        with page.expect_download() as report:
            page.get_by_role("button", name="Download Final PDF").click()
        assert report.value.path().read_bytes() == preview_pdf
        endpoint = reverse("registration_final_report_download")
        form = page.locator("#private-report-download")
        page.goto(live_server.url + endpoint + "#not-a-grant")
        expect(form.locator('[name="grant"]')).to_have_value("not-a-grant")
        with page.expect_response(lambda resp: resp.request.method == "POST" and resp.url.endswith(endpoint)) as failed:
            page.get_by_role("button", name="Download Final PDF").click()
        assert failed.value.status == 404
        expect(page.get_by_role("status")).to_contain_text("Download unavailable")
        gold_client = Client()
        gold_client.force_login(gold_team_user)
        replacement = _prepare(gold_client, original)
        new_grant = _release(gold_client, original, replacement)
        page.goto(live_server.url + endpoint + "#" + new_grant)
        expect(page.get_by_role("status")).to_be_empty()
        with page.expect_download() as replaced:
            page.get_by_role("button", name="Download Final PDF").click()
        assert replaced.value.path().read_bytes() == bytes(replacement.pdf)
        assert report.value.suggested_filename == "final-scorecard.pdf"
        assert sum(method == "GET" and url == live_server.url + endpoint for method, url, _ in requests) == 1
    assert all(
        secret not in (url + (referer or ""))
        for secret in (urlsplit(link).fragment, new_grant)
        for _, url, referer in requests
    )
