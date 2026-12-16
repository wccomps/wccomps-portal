import re
from collections.abc import Callable
from decimal import Decimal

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from core.tests.roles import make_user, role_user
from scoring.models import IncidentReport, QuotientMetadataCache, RedTeamIPPool, RedTeamScore

pytestmark = pytest.mark.django_db

RED_TEAM_ONLY = ["scoring:submit_red_score", "scoring:ip_pool_list"]


def _get(user: User, url: str) -> str:
    client = Client()
    client.force_login(user)
    response = client.get(url)
    assert response.status_code == 200
    return response.content.decode()


def _detail(user: User, finding: RedTeamScore) -> str:
    return _get(user, reverse("scoring:view_red_score", args=[finding.pk]))


def _targets(html: str) -> set[str]:
    return set(re.findall(r'(?:href|action)="([^"]+)"', html))


def _current_hrefs(html: str) -> set[str]:
    tags = [tag for tag in re.findall(r"<a\b[^>]*>", html) if 'aria-current="page"' in tag]
    return {m.group(1) for tag in tags if (m := re.search(r'href="([^"]+)"', tag))}


@pytest.fixture
def gold_user(create_user_with_groups: Callable[..., User]) -> User:
    return create_user_with_groups("gold_reviewer", ["WCComps_GoldTeam"])


@pytest.fixture
def finding(red_team_user: User) -> RedTeamScore:
    return RedTeamScore.objects.create(points_per_team=Decimal(10), submitted_by=red_team_user)


def test_affected_boxes_use_only_unambiguous_inventory_labels(red_team_user: User, finding: RedTeamScore) -> None:
    QuotientMetadataCache.objects.create(
        boxes=[
            {"name": "web", "ip": "192.0.2.12"},
            {"name": "web", "ip": "192.0.2.13"},
            {"name": "web", "ip": "192.0.2.12"},
            {"name": "db", "ip": "192.0.2.30"},
            {"name": "db", "ip": "198.51.100.30"},
        ]
    )
    finding.affected_boxes = ["web", "db", "retired-router"]
    finding.save(update_fields=["affected_boxes"])

    row = re.search(r"<dt>Affected Boxes</dt>\s*<dd>\s*(.*?)\s*</dd>", _detail(red_team_user, finding))
    assert row is not None
    assert row[1] == "web, .30 db, retired-router"


def test_a_gold_reviewer_gets_no_link_to_a_red_team_only_page(gold_user: User, finding: RedTeamScore) -> None:
    targets = _targets(_detail(gold_user, finding))
    assert not targets & {reverse(name) for name in RED_TEAM_ONLY}
    assert reverse("scoring:delete_red_score", args=[finding.pk]) not in targets


def test_a_gold_reviewer_goes_back_to_the_review_list(gold_user: User, finding: RedTeamScore) -> None:
    assert reverse("scoring:red_team_findings") in _targets(_detail(gold_user, finding))


def test_the_review_page_marks_scoring_review_and_its_red_team_tab_current(
    gold_user: User, finding: RedTeamScore
) -> None:
    assert _current_hrefs(_detail(gold_user, finding)) == {
        reverse("scoring:review_incidents"),
        reverse("scoring:red_team_findings"),
    }


def test_a_gold_reviewer_can_approve_a_pending_finding_from_its_page(gold_user: User, finding: RedTeamScore) -> None:
    html = _detail(gold_user, finding)
    form = re.search(
        rf'<form[^>]*action="{re.escape(reverse("scoring:bulk_approve_red_scores"))}"[^>]*>(.*?)</form>', html, re.S
    )
    assert form
    assert re.search(rf'name="finding_ids"[^>]*value="{finding.pk}"', form.group(1))

    client = Client()
    client.force_login(gold_user)
    client.post(reverse("scoring:bulk_approve_red_scores"), {"finding_ids": [finding.pk]})
    finding.refresh_from_db()
    assert finding.is_approved


def test_an_approved_finding_has_no_approve_button(gold_user: User, finding: RedTeamScore) -> None:
    finding.approve(gold_user)
    assert reverse("scoring:bulk_approve_red_scores") not in _targets(_detail(gold_user, finding))


def test_red_team_cannot_approve_a_finding(red_team_user: User, finding: RedTeamScore) -> None:
    client = Client()
    client.force_login(red_team_user)
    response = client.post(reverse("scoring:bulk_approve_red_scores"), {"finding_ids": [finding.pk]})
    assert response.status_code == 403
    finding.refresh_from_db()
    assert not finding.is_approved


def test_gold_can_open_a_finding_from_the_list(gold_user: User, finding: RedTeamScore) -> None:
    targets = _targets(_get(gold_user, reverse("scoring:red_team_findings")))
    assert reverse("scoring:view_red_score", args=[finding.pk]) in targets


def test_red_team_list_links_to_red_detail_without_approval_actions(red_team_user: User, finding: RedTeamScore) -> None:
    url = reverse("scoring:red_team_findings")
    html = _get(red_team_user, url)
    targets = _targets(html)
    assert reverse("scoring:view_red_score", args=[finding.pk]) in targets
    assert reverse("scoring:bulk_approve_red_scores") not in targets
    assert _current_hrefs(html) == {url, reverse("scoring:submit_red_score")}


def test_a_red_gold_member_can_reach_both_workflows_from_the_worklist(finding: RedTeamScore) -> None:
    user = make_user("red_and_gold", ["WCComps_RedTeam", "WCComps_GoldTeam"])
    finding.submitted_by = user
    finding.save(update_fields=["submitted_by"])
    worklist = reverse("scoring:red_team_findings")
    detail = reverse("scoring:view_red_score", args=[finding.pk])
    approve = reverse("scoring:bulk_approve_red_scores")
    delete = reverse("scoring:delete_red_score", args=[finding.pk])

    html = _get(user, worklist)
    assert {reverse(name) for name in RED_TEAM_ONLY} <= _targets(html)
    assert {delete, detail, approve} <= _targets(html)
    assert _current_hrefs(html) == {worklist, reverse("scoring:review_incidents")}
    assert {delete, approve, worklist} <= _targets(_get(user, detail))


def test_a_red_team_member_keeps_the_red_team_nav_and_no_approve(red_team_user: User, finding: RedTeamScore) -> None:
    html = _detail(red_team_user, finding)
    targets = _targets(html)
    assert {reverse(name) for name in RED_TEAM_ONLY} <= targets
    assert reverse("scoring:submit_red_score") in targets
    assert reverse("scoring:bulk_approve_red_scores") not in targets
    assert reverse("scoring:red_team_findings") in _current_hrefs(html)


def test_only_the_owner_can_delete_and_only_while_pending(red_team_user: User, finding: RedTeamScore) -> None:
    delete = reverse("scoring:delete_red_score", args=[finding.pk])
    other = role_user("red_team", username="other_red")
    assert delete in _targets(_detail(red_team_user, finding))
    assert delete not in _targets(_detail(other, finding))
    finding.approve(other)
    assert delete not in _targets(_detail(red_team_user, finding))


def test_both_roles_see_the_status_in_the_modules_toolbar(
    gold_user: User, red_team_user: User, finding: RedTeamScore
) -> None:
    for html in (_detail(gold_user, finding), _detail(red_team_user, finding)):
        toolbar = re.search(r'<div class="toolbar">(.*?)</div>', html, re.S)
        assert toolbar and "Pending Review" in toolbar.group(1)


@pytest.mark.parametrize(
    ("source_ip", "pool_ips", "shown"),
    [
        ("10.0.0.5", None, "<code>10.0.0.5</code>"),
        (None, "10.0.0.6\n10.0.0.7", "<code>Pool: Rotation (2 IPs)</code>"),
        (None, None, "<code>No source IP</code>"),
    ],
)
def test_the_finding_page_shows_its_source_ip_or_pool(
    red_team_user: User, finding: RedTeamScore, source_ip: str | None, pool_ips: str | None, shown: str
) -> None:
    finding.source_ip = source_ip
    if pool_ips:
        finding.source_ip_pool = RedTeamIPPool.objects.create(
            name="Rotation", ip_addresses=pool_ips, created_by=red_team_user
        )
    finding.affected_boxes = ["web01", "db01"]
    finding.save()

    html = _detail(red_team_user, finding)

    assert shown in html
    assert "web01, db01" in html


@pytest.mark.parametrize(
    ("boxes", "shown"),
    [(["web01", "db01"], "web01, db01"), (["web01"], "web01"), ([], ""), (None, ""), ("db01", "db01")],
)
def test_affected_boxes_display_as_a_comma_separated_list(boxes: list[str] | str | None, shown: str) -> None:
    assert RedTeamScore(affected_boxes=boxes).affected_boxes_display == shown
    assert IncidentReport(affected_boxes=boxes).affected_boxes_display == shown
