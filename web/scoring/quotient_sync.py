import ipaddress
import logging
import re
from collections import Counter
from decimal import Decimal
from typing import TypedDict

import httpx
from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils.crypto import constant_time_compare
from quotient.client import QuotientClient, ServiceCheck, TeamServiceExport
from registration.locks import SCHOOL_LIST_BUSY, try_school_list_read_lock
from registration.models import Event

from core.models import AuditLog, CompetitionConfig
from core.services.competition import run_lock
from team.models import MAX_TEAMS, Team

from .maxes import inject_max_from_titles, service_max_from_export, set_template_max
from .models import QuotientMetadataCache, ScoringTemplate, ServiceCorrectionBatch, ServiceDetail, ServiceScore
from .school_binding import school_binding
from .service_corrections import (
    CorrectionConflictError,
    check_legacy_service_scale,
    check_sync,
    correction_problem,
    guarded_service_sync,
)

logger = logging.getLogger(__name__)
_DNS_RECORD_DOMAIN_RE = re.compile(r"^record\s+([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)\.?(?=[\s:\->]|$)")
_DNS_ANSWER_IPV4_PREFIX_RE = re.compile(
    r"(?:^record\s+\S+\s*(?::|->\s*(?:acceptable answers were:\s*)?)|(?:within|acceptable answers were:)\s*)"
    r"\[(\d{1,3}\.\d{1,3}\.\d{1,3})\.\d{1,3}\b"
)


class ServiceData(TypedDict):
    """Service metadata from Quotient."""

    name: str
    display_name: str


class BoxData(TypedDict):
    """Box metadata from Quotient."""

    name: str
    ip: str
    services: list[ServiceData]


def _sample_team_numbers() -> list[int]:
    return list(
        Team.objects.filter(is_active=True, team_number__gte=1, team_number__lte=MAX_TEAMS)
        .order_by(models.Case(models.When(school_info__isnull=False, then=0), default=1), "team_number")
        .values_list("team_number", flat=True)
    )


def _merge_proxmox_boxes(boxes_data: list[BoxData], previous_boxes: list[BoxData]) -> None:
    """Append team VMs from Proxmox (such as routers/firewalls without scored services) not already in Quotient."""
    from core.proxmox import get_proxmox_client, normalize_ticket_host

    sample_teams = _sample_team_numbers()
    team_number = sample_teams[0] if sample_teams else 1
    known_hosts = {normalize_ticket_host(team_number, box["name"]) or box["name"].lower() for box in boxes_data}
    vms = get_proxmox_client().list_team_vms(team_number)
    if not vms:
        # Proxmox unconfigured, unreachable, or pool empty: keep previously synced unscored boxes
        for cached_box in previous_boxes:
            name = cached_box.get("name", "")
            host = normalize_ticket_host(team_number, name) or name.lower()
            if name and not cached_box.get("services") and not cached_box.get("ip") and host not in known_hosts:
                known_hosts.add(host)
                boxes_data.append({"name": name, "ip": "", "services": []})
        return

    uppercase_names = bool(boxes_data) and all(box["name"].isupper() for box in boxes_data if box["name"])
    for vm in vms:
        if vm.host in known_hosts:
            continue
        known_hosts.add(vm.host)
        box_name = vm.host.upper() if uppercase_names else vm.host
        boxes_data.append({"name": box_name, "ip": "", "services": []})


def _parse_dns_box_ip_template(ip_template: str) -> tuple[str, int] | None:
    octets = ip_template.strip().split(".")
    if len(octets) != 4 or not octets[3].isdigit():
        return None
    last_octet = int(octets[3])
    if not 1 <= last_octet <= 254:
        return None
    prefix = re.sub(r"[_xX]+", "xx", ".".join(octets[:3]) + ".", count=1)
    if prefix.count("xx") != 1 or re.search(r"[_xX]", prefix.replace("xx", "")):
        return None
    try:
        ipaddress.IPv4Address(f"{prefix.replace('xx', '01')}{last_octet}")
    except ValueError:
        return None
    return prefix, last_octet


def _extract_dns_check_network(checks: list[ServiceCheck] | None) -> tuple[str, str]:
    domain = ""
    internal_mask = ""
    for check in checks or ():
        debug = check.debug or ""
        if not domain and (domain_match := _DNS_RECORD_DOMAIN_RE.search(debug)):
            fqdn = domain_match.group(1).lower()
            if _is_host_name(fqdn):
                domain = fqdn.split(".", 1)[1] if fqdn.count(".") >= 2 else fqdn
        if not internal_mask and (ip_match := _DNS_ANSWER_IPV4_PREFIX_RE.search(debug)):
            try:
                ipaddress.IPv4Address(f"{ip_match.group(1)}.1")
                internal_mask = f"{ip_match.group(1)}."
            except ValueError:
                pass
        if domain and internal_mask:
            break
    return domain, internal_mask


def _is_host_name(fqdn: str) -> bool:
    """A host name, not an address, an address or name template (10.100.1xx.44, www.teamxx.ice.land: any label with
    `xx`) or a reverse-lookup name."""
    labels = fqdn.split(".")
    return (
        len(fqdn) <= 253
        and len(labels) >= 2
        and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
        and labels[-1][0].isalpha()
        and labels[-1] != "arpa"
        and "xx" not in fqdn
    )


def _box_hostname_domain(boxes_data: list[BoxData]) -> str:
    """The narrowest domain that covers the most boxes addressed by name (borgar.ice.land and www.corp.ice.land:
    ice.land; web.inv3.example.org and git.inv3.example.org: inv3.example.org), or "" when no box is. Narrowest, so
    the proxy's browser file doesn't send the rest of a shared parent domain through the team ports."""
    covered: Counter[str] = Counter()
    for box in boxes_data:
        host = box["ip"].strip().lower().rstrip(".")
        if _is_host_name(host):
            labels = host.split(".")
            covered.update(".".join(labels[i:]) for i in range(1, len(labels) - 1))
    return max(covered, key=lambda domain: (covered[domain], domain.count(".")), default="")


def _sync_aweful_proxy(client: QuotientClient, boxes_data: list[BoxData]) -> None:
    proxy_url = settings.AWEFUL_PROXY_URL.strip().rstrip("/")
    if not proxy_url:
        return

    payload: dict[str, int | str] = {}
    sample_teams = _sample_team_numbers()
    if sample_teams:
        payload["number_of_teams"] = max(sample_teams)

    for box in boxes_data:
        dns_service = next(
            (
                s["name"]
                for s in box.get("services", [])
                if s.get("name", "").upper() == "DNS" or s.get("display_name", "").upper() == "DNS"
            ),
            None,
        )
        if not dns_service:
            continue
        if "external_mask" not in payload and (parsed := _parse_dns_box_ip_template(box.get("ip", ""))):
            payload["external_mask"], payload["team_dns_server_last_octet"] = parsed
        for sample_team in sample_teams[:3] or [1]:
            checks = client.get_service_checks(sample_team, f"{box['name']}:{dns_service}")
            domain, internal_mask = _extract_dns_check_network(checks)
            if domain and "team_domain_name" not in payload:
                payload["team_domain_name"] = domain
            if internal_mask and "internal_mask" not in payload:
                payload["internal_mask"] = internal_mask
            if "team_domain_name" in payload and "internal_mask" in payload:
                break
        if "external_mask" in payload and "team_domain_name" in payload and "internal_mask" in payload:
            break

    # Without a domain the proxy keeps the last event's and refuses every name in this one
    if "team_domain_name" not in payload and (domain := _box_hostname_domain(boxes_data)):
        payload["team_domain_name"] = domain

    if not payload:
        return

    headers = {"Authorization": f"Bearer {token}"} if (token := settings.AWEFUL_PROXY_TOKEN.strip()) else None
    try:
        response = httpx.post(
            f"{proxy_url}/config",
            json=payload,
            headers=headers,
            timeout=settings.HTTPX_DEFAULT_TIMEOUT,
        )
        response.raise_for_status()
    except httpx.HTTPError as e:
        logger.warning(f"Failed to push config to aweful-proxy at {proxy_url}: {e}")


def sync_quotient_metadata(user: User | None = None) -> Decimal | None:
    """Refresh both kinds of metadata and return the inject maximum published by this sync, if any.

    A failed infrastructure refresh raises ValueError without replacing the last dropdown metadata or preventing
    publication of a fresh inject maximum.
    """
    client = QuotientClient()
    injects = client.get_injects(force_refresh=True)
    maximum = inject_max_from_titles(injects) if injects else None
    if maximum is not None:
        with transaction.atomic():
            if not set_template_max("inject_max", maximum):
                maximum = None
            elif user is not None:
                AuditLog.objects.create(
                    action="inject_max_synced",
                    admin_user=user.username,
                    target_entity="quotient",
                    target_id=0,
                    details={"inject_max": str(maximum)},
                )
    try:
        _sync_infrastructure(client, user)
    except ValueError as e:
        if maximum is not None:
            raise ValueError(f"{e}. Inject maximum set to {maximum}.") from e
        raise
    return maximum


def _sync_infrastructure(client: QuotientClient, user: User | None) -> None:
    # A sync is an explicit fetch; the client's 5-minute cache is for page renders
    infrastructure = client.get_infrastructure(force_refresh=True)

    if not infrastructure:
        raise ValueError("Failed to retrieve infrastructure from Quotient")

    boxes_data: list[BoxData] = []
    services_data: list[ServiceData] = []

    for box in infrastructure.boxes:
        box_services: list[ServiceData] = []

        for service in box.services:
            service_dict: ServiceData = {
                "name": service.name,
                "display_name": service.display_name,
            }
            box_services.append(service_dict)

            if service_dict not in services_data:
                services_data.append(service_dict)

        box_dict: BoxData = {
            "name": box.name,
            "ip": box.ip,
            "services": box_services,
        }
        boxes_data.append(box_dict)

    metadata = QuotientMetadataCache.objects.first() or QuotientMetadataCache()
    _merge_proxmox_boxes(boxes_data, metadata.boxes)
    metadata.boxes = boxes_data
    metadata.services = services_data
    metadata.synced_by = user
    _check_storable(metadata, "Quotient's metadata")
    metadata.save()

    _sync_aweful_proxy(client, boxes_data)


UPTIME_PLACES = Decimal(10) ** -ServiceDetail._meta.get_field("uptime").decimal_places


def _check_storable(row: models.Model, what: str) -> None:
    """ValueError when a value Quotient sent can't be stored (a name too long, points too large, text jsonb
    refuses)."""
    try:
        row.clean_fields(exclude=["team", "synced_by"])
    except ValidationError as e:
        raise ValueError(f"{what} can't be stored: {'; '.join(e.messages)}") from e


class ServiceSyncResult(TypedDict):
    """Number of teams published in a complete import."""

    total: int


def _service_cohort(exports: list[TeamServiceExport], teams: dict[int, Team]) -> Decimal:
    """Validate the export against the currently ranked roster before replacing any part of the snapshot."""
    seen: set[int] = set()
    seen_ids: set[int] = set()
    checked: dict[int, set[str]] = {}
    competing: list[TeamServiceExport] = []
    for row in exports:
        number = row.team_number
        if not number or number in seen:
            raise ValueError(f"Missing or ambiguous team number in Quotient's export: {row.team_name!r}.")
        seen.add(number)
        if row.quotient_team_id is not None:
            if row.quotient_team_id in seen_ids:
                raise ValueError(f"Duplicate Quotient team ID {row.quotient_team_id}.")
            seen_ids.add(row.quotient_team_id)
        team = teams.get(number)
        if team is None:
            continue
        names = {s.service_name for s in row.services}
        if len(names) != len(row.services):
            raise ValueError(f"Duplicate service for team {number}.")
        if (
            row.gross_points != sum(s.service_points for s in row.services)
            or row.total_sla_penalty != sum(s.sla_penalty for s in row.services)
            or row.total_points != row.gross_points - row.total_sla_penalty
        ):
            raise ValueError(f"Quotient's totals do not reconcile for team {number}.")
        if any(s.max_points is None for s in row.services):
            raise ValueError(f"Quotient did not supply max_points for every service for team {number}.")
        if team.is_active and names:
            checked[number] = names
            competing.append(row)

    maximum = service_max_from_export(competing)
    if maximum is None:
        raise ValueError("Quotient supplied no service checks for an active portal team.")
    prior = ServiceScore.objects.filter(team__is_active=True).values_list("team__team_number", flat=True)
    if missing := sorted(set(prior) - checked.keys()):
        raise ValueError(f"Quotient is missing service scores for previously scored active teams: {missing}.")
    details = ServiceDetail.objects.filter(team__is_active=True).values_list("team__team_number", "service_name")
    for number, name in details:
        if number not in checked or name not in checked[number]:
            raise ValueError(f"Quotient is missing the previous service {name!r} for active team {number}.")
    return maximum


def sync_service_scores(user: User | None = None) -> ServiceSyncResult:
    """Publish one complete service snapshot, or raise without advancing any team or the maximum."""
    with run_lock() as locked:
        if not locked:
            raise ValueError("A competition transition or score sync is in progress.")
        event_id = Event.objects.filter(is_active=True).values_list("pk", flat=True).first()
        binding = school_binding(event_id, Team.objects.only("team_number", "is_active", "school_revision"))
        client = QuotientClient()
        export_data = client.get_service_export()
        if export_data is None:
            raise ValueError("Failed to retrieve service scores from Quotient")
        uptimes_data = client.get_uptimes() if export_data else []
        if uptimes_data is None:
            raise ValueError("Failed to retrieve uptimes from Quotient")
        uptimes_by_team = {tu.team_number: tu.uptimes for tu in uptimes_data}

        with guarded_service_sync(event_id):
            if not try_school_list_read_lock():
                raise ValueError(SCHOOL_LIST_BUSY)
            CompetitionConfig.locked()
            if Event.objects.filter(is_active=True).values_list("pk", flat=True).first() != event_id:
                raise ValueError("The active event changed during score sync.")
            teams = {t.team_number: t for t in Team.objects.select_for_update(no_key=True).order_by("pk")}
            if not constant_time_compare(binding, school_binding(event_id, teams.values())):
                raise ValueError("The school roster changed during score sync. Sync again.")
            populated = [row.team_number for row in export_data if row.services and row.team_number in teams]
            unmatched = Event.objects.omitted_slots().filter(team_number__in=populated)
            if numbers := ", ".join(f"{n:02d}" for n in unmatched.values_list("team_number", flat=True)):
                raise ValueError(
                    f"Quotient exported service checks for unassigned team slots: {numbers}. "
                    "Reconcile those checks in Quotient with the event roster, then sync again. "
                    "The previous service scores and maximum were kept."
                )
            template = ScoringTemplate.objects.select_for_update().first()
            if template is None:
                raise ValueError("Open Scoring setup before importing service scores.")
            service_max = _service_cohort(export_data, teams)
            _check_storable(ScoringTemplate(service_max=service_max), "the service maximum")
            check_legacy_service_scale(event_id, template, service_max)
            check_sync(event_id, export_data, uptimes_data)
            total = 0
            for team_export in export_data:
                team = teams.get(team_export.team_number)
                if team is None:
                    continue
                score = ServiceScore(
                    team=team,
                    service_points=Decimal(team_export.gross_points),
                    sla_violations=Decimal(-team_export.total_sla_penalty),
                    synced_by=user,
                )
                team_uptimes = uptimes_by_team.get(team_export.team_number, {})
                details = [
                    ServiceDetail(
                        team=team,
                        service_name=svc.service_name,
                        points=Decimal(svc.service_points),
                        uptime=Decimal(str(team_uptimes.get(svc.service_name, 0))).quantize(UPTIME_PLACES),
                        sla_violations=svc.sla_violations,
                    )
                    for svc in team_export.services
                ]
                for row in (score, *details):
                    _check_storable(row, f"Quotient's scores for team {team.team_number}")
                ServiceDetail.objects.filter(team=team).delete()
                if not details:
                    ServiceScore.objects.filter(team=team).delete()
                    continue
                ServiceScore.objects.update_or_create(
                    team=team,
                    defaults={
                        "service_points": score.service_points,
                        "sla_violations": score.sla_violations,
                        "synced_by": user,
                    },
                )
                ServiceDetail.objects.bulk_create(details)
                total += 1

            template.service_max = service_max
            template.updated_by = None
            template.save(update_fields=["service_max", "updated_by", "updated_at"])
            if problem := correction_problem(event_id, check_sync_conflict=False):
                raise CorrectionConflictError(problem)
            if event_id is not None:
                ServiceCorrectionBatch.objects.filter(
                    event_id=event_id,
                    revoked_at__isnull=True,
                    sync_conflict=True,
                ).update(sync_conflict=False)
            return {"total": total}


def get_box_metadata() -> dict[str, dict[str, object]]:
    """Each box's IP and service names from cached metadata, for the forms' IP auto-fill and service filter."""
    metadata = QuotientMetadataCache.objects.first()
    return _box_metadata(metadata.boxes) if metadata else {}


def _box_metadata(boxes: list[BoxData]) -> dict[str, dict[str, object]]:
    return {
        box["name"]: {"ip": box["ip"], "services": [svc["name"] for svc in box.get("services", [])]} for box in boxes
    }


def get_incident_box_metadata() -> dict[str, dict[str, object]]:
    """The portal has no mapping to Quotient's team Identifier, so only literal addresses can fill an incident."""
    metadata = QuotientMetadataCache.objects.first()
    if not metadata:
        return {}
    boxes = _box_metadata(metadata.boxes)
    addresses: dict[str, str] = {}
    for box in metadata.boxes:
        raw = box["ip"].strip()
        try:
            address = str(ipaddress.ip_address(raw)) if "%" not in raw else ""
        except ValueError:
            address = ""
        name = box["name"]
        if addresses.setdefault(name, address) != address:
            addresses[name] = ""
    for name, box in boxes.items():
        box["ip"] = addresses[name]
    return boxes


def ticket_infrastructure(*, staff: bool = False) -> tuple[list[str], dict[str, str], list[dict[str, str]]]:
    """Box names, box IPs and service choices (keys: value, label, box_ip, box_name, service_name) for filing a
    ticket, from cached metadata. Services are omitted for non-staff while applications are disabled."""
    from core.models import CompetitionConfig

    metadata = QuotientMetadataCache.objects.first()
    boxes = metadata.boxes if metadata else []
    show_services = staff or CompetitionConfig.get_config().applications_enabled
    services = (
        [
            {
                "value": f"{box['name']}:{svc['name']}",
                "label": f"{box['name']}: {svc['display_name']}",
                "box_ip": box["ip"],
                "box_name": box["name"],
                "service_name": svc["name"],
            }
            for box in boxes
            for svc in box.get("services", [])
        ]
        if show_services
        else []
    )
    return (
        sorted(box["name"] for box in boxes),
        {box["name"]: box["ip"] for box in boxes},
        sorted(services, key=lambda s: s["label"]),
    )


def get_box_choices() -> list[tuple[str, str]]:
    """Box dropdown choices from cached metadata; labels lead with the last IP octet to tell boxes apart."""
    metadata = QuotientMetadataCache.objects.first()
    if metadata:
        choices = []
        for box in metadata.boxes:
            ip = box.get("ip", "")
            last_octet = ip.split(".")[-1] if ip else ""
            label = f".{last_octet} {box['name']}" if last_octet else box["name"]
            choices.append((box["name"], label))
        return choices
    return []


def affected_box_labels(boxes: list[str] | str | None) -> str:
    """Use picker labels only when the inventory agrees on a name's label."""
    if not boxes:
        return ""
    labels: dict[str, str] = {}
    for name, label in get_box_choices():
        if labels.setdefault(name, label) != label:
            labels[name] = name
    if isinstance(boxes, str):
        return labels.get(boxes, boxes)
    return ", ".join(labels.get(box, box) for box in boxes)


def get_service_choices() -> list[tuple[str, str]]:
    """Service dropdown choices from cached metadata, ending with 'Other' for unscored services."""
    metadata = QuotientMetadataCache.objects.first()
    raw = [*(s for b in metadata.boxes for s in b.get("services", [])), *metadata.services] if metadata else []
    by_name = {s["name"]: s.get("display_name") or s["name"] for s in raw if s.get("name") and s.get("name") != "Other"}
    return [*by_name.items(), ("Other", "Other")]
