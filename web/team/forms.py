import csv
import io
import random
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from itertools import chain, repeat
from typing import NotRequired, TypedDict, cast

from django import forms
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db.models import Count, Q
from django.http import HttpResponse
from django.utils.formats import date_format
from registration.models import Event, School, Season, normalize_school_name
from registration.services import (
    OPENING_CLEANUP_WARNING,
    ORPHANED_SCORE_ADVICE,
    SchoolListRow,
    add_problem,
    add_to_school_list,
    free_teams,
    held_schools,
    import_problem,
    import_school_list,
    school_list_revision,
)

from core.csv_export import csv_writer, unquote_cell
from core.forms import SchoolInfoEditForm
from core.widgets import DescribedRadioSelect
from team.models import SchoolInfo, Team, default_team_name

SCHOOL_COLUMNS = ("school_name", "contact_email", "secondary_email", "notes")
REQUIRED_SCHOOL_COLUMNS = ("school_name", "contact_email")
EXPORT_COLUMNS = ("team_number", "team_name", *SCHOOL_COLUMNS)


def school_info_csv_response(records: Iterable[SchoolInfo]) -> HttpResponse:
    """Write the school list CSV download that School Info and the SchoolInfo admin export share."""
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="school_info.csv"'
    writer = csv_writer(response)
    writer.writerow(EXPORT_COLUMNS)
    for info in records:
        writer.writerow(
            [
                info.team.team_number,
                info.team.team_name,
                info.school_name,
                info.contact_email,
                info.secondary_email or "",
                info.notes or "",
            ]
        )
    return response


def _infer_header_mapping(fieldnames: list[str]) -> dict[str, str]:
    """Map each header to the column name the parser reads it as.

    A header naming a canonical column in any case or spacing reads as that column, unless a header spelled exactly
    that way or an earlier one already does; it then keeps its own name, which the parser ignores as unknown. Maps
    other email columns (contain 'email'), in order, to whichever of contact_email and secondary_email is still free;
    any beyond those are ignored. Assigns the remaining unmapped column as school_name.
    """
    canonical = set(SCHOOL_COLUMNS)
    normalized = {f: f.strip().lower().replace(" ", "_") for f in fieldnames}
    claimed = canonical & set(fieldnames)

    mapping: dict[str, str] = {}
    unmapped: list[str] = []
    skipped: list[str] = []
    # Email slots no column's normalized name already takes
    email_columns = iter(c for c in ("contact_email", "secondary_email") if c not in normalized.values())
    for raw in fieldnames:
        norm, name = raw.strip().lower(), normalized[raw]
        if name in canonical:
            mapping[raw] = raw if name in claimed else name
            claimed.add(name)
        elif "email" in norm:
            mapping[raw] = next(email_columns, name)
        elif "team" in norm or norm.replace(" ", "").replace("#", "").isdigit():
            # Skip team number columns — teams are assigned randomly
            skipped.append(raw)
        else:
            unmapped.append(raw)

    # Single remaining unmapped column is the school name
    if len(unmapped) == 1 and "school_name" not in mapping.values():
        mapping[unmapped[0]] = "school_name"
    else:
        for raw in unmapped:
            mapping[raw] = normalized[raw]

    # Map skipped columns so the unknown-columns warning lists them
    for raw in skipped:
        mapping[raw] = normalized[raw]

    return mapping


class CSVRowData(TypedDict):
    school_name: str
    contact_email: str
    secondary_email: str
    notes: str


type PreviewRow = tuple[SchoolListRow, int | None]  # assignment and count of other events with an assignment, if any


class CSVParseResult(TypedDict):
    rows: list[CSVRowData]
    errors: list[str]
    warnings: list[str]


class CSVValidationResult(TypedDict):
    teams_to_create: list[PreviewRow]
    errors: list[str]
    warnings: list[str]
    reviewed_roster: NotRequired[str]


class CSVUploadForm(forms.Form):
    csv_file = forms.FileField(
        label="CSV File",
        help_text=(
            "Upload a CSV file with team school information. "
            "Required columns: school_name, contact_email. "
            "Optional: secondary_email, notes. "
            "Column names are auto-detected from headers."
        ),
    )

    def clean_csv_file(self) -> UploadedFile[bytes]:
        csv_file = cast(UploadedFile[bytes], self.cleaned_data["csv_file"])

        if not csv_file.name or not csv_file.name.endswith(".csv"):
            raise ValidationError("File must be a CSV file (.csv)")

        if csv_file.size and csv_file.size > 10 * 1024 * 1024:
            raise ValidationError("File size must be less than 10MB")

        return csv_file


class ImportEventChoiceField(forms.ModelChoiceField[Event]):
    def label_from_instance(self, obj: Event) -> str:
        return f"{obj.name} ({date_format(obj.date)})"


class ImportEventForm(forms.Form):
    """Select an existing event in the active season and the import mode (Replace unless specified)."""

    event = ImportEventChoiceField(
        queryset=Event.objects.none(),
        empty_label="Choose an event",
        help_text="Choose an existing event in the active season. Replacing opens it if it isn't already open.",
        error_messages={
            "required": "Pick the event this school list is for.",
            "invalid_choice": "Choose an existing event in the active season that has not been closed out.",
            "invalid_pk_value": "Choose an existing event in the active season that has not been closed out.",
        },
    )
    mode = forms.ChoiceField(
        required=False,
        initial="replace",
        help_text="Replace for an event's first school list; Add for schools that registered after it.",
        error_messages={"invalid_choice": "Pick Replace or Add."},
    )

    def __init__(self, *args: object, season: Season | None, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        event = cast(ImportEventChoiceField, self.fields["event"])
        if season is None:
            no_season = "No season is active. Set up the season and event on the Seasons page before importing."
            event.error_messages["required"] = event.error_messages["invalid_choice"] = no_season
        else:
            event.queryset = season.events.filter(is_finalized=False).select_related("season")
        open_event = Event.objects.open() or "the open event"
        mode = cast(forms.ChoiceField, self.fields["mode"])
        mode.widget = DescribedRadioSelect(descriptions={key: m.description for key, m in IMPORT_MODES.items()})
        mode.choices = [(key, m.label.format(event=open_event)) for key, m in IMPORT_MODES.items()]

    def clean_mode(self) -> str:
        return cast(str, self.cleaned_data["mode"]) or "replace"


class ImportConfirmForm(forms.Form):
    """The confirm of an import preview: the token its preview was stored under in the session."""

    preview = forms.CharField(max_length=64)


def parse_csv_file(csv_file: UploadedFile[bytes]) -> CSVParseResult:
    """Parse CSV file and validate contents."""
    rows: list[CSVRowData] = []
    errors: list[str] = []
    warnings: list[str] = []
    # The line the next row starts on, which a csv.Error names: a quoted cell can run over several lines
    row_start = 1
    try:
        # utf-8-sig: spreadsheet programs start a UTF-8 CSV with a byte order mark
        content = csv_file.read().decode("utf-8-sig")
        csv_file.seek(0)

        # newline="": the csv module reads line ends itself, so CR alone, LF and CRLF all end a row
        reader = csv.reader(io.StringIO(content, newline=""))
        header = next(reader, [])

        required_headers = set(REQUIRED_SCHOOL_COLUMNS)
        all_headers = set(SCHOOL_COLUMNS)

        if not header:
            errors.append("CSV file is empty or has no headers")
            return {"rows": rows, "errors": errors, "warnings": warnings}

        header_mapping = _infer_header_mapping(header)
        if detected := [f"{raw} as {name}" for raw, name in header_mapping.items() if raw != name]:
            warnings.append("Columns auto-detected: " + ", ".join(detected))
        headers = set(header_mapping.values())

        missing_headers = required_headers - headers
        if missing_headers:
            errors.append(f"Missing required columns: {', '.join(sorted(missing_headers))}")
            return {"rows": rows, "errors": errors, "warnings": warnings}

        unknown_headers = headers - all_headers
        if unknown_headers:
            warnings.append(f"Unknown columns will be ignored: {', '.join(sorted(unknown_headers))}")

        row_start = reader.line_num + 1
        row_num = 1  # The header is row 1; blank records don't count for validation.
        for cells in reader:
            row_start = reader.line_num + 1
            if not cells:
                continue
            row_num += 1
            # As with DictReader, a missing last duplicate cell replaces the earlier value with None.
            raw_row = dict(zip(header, chain(cells, repeat(None)), strict=False))
            row = {header_mapping.get(k, k): v for k, v in raw_row.items()}
            # A row is checked as the school info form checks one school: lengths, emails, no NUL characters.
            # A cell may be the school info export's, so the formula guard's quote comes off first
            form = SchoolInfoEditForm({name: unquote_cell(row.get(name) or "") for name in all_headers})
            if form.is_valid():
                rows.append(
                    {
                        "school_name": form.cleaned_data["school_name"],
                        "contact_email": form.cleaned_data["contact_email"],
                        "secondary_email": form.cleaned_data["secondary_email"],
                        "notes": form.cleaned_data["notes"],
                    }
                )
            else:
                errors += [
                    f"Row {row_num}: {field}: {error}" for field, messages in form.errors.items() for error in messages
                ]

        if not rows and not errors:
            errors.append("CSV file contains no data rows")

    except UnicodeDecodeError:
        errors.append("File encoding error. Please ensure the file is UTF-8 encoded.")
    except csv.Error:
        errors.append(
            f"The file isn't a CSV the import can read (line {row_start}): save it from your spreadsheet as CSV and "
            "upload it again."
        )

    return {"rows": rows, "errors": errors, "warnings": warnings}


def _repeated_schools(rows: list[CSVRowData]) -> list[str]:
    """Schools named by more than one row; schools are matched by normalized name, and hold one team per event."""
    from collections import defaultdict

    by_key: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        by_key[normalize_school_name(row["school_name"])].append(row["school_name"])
    repeated = [" / ".join(names) for names in by_key.values() if len(names) > 1]
    return [f"Each school can appear only once; repeated: {', '.join(repeated)}"] if repeated else []


def _assign(rows: list[CSVRowData], teams: list[Team], event_id: int | None) -> list[PreviewRow]:
    """Give the rows the teams in random order and mark returning schools.

    Other events only: the event being imported (a re-import) doesn't make its schools returning."""
    random.shuffle(teams)
    past = School.objects.filter(name_key__in=[normalize_school_name(r["school_name"]) for r in rows]).annotate(
        past=Count("assignments", filter=~Q(assignments__event_id=event_id) if event_id is not None else Q())
    )
    known = {school.name_key: school.past for school in past if school.past}
    return [
        (SchoolListRow(team.team_number, **row), known.get(normalize_school_name(row["school_name"])))
        for team, row in zip(teams, rows, strict=True)
    ]


def _team_warnings(teams: list[Team], renamed_teams: Iterable[Team]) -> list[str]:
    """The import activates the rows' teams and resets the names of renamed_teams."""
    warnings = []
    if inactive := [t.team_number for t in teams if not t.is_active]:
        warnings.append(f"Activates team(s) {', '.join(map(str, inactive))}.")
    if renamed := [t.team_name for t in renamed_teams if t.team_name != default_team_name(t.team_number)]:
        warnings.append(f"Resets {len(renamed)} team name(s) from the last event ({', '.join(renamed)}).")
    return warnings


def validate_csv_data(rows: list[CSVRowData], event: Event | None = None) -> CSVValidationResult:
    """Assign the lowest N existing team numbers in random order and preview what the import replaces."""
    event_id = event.pk if event is not None else None
    errors = _repeated_schools(rows)
    warnings: list[str] = []

    num_rows = len(rows)
    all_teams = list(Team.objects.order_by("team_number"))
    teams = all_teams[:num_rows]

    if len(teams) < num_rows:
        errors.append(f"The CSV has {num_rows} schools but only {len(teams)} teams exist.")
    if errors:
        return {"teams_to_create": [], "errors": errors, "warnings": warnings}

    existing = SchoolInfo.objects.count()
    if existing:
        warnings.append(f"Replaces the {existing} existing school record(s).")
    warnings.extend(_team_warnings(teams, all_teams))
    if unused := [str(t.team_number) for t in all_teams[num_rows:] if t.is_active]:
        warnings.append(f"Deactivates team(s) {', '.join(unused)}.")

    result: CSVValidationResult = {
        "teams_to_create": _assign(rows, teams, event_id),
        "errors": errors,
        "warnings": warnings,
    }
    if event is not None:
        if replaced := event.team_assignments.count():
            warnings.append(f"Replaces the {replaced} team assignment(s) for {event}.")
        if not event.is_active:
            warnings.append(OPENING_CLEANUP_WARNING)
        result["reviewed_roster"] = school_list_revision(event)
    return result


def validate_csv_additions(rows: list[CSVRowData], event: Event) -> CSVValidationResult:
    """Give the rows' schools free teams, the lowest numbers in random order, at the open event.

    Schools already on the list (or at the event) keep their teams and are skipped, so nobody moves."""
    errors = _repeated_schools(rows)
    warnings: list[str] = []

    keys = [normalize_school_name(row["school_name"]) for row in rows]
    on_list = held_schools(keys, event)
    new_rows = [row for row, key in zip(rows, keys, strict=True) if key not in on_list]
    if skipped := [row["school_name"] for row, key in zip(rows, keys, strict=True) if key in on_list]:
        warnings.append(f"Already on the list, skipped: {', '.join(skipped)}")
    if not new_rows:
        errors.append("Every school in the file is already on the list.")

    free = free_teams(event).order_by("team_number")
    teams = list(free[: len(new_rows)])
    if len(teams) < len(new_rows):
        errors.append(
            f"Adding {len(new_rows)} school(s) needs {len(new_rows)} free team(s), but only {len(teams)} are free. "
            f"{ORPHANED_SCORE_ADVICE}"
        )
    if errors:
        return {"teams_to_create": [], "errors": errors, "warnings": warnings}

    warnings.extend(_team_warnings(teams, teams))
    return {"teams_to_create": _assign(new_rows, teams, event.pk), "errors": errors, "warnings": warnings}


@dataclass(frozen=True)
class ImportMode:
    """One way to import a school list. Its services re-check the event and the teams under the school list lock."""

    label: str
    description: str
    problem: Callable[[Event], str]
    validate: Callable[[list[CSVRowData], Event], CSVValidationResult]
    preview: Callable[[Event, int], str]
    apply: Callable[[Event, list[SchoolListRow], str, str], dict[str, int]]
    result: Callable[[Event, dict[str, int]], list[str]]


IMPORT_MODES = {
    "replace": ImportMode(
        label="Replace the school list",
        description=(
            "Replaces all school information, assigns the lowest N existing team numbers in random order, "
            "activates those teams, deactivates unused teams and opens the event."
        ),
        problem=import_problem,
        validate=validate_csv_data,
        preview=lambda event, count: "",
        apply=lambda event, rows, actor, revision: import_school_list(event, rows, actor, reviewed_roster=revision),
        result=lambda event, counts: [
            "Import completed successfully!",
            f"Created: {counts['created']} school info record(s)",
        ],
    ),
    "add": ImportMode(
        label="Add schools to {event}",
        description=(
            "Keeps the school list and gives the file's new schools the lowest free team numbers, in random order, "
            "activating those teams. "
            "Schools already on the list keep their numbers and are skipped, so it works after packets went out."
        ),
        problem=add_problem,
        validate=validate_csv_additions,
        preview=lambda event, count: (
            f"Adds {count} school(s) to {event}; the {SchoolInfo.objects.count()} school(s) already on the list "
            "keep their team numbers."
        ),
        apply=lambda event, rows, actor, _revision: add_to_school_list(event, rows, actor),
        result=lambda event, counts: [f"Added {counts['created']} school(s) to {event}."],
    ),
}
