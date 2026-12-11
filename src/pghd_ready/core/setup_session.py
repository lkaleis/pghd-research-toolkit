"""Setup session: the screen-independent logic behind ``pghd-ready new-source``.

A session asks one question at a time about a local CSV or Excel (.xlsx) file, or a folder of them, and
renders the answers as an ordinary source configuration (YAML), which stays the single source of truth. A folder
becomes one table per file layout: files whose paths differ only in numbers (e.g. one file per participant) form one table.
Questions fall into three groups:

* file facts, read from the file and shown;
* suggestions, read from a bounded sample of rows; each one needs the analyst's confirmation;
* questions that are always asked, never suggested, such as the timezone.

The session performs no terminal input or output. Sample values are kept in memory for display only and
are never written into the rendered configuration.
"""

from __future__ import annotations

import fnmatch
import math
from difflib import SequenceMatcher
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import pandas as pd
import yaml

from .concepts import PGHD_DOMAINS, Concept, ConceptError, ConceptKind, ConceptRegistry, ValueType
from .config import RESUME_HINT, normalize_header
from .units import is_known_unit
from .source_inspection import MAX_PREVIEW_ROWS, InspectionError, inspect_source

SAMPLE_ROWS = 20
TRIAL_ROWS = 300  # data rows of each file read by a trial run
SHOWN_SAMPLES = 3
HEADER_SEARCH_ROWS = 30  # lines read from the top of a file to find the line with the column names
SOURCE_SUFFIXES = (".csv", ".xlsx")
EXCEL_MISSING = ("Excel support is not installed. Install it in the toolkit's environment with: "
                 "python -m pip install -e '.[excel]'")
_OFFSET_RE = re.compile(r"(?:Z|[+-]\d{2}:?\d{2})$")
_SOURCE_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")
_ID_WORDS = ("participant", "subject", "patient", "user", "person", "pid", "id")
_TIME_WORDS = ("timestamp", "datetime", "date", "time", "recorded")
_TYPE_WORDS = ("type", "variable", "measure", "metric", "parameter", "kind", "category")
_VALUE_WORDS = ("value", "result", "reading", "amount")
TYPE_SAMPLE_FILES = 20  # files read to list the types of a long export
TYPE_MARK = "type="  # an item of a long export: the readings of one type value, e.g. 'type=steps'
NO = "no"
# Candidate timestamp formats, tried against the sample; "ISO8601" is pandas' ISO 8601 parser.
TIMESTAMP_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
    "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M",
    "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "ISO8601",
)
OFFSETS, LOCAL = "offset", "local"
YES_NO = ("yes", "no")
READINGS, PARTICIPANTS = "readings", "participants"
ORIGINS = ("native", "interpolated", "unknown")
SKIP = "skip"
NEW = "new"  # answer to a concept question: define a study concept for this column
VALUE_TYPES = tuple(v.value for v in ValueType)  # numeric, ordinal, categorical
SHOWN_CLOSEST = 3  # existing concepts shown before a study concept is defined
CLOSE_ENOUGH = 0.6  # shared words (share of the name's words) plus name similarity; below this a concept is not shown
# Common ways a unit is written in a header, mapped to the toolkit's UCUM codes (case-insensitive).
# Used only to suggest a unit, which the analyst confirms; never applied to values.
# Deliberately excluded: ambiguous forms such as "m" (metres or minutes) and "hr" (hours or heart rate),
# and codes that are usually labels rather than units, such as "1" or "a".
WRITTEN_UNITS = {
    "mg/dl": "mg/dL", "mmol/l": "mmol/L", "kg": "kg", "g": "g", "lb": "[lb_av]", "lbs": "[lb_av]",
    "[lb_av]": "[lb_av]", "cm": "cm", "in": "[in_i]", "inch": "[in_i]", "inches": "[in_i]", "[in_i]": "[in_i]",
    "kcal": "kcal", "bpm": "/min", "/min": "/min", "beats/min": "/min", "%": "%", "kg/m2": "kg/m2",
    "kg/m^2": "kg/m2", "mmol/mol": "mmol/mol", "met": "{MET}", "mets": "{MET}", "{met}": "{MET}",
    "steps": "{steps}", "{steps}": "{steps}", "u[iu]/ml": "u[IU]/mL", "sec": "s", "min": "min", "hours": "h",
}
# Words too generic to identify a concept on their own (e.g. "Count", "Rate").
GENERIC_WORDS = frozenset({"count", "rate", "level", "value", "total", "score", "data", "reading", "measurement",
                           "number", "amount", "result", "raw"})
_BRACKETED = re.compile(r"[(\[]([^)\]]*)[)\]]")
PATH = "file path"  # participant IDs taken from the file path instead of a column
MAX_PAD_WIDTH = 12


class AnswerError(ValueError):
    """An answer cannot be accepted; the message tells the analyst why, in plain language."""


class SetupError(ValueError):
    """The source cannot be set up with the wizard; the message tells the analyst why, in plain language."""


class HeaderError(SetupError):
    """The columns cannot be read at the chosen header line; another line may work."""


@dataclass(frozen=True)
class Question:
    """One question for the analyst. ``samples`` are for display only and never saved.

    ``id`` names the question within its table; ``key`` is unique in the session (``<table number>/<id>`` when
    a folder has several tables, else the same as ``id``) and is what answers are stored under."""

    id: str
    prompt: str
    help: str
    suggestion: str | None = None
    samples: tuple[str, ...] = ()
    choices: tuple[str, ...] = ()
    optional: bool = False  # the column can be left out: 'skip', or Enter when nothing is suggested
    suggestion_detail: str | None = None  # explains the suggestion, e.g. the suggested concept's description
    key: str = ""
    table: int | None = None  # 1-based table number; None for questions about the whole source
    subject: str = ""  # what a mapping question is about, for display, e.g. "'HR'" or "type 'steps'"

    def __post_init__(self) -> None:
        if not self.key:
            object.__setattr__(self, "key", self.id)


@dataclass
class FileGroup:
    """Files that share a layout (paths that differ only in numbers), with what a bounded sample shows."""

    files: list[str]  # paths relative to the data root, with forward slashes
    columns: list[str] = field(default_factory=list)  # every column found in any of the files, in order
    samples: dict[str, list[str]] = field(default_factory=dict)  # display only; never saved
    coverage: dict[str, int] = field(default_factory=dict)  # number of files that contain each column
    problem: str | None = None  # why the wizard cannot set this file up; it is then left out
    format: str = "csv"  # csv or xlsx
    sheets: list[tuple[str, str]] = field(default_factory=list)  # worksheet names and states, xlsx only
    header_row: int = 1  # the line that looks like the column names (csv); see _find_header
    first_lines: list[str] = field(default_factory=list)  # display only; never saved
    header_problem: str | None = None  # why the columns cannot be read at header_row; the analyst picks another

    @property
    def pattern(self) -> str:
        """The files as one path, or a pattern with * where their numbers differ."""
        if len(self.files) == 1:
            return self.files[0]
        parts = [re.split(r"(\d+)", f) for f in self.files]
        return "".join(p if i % 2 == 0 or len({q[i] for q in parts}) == 1 else "*"
                       for i, p in enumerate(parts[0]))


def _sample_text(cell: dict[str, Any]) -> str:
    """A cell as ingestion will see it as text, e.g. an Excel date and time as 2024-03-01 08:00:00."""
    if cell["type"] == "datetime":
        return str(cell["value"]).replace("T", " ", 1)
    if cell["type"] == "boolean":
        return "TRUE" if cell["value"] else "FALSE"
    return str(cell["value"])


def _find_header(root: Path, rel: str, sheet: str | None = None) -> tuple[int, list[str]]:
    """The line that looks like the column names, and the first lines of the file for display.

    Lines before the header (export notes, a title) are usually narrower than the line after them, so the
    suggestion is the first line at least as wide as the next one. Lines the CSV reader cannot parse at all
    are skipped. In a CSV every field counts towards the width, so an unnamed column does not make the
    header narrower; a worksheet row ends at its last filled cell.
    """
    for first in range(1, HEADER_SEARCH_ROWS + 1):
        try:
            report = inspect_source(root / rel, sheet=sheet, header_row=first, preview_rows=HEADER_SEARCH_ROWS,
                                    scan_rows=HEADER_SEARCH_ROWS)
            break
        except InspectionError:
            continue
    else:
        return 1, []
    rows = [(report["header"]["source_row"], report["header"]["columns"])] if report["header"] else []
    rows += [(r["source_row"], r["cells"]) for r in report["preview"]]
    rows = [(row, cells if sheet is None else
             cells[:max((c["column"] for c in cells if c["value"] not in (None, "")), default=0)])
            for row, cells in rows]
    filled = [i for i, (_, cells) in enumerate(rows) if any(c["value"] not in (None, "") for c in cells)]
    if not filled:
        return first, []
    at = next(i for n, i in enumerate(filled)
              if n + 1 == len(filled) or len(rows[i][1]) >= len(rows[filled[n + 1]][1]))
    shown = [f"{_row_word(sheet)} {row}: "
             + ", ".join(_sample_text(c) if c["value"] is not None else "" for c in cells)[:100]
             for row, cells in rows[max(0, at - 4):at + 2]]
    return rows[at][0], shown


def _row_word(sheet: str | None) -> str:
    return "line" if sheet is None else "row"


def _sheets(root: Path, rel: str) -> list[tuple[str, str]]:
    """Worksheet names and states (visible, hidden) of a workbook."""
    try:
        import openpyxl  # noqa: F401  (optional dependency)
    except ImportError as exc:
        raise SetupError(f"{rel}: {EXCEL_MISSING}") from exc
    try:
        report = inspect_source(root / rel)
    except InspectionError as exc:
        raise SetupError(f"{rel}: {exc}") from exc
    except Exception as exc:  # a damaged or fake workbook: the reader raises many kinds of errors
        raise SetupError(f"{rel}: the workbook could not be opened ({type(exc).__name__}).") from exc
    return [(sheet["name"], sheet["state"]) for sheet in report["sheets"]]


def _read_file(root: Path, rel: str, sample_rows: int, sheet: str | None = None,
               header_row: int = 1) -> tuple[list[str], dict[str, list[str]]]:
    """Columns and sample values of one file; refuses headers the wizard cannot map."""
    try:
        report = inspect_source(root / rel, sheet=sheet, header_row=header_row, preview_rows=sample_rows,
                                scan_rows=sample_rows)
    except InspectionError as exc:
        raise (HeaderError if "header" in str(exc) else SetupError)(f"{rel}: {exc}") from exc
    except Exception as exc:  # a damaged worksheet: the Excel reader raises many kinds of errors
        if sheet is None:
            raise
        raise SetupError(f"{rel}: the worksheet could not be read ({type(exc).__name__}).") from exc
    problems = {i["code"]: i for i in report["issues"]}
    for code, message in (
        ("blank_header", "some columns have no name"),
        ("duplicate_header", "some column names are repeated"),
        ("columns_truncated", "the file has more columns than the wizard can show"),
        ("nontext_header", "some column names are not text"),
    ):
        if code in problems:
            raise HeaderError(f"{rel}: {message} ({', '.join(problems[code].get('coordinates') or [])}).")
    columns = [c["value"] for c in report["header"]["columns"]]
    samples: dict[str, list[str]] = {c: [] for c in columns}
    for record in report["preview"]:
        for cell in record["cells"]:
            if cell["column"] <= len(columns) and cell["value"] not in (None, ""):
                samples[columns[cell["column"] - 1]].append(_sample_text(cell))
    return columns, samples


def _group(root: Path, files: list[str], sample_rows: int,
           read: dict[str, tuple[list[str], dict[str, list[str]]]] | None = None,
           sheet: str | None = None, header_row: int = 1) -> FileGroup:
    """The columns of files that share a layout; ``read`` holds files already read with these settings."""
    group = FileGroup(files, format="xlsx" if sheet else "csv", header_row=header_row)
    first_spelling: dict[str, str] = {}  # columns are matched as ingestion matches them: ignoring spacing and case
    for rel in files:
        columns, samples = (read[rel] if read and rel in read
                            else _read_file(root, rel, sample_rows, sheet=sheet, header_row=header_row))
        for col in columns:
            name = first_spelling.setdefault(normalize_header(col), col)
            if name not in group.coverage:
                group.columns.append(name)
                group.samples[name] = samples[col]
            group.coverage[name] = group.coverage.get(name, 0) + 1
    return group


def _is_pattern(text: str) -> bool:
    return any(ch in text for ch in "*?[")


def follow_up(key: str, part: str) -> str:
    """Id of a follow-up question; the column name stays last so it can never collide, e.g.
    follow_up('scale:LDL', 'evidence') == 'scale_evidence:LDL' and follow_up('timezone', 'evidence') ==
    'timezone_evidence'."""
    kind, sep, col = key.partition(":")
    return f"{kind}_{part}{sep}{col}"


def snake(text: str) -> str:
    """Lower_snake_case form of a file or column name, used for generated identifiers."""
    s = re.sub(r"[^0-9a-z]+", "_", str(text).casefold()).strip("_")
    return s if re.fullmatch(_SOURCE_NAME_RE, s or "") else f"x_{s}".rstrip("_")


def _words(text: str) -> list[str]:
    """Lowercase words of a name without bracketed text, with a plural 's' removed (steps -> step)."""
    words = re.split(r"[^0-9a-z]+", _BRACKETED.sub(" ", str(text)).casefold())
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words if w]


def header_unit(header: str) -> str | None:
    """The unit stated in brackets in a header, as a known UCUM code, e.g. 'Weight (lb)' -> '[lb_av]'."""
    for text in _BRACKETED.findall(header):
        code = WRITTEN_UNITS.get(text.strip().casefold())
        if code and is_known_unit(code):
            return code
    return None


def _has_offset(value: str) -> bool:
    return bool(_OFFSET_RE.search(value.strip()))


def _parse(values: list[str], fmt: str) -> pd.Series:
    """Parse sample values; raises AnswerError for a format that is not valid at all (e.g. '%Q')."""
    utc = any(_has_offset(v) for v in values)
    try:
        return pd.to_datetime(pd.Series(values or ["2000-01-01"], dtype=object), format=fmt, errors="coerce",
                              utc=utc)[:len(values)]
    except (ValueError, TypeError) as exc:
        raise AnswerError(f"'{fmt}' is not a valid date and time format ({exc}).") from exc


def _check_known_unit(unit: str, examples: str) -> None:
    if not is_known_unit(unit):
        code = WRITTEN_UNITS.get(unit.casefold())
        hint = f" Did you mean {code}?" if code and is_known_unit(code) else f" Use a UCUM code such as {examples}."
        raise AnswerError(f"'{unit}' is not a unit the toolkit knows.{hint}")


def _is_number(text: str) -> bool:
    try:
        return math.isfinite(float(text))
    except ValueError:
        return False


def _type_samples(root: Path, files: list[str], sheet: str | None, header_row: int, type_column: str,
                  value_column: str | None) -> dict[str, list[str]]:
    """Each type value in a long export, in order of first appearance, with sample values of its readings.

    Read from the first rows (at most MAX_PREVIEW_ROWS) of the first TYPE_SAMPLE_FILES files only, so rare
    types can be missing. Type values are trimmed, as ingestion trims them before comparing.
    """
    found: dict[str, list[str]] = {}
    for rel in files[:TYPE_SAMPLE_FILES]:
        try:
            report = inspect_source(root / rel, sheet=sheet, header_row=header_row, preview_rows=MAX_PREVIEW_ROWS,
                                    scan_rows=MAX_PREVIEW_ROWS)
        except InspectionError:
            continue  # already read at this line; a later problem shows up at ingestion
        at = {c["normalized_name"]: c["column"] for c in report["header"]["columns"]}
        type_at = at.get(normalize_header(type_column))
        value_at = at.get(normalize_header(value_column)) if value_column else None
        for record in report["preview"]:
            cells = {c["column"]: c for c in record["cells"] if c["value"] not in (None, "")}
            label = _sample_text(cells[type_at]).strip() if type_at in cells else ""
            if not label:
                continue
            values = found.setdefault(label, [])
            if value_at in cells:
                values.append(_sample_text(cells[value_at]))
    return found


def _name_pattern(rel: str) -> str:
    """A path with its numbers blanked out: files with the same pattern usually share a layout."""
    return re.sub(r"\d+", "#", rel)


def _layout(root: Path, files: list[str], sample_rows: int) -> FileGroup:
    """One file as the wizard first sees it: a CSV read at the line that looks like its header, or the
    worksheets of a workbook (nothing more is read until the analyst picks one)."""
    rel = files[0]
    if rel.lower().endswith(".xlsx"):
        return FileGroup(files, format="xlsx", sheets=_sheets(root, rel))
    header_row, first_lines = _find_header(root, rel)
    try:
        group = _group(root, files, sample_rows, header_row=header_row)
    except HeaderError as exc:
        group = FileGroup(files, header_row=header_row, header_problem=str(exc).removeprefix(f"{rel}: "))
    group.first_lines = first_lines
    return group


def _workbooks(files: list[str], read: list[FileGroup]) -> FileGroup:
    """Workbooks that share a layout; only worksheets found in every one of them can be chosen."""
    common = set.intersection(*(set(name for name, _ in g.sheets) for g in read))
    group = FileGroup(files, format="xlsx", sheets=[(n, state) for n, state in read[0].sheets if n in common])
    if not group.sheets:
        group.problem = "the workbooks have no worksheet name in common."
    return group


class SetupSession:
    """Guided creation of a source configuration for a local CSV or Excel file, or a folder of them."""

    def __init__(self, root: Path, concepts: ConceptRegistry, groups: list[FileGroup], folder: bool,
                 name: str, sample_rows: int = SAMPLE_ROWS):
        self.root = root
        self.sample_rows = sample_rows
        self.concepts = concepts
        self.folder = folder
        self.name = name  # file stem or folder name; the suggested source name
        self.answers: dict[str, str] = {}
        self.left_open: list[str] = []  # keys of questions left open, in the order they were left open
        self._to_replay: dict[str, str] = {}  # answers of a resumed draft not yet applied; applied as their questions come up
        self._notes: dict[str, str] = {}  # shown with a question: e.g. why an earlier answer was not used again
        self._asked: dict[str, tuple] = {}  # how each settled question looked (see _looks), by key
        self._expected: dict[str, tuple] = {}  # how a question to replay looked when it was answered
        self.tables = [_Table(self, n, g) for n, g in enumerate(groups, 1)]

    @classmethod
    def start(cls, path: str | Path, concepts: ConceptRegistry, *, sample_rows: int = SAMPLE_ROWS) -> "SetupSession":
        path = Path(path)
        if path.is_dir():
            return cls._start_folder(path, concepts, sample_rows)
        if path.suffix.lower() not in SOURCE_SUFFIXES:
            raise SetupError(f"{path.name}: only CSV and Excel (.xlsx) files can be set up with the wizard for now.")
        try:
            group = _layout(path.parent, [path.name], sample_rows)
        except SetupError as exc:
            raise SetupError(f"{str(exc).rstrip('.')}. Write this configuration by hand, or fix the file first.") from exc
        if group.format == "csv" and not group.header_problem and len(group.columns) < 2:
            raise SetupError(f"{path.name}: the file has only {len(group.columns)} column(s); it needs a participant "
                             "ID and at least one other column.")
        return cls(path.parent, concepts, [group], folder=False, name=path.stem, sample_rows=sample_rows)

    @classmethod
    def resume(cls, path: str | Path, concepts: ConceptRegistry, draft: str | Path, *,
               sample_rows: int = SAMPLE_ROWS) -> "SetupSession":
        """Continue a draft: its answers are applied again, with the same checks, and only the questions left
        open (and those that depend on them) are asked. An answer that no longer fits is asked again."""
        saved = _draft_answers(Path(draft))
        session = cls.start(path, concepts, sample_rows=sample_rows)
        session._to_replay = saved
        session._replay()
        return session

    @classmethod
    def _start_folder(cls, path: Path, concepts: ConceptRegistry, sample_rows: int) -> "SetupSession":
        files = sorted(rel for rel in (p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_file())
                       if Path(rel).suffix.lower() in SOURCE_SUFFIXES
                       and not any(part.startswith((".", "~$")) for part in rel.split("/")))  # ~$: Excel lock files
        if not files:
            raise SetupError(f"{path}: no CSV or Excel (.xlsx) files found in this folder or its subfolders.")
        layouts: dict[tuple[str, int], list[str]] = {}
        groups: dict[str, FileGroup] = {}  # files already read on their own
        unreadable: dict[str, str] = {}
        for rel in files:
            try:
                groups[rel] = _layout(path, [rel], sample_rows)
            except SetupError as exc:
                unreadable[rel] = str(exc).removeprefix(f"{rel}: ")
                layouts[(rel, 0)] = [rel]  # its own table, which can only be left out
                continue
            # one table per path pattern and header line: ingestion reads every file of a table the same way
            layouts.setdefault((_name_pattern(rel), groups[rel].header_row), []).append(rel)
        if not groups:
            raise SetupError(f"{path}: none of the files can be set up by the wizard. "
                             + " ".join(f"{rel}: {why}" for rel, why in unreadable.items()))
        tables = []
        for members in layouts.values():
            first = members[0]
            if first in unreadable:
                tables.append(FileGroup(members, problem=unreadable[first]))
            elif groups[first].format == "xlsx":
                tables.append(_workbooks(members, [groups[rel] for rel in members]))
            elif any(groups[rel].header_problem for rel in members):
                problem = next(f"{rel}: {groups[rel].header_problem}" for rel in members if groups[rel].header_problem)
                tables.append(FileGroup(members, header_row=groups[first].header_row, header_problem=problem,
                                        first_lines=groups[first].first_lines))
            else:
                group = _group(path, members, sample_rows,
                               {rel: (groups[rel].columns, groups[rel].samples) for rel in members},
                               header_row=groups[first].header_row)
                group.first_lines = groups[first].first_lines
                tables.append(group)
        return cls(path, concepts, tables, folder=True, name=path.resolve().name, sample_rows=sample_rows)

    # ----------------------------------------------------------------- questions
    @property
    def question(self) -> Question | None:
        """The next unanswered question, or None when the configuration is complete."""
        for q in self._questions():
            if not self.settled(q.key):
                return q
        return None

    def settled(self, key: str) -> bool:
        """The question is answered or left open."""
        return key in self.answers or key in self.left_open

    def answer(self, value: str) -> None:
        """Answer the current question. An empty answer accepts the suggestion. Raises AnswerError if invalid."""
        q = self._current()
        value = (value or "").strip()
        if q.optional and value.casefold() == SKIP:
            value = ""
        elif q.id.startswith("map_column:") and value.casefold() == NEW:
            value = NEW
        elif not value and q.suggestion is not None:
            value = q.suggestion
        self._accept(q, value)
        self._replay()

    def leave_open(self) -> None:
        """Leave the current question open, to be answered later in a draft. Questions that depend on it are not
        asked until it is answered."""
        q = self._current()
        self.left_open.append(q.key)
        self._asked[q.key] = _looks(q)
        self._replay()

    def answered(self) -> list["Answered"]:
        """Each question answered or left open (value None), in question order."""
        return [Answered(q.key, q.prompt, self.answers.get(q.key), q.table if self.folder else None)
                for q in self._questions() if self.settled(q.key)]

    def go_back(self, key: str) -> None:
        """Ask an earlier question again. Later answers are kept and used again as their questions come up, unless
        the new answer changes how such a question reads (e.g. its wording names the changed column): then it is
        asked again, with the earlier answer shown in its note."""
        keys = [a.key for a in self.answered()]
        if key not in keys:
            raise AnswerError(f"'{key}' is not an earlier question.")
        for k in keys[keys.index(key):]:
            value = self.answers.pop(k, None)  # None: it was left open
            if k in self.left_open:
                self.left_open.remove(k)
            if k == key:
                self._notes[k] = _earlier(value)
            else:
                self._to_replay[k] = value
                self._expected[k] = self._asked.get(k)

    def take_note(self, key: str) -> str | None:
        """The note for this question, if any; given once."""
        return self._notes.pop(key, None)

    def _replay(self) -> None:
        """Apply saved answers (of a resumed draft, or after going back) while the current question has one."""
        while (q := self.question) is not None and q.key in self._to_replay:
            value = self._to_replay.pop(q.key)
            expected = self._expected.pop(q.key, None)
            if expected is not None and expected != _looks(q):
                self._notes[q.key] = f"An earlier change affects this question. {_earlier(value)}"
                return
            if value is None:
                self.left_open.append(q.key)
                self._asked[q.key] = _looks(q)
                continue
            try:
                self._accept(q, value)
            except AnswerError as exc:
                self._notes[q.key] = f"Your earlier answer '{value}' was not accepted: {exc}"
                return

    def _current(self) -> Question:
        q = self.question
        if q is None:
            raise AnswerError("Every question has been answered or left open.")
        return q

    def _accept(self, q: Question, value: str) -> None:
        """Check and store a final answer: an empty answer leaves an optional detail out."""
        if not value and not q.optional:
            raise AnswerError("This question needs an answer.")
        if q.key == "source_name" and not re.fullmatch(_SOURCE_NAME_RE, value):
            raise AnswerError("The name must start with a lowercase letter and use only lowercase letters, digits "
                              "and underscores, e.g. my_study.")
        if q.choices == YES_NO and value not in YES_NO:
            raise AnswerError("Please answer yes or no.")
        if q.table is not None:
            self.tables[q.table - 1].validate(q, value)
        self.answers[q.key] = value
        self._asked[q.key] = _looks(q)

    def _questions(self):
        """All questions in order; later questions depend on earlier answers."""
        yield Question(
            "source_name", "Name for this data source",
            "A short lower_snake_case name, e.g. my_study. It is put in front of every participant ID.",
            suggestion=snake(self.name))
        for table in self.tables:
            yield from table.structure_questions()
            if not table.included or not table.structure_done:
                continue
            if not self.settled("date_shifted"):
                why = ("Shifted dates are not real calendar dates, so weekdays and seasons cannot be analysed."
                       if table.get("table_kind") == READINGS else
                       "This applies to the whole source, e.g. visit or birth dates in this file and dates in "
                       "other files.")
                yield Question(
                    "date_shifted", "Were the dates in this source shifted, e.g. moved by a random number of days to "
                    "protect privacy? (yes/no)", f"{why} A sample cannot reveal this, so nothing is suggested.",
                    choices=YES_NO)
                return
            yield from table.column_questions()

    def included_tables(self) -> list["_Table"]:
        return [t for t in self.tables if t.included]

    # ----------------------------------------------------------------- study concepts
    def study_concepts(self) -> dict[str, Concept]:
        """Study concepts fully defined so far, by ID: built from the answers, so going back and drafts need nothing
        extra."""
        found: dict[str, Concept] = {}
        for table in self.included_tables():
            for item in table._items():
                concept = table._study_concept(item)
                if concept is not None:
                    found[concept.id] = concept
        return found

    @property
    def all_concepts(self) -> ConceptRegistry:
        """The registries the session was started with, plus the study concepts defined so far."""
        return ConceptRegistry({**self.concepts.concepts, **self.study_concepts()})

    def study_registry(self) -> dict[str, Any] | None:
        """The study concept registry to save next to the configuration, or None if no study concept was defined.
        Never written into the shared or condition registries."""
        study = self.study_concepts()
        if not study:
            return None
        concepts: dict[str, Any] = {}
        for c in study.values():
            spec: dict[str, Any] = {"kind": c.kind.value, "value_type": c.value_type.value, "description": c.description}
            if c.canonical_unit is not None:
                spec["canonical_unit"] = c.canonical_unit
            if c.domains:
                spec["domains"] = list(c.domains)
            concepts[c.id] = spec
        return {"concepts": concepts}

    def study_registry_yaml(self) -> str | None:
        registry = self.study_registry()
        if registry is None:
            return None
        header = (f"# Study concept registry for source '{self.answers.get('source_name')}', created with "
                  "`pghd-ready new-source`.\n# Load it with --concepts together with the shared and condition "
                  "registries. Concepts move into a shared registry only through a deliberate change.\n")
        return header + yaml.safe_dump(registry, sort_keys=False, allow_unicode=True)

    # ----------------------------------------------------------------- rendering
    def to_mapping(self) -> dict[str, Any]:
        """The source configuration as a mapping. Contains column names, the type labels of a long export (each
        confirmed by the analyst) and answers only, never other sample values."""
        if self.question is not None:
            raise AnswerError(f"Not finished: '{self.question.prompt}' is still unanswered.")
        if self.left_open:
            prompts = self.open_questions()
            raise AnswerError(f"Not finished: {_count(len(prompts), 'open question')}: "
                              + "; ".join(prompts.values()) + " Save a draft instead.")
        out = _Rendered()
        tables = [t.render(out) for t in self.included_tables()]
        zones = {t.get("timezone") for t in self.included_tables() if t.get("table_kind") == READINGS}
        config: dict[str, Any] = {
            "source": self.answers["source_name"],
            "version": "1.0",
            "temporal": {"output_timezone": None if not zones or zones == {LOCAL} else "UTC",
                         "date_shifted": self.answers["date_shifted"] == "yes"},
        }
        annotations = {k: v for k, v in (("assumptions", out.assumptions), ("flags", out.flags)) if v}
        if annotations:
            config["annotations"] = annotations
        config["tables"] = tables
        return config

    def to_yaml(self) -> str:
        header = ("# Source configuration created with `pghd-ready new-source`.\n"
                  "# Review every value before use; it contains column names, type labels and your answers only.\n")
        return header + yaml.safe_dump(self.to_mapping(), sort_keys=False, allow_unicode=True)

    # ----------------------------------------------------------------- trial run
    def trial_run(self, row_limit: int = TRIAL_ROWS) -> "TrialRun":
        """Ingest the first ``row_limit`` data rows of each file with the finished configuration, in memory only:
        nothing is written. A problem that stops ingestion is reported in the result, not raised."""
        from .config import ConfigError, SourceConfig
        from .ingest import IngestError, ingest_source
        from .report import REASON_TEXT

        mapping = self.to_mapping()
        try:
            result = ingest_source(SourceConfig.from_mapping(mapping), self.root, self.all_concepts,
                                   max_rows=row_limit)
        except (ConfigError, IngestError) as exc:  # explained in plain language by ingestion
            return TrialRun(row_limit, problem=str(exc))
        except Exception as exc:  # unexpected: shown with its kind, and the wizard keeps running
            return TrialRun(row_limit, problem=f"{type(exc).__name__}: {exc}")
        obs, ev, att = result.observations, result.events, result.participant_attributes
        participants = set(obs["participant_id"]) | set(ev["participant_id"]) | set(att["participant_id"])
        rejected: dict[str, int] = {}
        for code, n in result.rejected_records.groupby("reason").size().items():
            text = REASON_TEXT.get(code, code)
            rejected[text] = rejected.get(text, 0) + int(n)
        return TrialRun(row_limit, files=len(result.input_files), readings=len(obs), events=len(ev),
                        participants=len(participants), participant_facts=len(att),
                        rejected=dict(sorted(rejected.items(), key=lambda item: -item[1])))

    # ----------------------------------------------------------------- drafts
    def open_questions(self) -> dict[str, str]:
        """Prompts of the questions left open, and of the current question if the session stops here."""
        prompts = {q.key: q.prompt for q in self._questions() if q.key in self.left_open}
        current = self.question
        if current is not None:
            prompts[current.key] = current.prompt
        return prompts

    def to_draft_mapping(self) -> dict[str, Any]:
        """A draft: the open questions and the answers so far, including those of a resumed draft not yet
        applied again (but not answers set aside by going back). Never sample values."""
        # answers of a resumed draft not yet applied are kept; answers set aside by going back are not, because a
        # draft cannot record whether their questions still read the same: they are asked again on resuming
        not_yet_applied = {k: v for k, v in self._to_replay.items()
                           if k not in self.answers and k not in self._expected and v is not None}
        return {"draft": {"open_questions": self.open_questions(), "answers": {**self.answers, **not_yet_applied}}}

    def to_draft_yaml(self) -> str:
        header = ("# Draft source configuration created with `pghd-ready new-source`. It cannot be ingested yet.\n"
                  f"# {RESUME_HINT}\n"
                  "# A colleague can add an answer under 'answers'. It contains column names, type labels and "
                  "answers only.\n")
        return header + yaml.safe_dump(self.to_draft_mapping(), sort_keys=False, allow_unicode=True)


def _draft_answers(path: Path) -> dict[str, str]:
    """The answers saved in a draft. YAML that a colleague edited by hand may hold numbers or yes/no as
    booleans; an empty answer (null) counts as not answered."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SetupError(f"{path}: the draft could not be read ({exc}).") from exc
    draft = data.get("draft") if isinstance(data, dict) else None
    answers = draft.get("answers") if isinstance(draft, dict) else None
    if not isinstance(answers, dict):
        raise SetupError(f"{path} is not a draft saved by `pghd-ready new-source`; only drafts can be resumed.")
    return {str(key): ("yes" if value else "no") if isinstance(value, bool) else str(value)
            for key, value in answers.items() if value is not None}


def _looks(q: Question) -> tuple:
    """What an answer was given to: a question that reads differently, or shows other sample values (e.g. another
    value column), is asked again after going back. Kept in memory only, never saved."""
    return q.prompt, q.help, q.suggestion, q.samples


def _earlier(value: str | None) -> str:
    if value is None:
        return "Earlier you left this question open."
    return f"Your earlier answer was '{value}'." if value else "Earlier you left this out (pressed Enter)."


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


class Answered(NamedTuple):
    """A question answered (or left open: value None), as listed for going back."""

    key: str
    prompt: str
    value: str | None
    table: int | None  # table number in a folder with several tables, else None


@dataclass
class TrialRun:
    """What a trial run found: counts only, never values."""

    row_limit: int  # at most this many data rows were read from each file
    files: int = 0
    readings: int = 0
    events: int = 0
    participants: int = 0
    participant_facts: int = 0
    rejected: dict[str, int] = field(default_factory=dict)  # plain-language reason -> number of rows
    problem: str | None = None  # why ingestion stopped, if it did

    def text(self) -> str:
        """A short summary for the analyst."""
        if self.problem:
            return f"The trial run stopped: {self.problem}"
        lines = [f"Trial run on the first {self.row_limit} rows of {_count(self.files, 'file')} (nothing was saved; "
                 "later rows are not checked):",
                 f"  {_count(self.readings, 'reading')}, {_count(self.events, 'event')}, "
                 f"{_count(self.participant_facts, 'participant fact')}, from {_count(self.participants, 'participant')}."]
        if not self.rejected:
            lines.append("  No rows were rejected.")
        else:
            total = sum(self.rejected.values())
            lines.append(f"  {_count(total, 'row')} {'was' if total == 1 else 'were'} rejected:")
            lines += [f"    {_count(n, 'row')}: {why}" for why, n in self.rejected.items()]
        return "\n".join(lines)


@dataclass
class _Rendered:
    """Source-wide parts collected while rendering tables."""

    assumptions: dict[str, Any] = field(default_factory=dict)
    flags: dict[str, Any] = field(default_factory=dict)
    stream_ids: set[str] = field(default_factory=set)


class _Table:
    """Questions, checks and rendering for one table: a single file, or files sharing one layout."""

    def __init__(self, session: SetupSession, number: int, group: FileGroup):
        self.s = session
        self.number = number
        self.group = group  # the files, as first read; columns change if another header line is chosen
        self._reads: dict[tuple[str | None, int], FileGroup] = (
            {(None, group.header_row): group} if group.format == "csv" and not group.header_problem else {})
        self._headers: dict[str | None, tuple[int, list[str]]] = {None: (group.header_row, group.first_lines)}
        self.prefix = f"{number}/" if session.folder else ""
        self._long_reads: dict[tuple[str, str | None], dict[str, list[str]]] = {}
        self._closest_cache: dict[tuple, list[Concept]] = {}

    # ---- what the files contain, read with the chosen worksheet and header line
    @property
    def layout(self) -> FileGroup:
        if not self.has("header_row"):
            return self.group
        return self._read(self.get("sheet"), int(self.get("header_row")))

    @property
    def columns(self) -> list[str]:
        return self.layout.columns

    @property
    def _samples(self) -> dict[str, list[str]]:
        return self.layout.samples

    def _read(self, sheet: str | None, header_row: int) -> FileGroup:
        """Raises SetupError if a file cannot be read this way."""
        if (sheet, header_row) not in self._reads:
            self._reads[(sheet, header_row)] = _group(self.s.root, self.group.files, self.s.sample_rows,
                                                      sheet=sheet, header_row=header_row)
        return self._reads[(sheet, header_row)]

    def _header(self) -> tuple[int, list[str]]:
        """Suggested header line and the first lines, for the chosen worksheet."""
        sheet = self.get("sheet")
        if sheet not in self._headers:
            self._headers[sheet] = _find_header(self.s.root, self.group.files[0], sheet)
        return self._headers[sheet]

    @property
    def _row_word(self) -> str:
        return "row" if self.group.format == "xlsx" else "line"

    def _header_problem(self, header_row: int) -> str | None:
        """Why the columns cannot be read at this line, or None."""
        try:
            layout = self._read(self.get("sheet"), header_row)
        except SetupError as exc:
            return str(exc)
        if len(layout.columns) < 2:
            return (f"{self._row_word.capitalize()} {header_row} has only {len(layout.columns)} column name(s); "
                    "a table needs a participant ID and at least one other column.")
        return None

    # ---- answers of this table
    def key(self, qid: str) -> str:
        return self.prefix + qid

    def get(self, qid: str, default: Any = None) -> Any:
        return self.s.answers.get(self.key(qid), default)

    def has(self, qid: str) -> bool:
        return self.key(qid) in self.s.answers

    def is_open(self, qid: str) -> bool:
        return self.key(qid) in self.s.left_open

    def q(self, qid: str, prompt: str, help: str, **kw: Any) -> Question:
        return Question(qid, prompt, help, key=self.key(qid), table=self.number, **kw)

    @property
    def included(self) -> bool:
        return not self.s.folder or self.get("include") == "yes"

    @property
    def structure_done(self) -> bool:
        """Everything before the column questions is answered."""
        if not self.has("table_kind"):
            return False  # the column questions depend on it, even when it is left open
        last = "table_kind" if self.get("table_kind") != READINGS else "timezone"
        if self.get("timezone") not in (None, OFFSETS, LOCAL):
            documented = self.get(follow_up("timezone", "documented"))
            last = follow_up("timezone", {"yes": "evidence", "no": "rationale"}.get(documented, "documented"))
        return self.s.settled(self.key(last))

    @property
    def name(self) -> str:
        return self.get("table_name") if self.s.folder else snake(self.s.name)

    # ---- questions
    def structure_questions(self):
        """Files, participant ID, kind of file and timestamps; nothing after a question left open."""
        for q in self._structure_questions():
            yield q
            if self.is_open(q.id):
                return

    def _structure_questions(self):
        if self.s.folder:
            yield from self._file_questions()
            if not self.included:
                return
        yield from self._read_questions()
        if not self.has("header_row"):
            return
        pid = self._suggest_participant_id()
        choices = tuple(self.columns) + ((PATH,) if self._multi_file() else ())
        yield self.q(
            "participant_id_column", "Which column holds the participant ID?",
            "Every row is linked to a participant through this column"
            + (f", or answer '{PATH}' to take the ID from the file path (one file per participant)."
               if self._multi_file() else "."),
            suggestion=pid, samples=self._shown(pid), choices=choices)
        if self.get("participant_id_column") == PATH:
            regex = self._suggest_regex()
            yield self.q(
                "participant_id_regex", "Which part of the file path is the participant ID?",
                "A regular expression with one group in brackets, e.g. user_(\\d+) for user_007.csv.",
                suggestion=regex, suggestion_detail=self._extractions(regex) if regex else None)
        if self.s.folder:
            yield self.q(
                "participant_id_format", "Pad participant IDs with zeros to a fixed width? Enter the width, or press "
                "Enter to keep them as they are.",
                "For example 3 turns 7 into 007, so the same participant has the same ID in every table.",
                samples=self._shown(self.get("participant_id_column")), optional=True)
        yield self.q(
            "table_kind", "Does this file record readings over time, or facts about each participant?",
            f"Answer '{READINGS}' (e.g. heart rate every minute) or '{PARTICIPANTS}' (one row per participant, "
            "e.g. sex, height). Suggested from whether participant IDs repeat in the sample.",
            suggestion=self._suggest_table_kind(), choices=(READINGS, PARTICIPANTS))
        yield from self._time_questions()

    def _read_questions(self):
        """Worksheet (Excel only, never suggested) and the line with the column names."""
        if self.group.format == "xlsx":
            listed = ", ".join(name if state == "visible" else f"{name} ({state})" for name, state in self.group.sheets)
            yield self.q("sheet", "Which worksheet holds the data?",
                         f"Worksheets: {listed}. Type the name exactly; the wizard never picks one for you.",
                         choices=tuple(name for name, _ in self.group.sheets))
            if not self.has("sheet"):
                return
        header_row, first_lines = self._header()
        word = self._row_word
        problem = self._header_problem(header_row)
        why = (f"{word.capitalize()} {header_row} looks like the header but cannot be used: {problem} "
               if problem else f"The suggestion is the first {word} as wide as the {word} after it. ")
        yield self.q(
            "header_row", f"Which {word} holds the column names?",
            f"Earlier {word}s, such as export notes or a title, are skipped. {why}"
            + ("\n" + "\n".join(first_lines) if problem and first_lines else ""),
            suggestion=None if problem else str(header_row),
            suggestion_detail=None if problem else "\n".join(first_lines) or None)

    def _file_questions(self):
        g = self.group
        if g.problem:
            yield self.q("include", f"{g.files[0]} cannot be set up by the wizard: {g.problem} It will be left out; "
                         "you can add it to the configuration by hand later. (press Enter)",
                         "Files the wizard cannot read safely are never guessed at.", suggestion="no", choices=("no",))
            return
        if g.format == "xlsx":
            contents = "Worksheets: " + ", ".join(name for name, _ in g.sheets)
        elif g.header_problem:
            contents = f"The column names could not be read at line {g.header_row}; you can choose another line"
        else:
            contents = "Columns: " + ", ".join(g.columns[:8]) + (", ..." if len(g.columns) > 8 else "")
        named_alike = [t for t in self.s.tables if t is not self and not t.group.problem
                       and _name_pattern(t.group.files[0]) == _name_pattern(g.files[0])]
        if g.format == "csv" and named_alike:
            contents += (f". These files have their column names on line {g.header_row}; files named like them "
                         "with the column names on another line are a separate table, because all files of a "
                         "table are read from the same line")
        yield self.q(
            "include", f"Found {len(g.files)} file(s) like '{g.pattern}'. Set them up as one table? (yes/no)",
            f"{contents}. Example files: {', '.join(g.files[:3])}.",
            suggestion="yes", choices=YES_NO)
        if self.get("include") != "yes":
            return
        yield self.q("table_name", "Name for this table",
                     "A short lower_snake_case name, e.g. device_export. It appears in reports.",
                     suggestion=self._suggest_table_name())
        yield self.q("files", "Which files belong to this table?",
                     "A path inside the folder, or a pattern with * for parts that differ, e.g. "
                     "device/user_*/user_*.csv.", suggestion=g.pattern)
        others = [f for f in self._matched_files() if f not in g.files]
        yield self.q("exclude", "Which files matching the pattern should be left out? Enter paths or patterns "
                     "separated by commas, or press Enter for none.",
                     "Suggested when the pattern also matches files with a different layout.",
                     suggestion=", ".join(others) if others else None, optional=True)

    def _time_questions(self):
        """Timestamp column, format and timezone; only for files that record readings over time."""
        if self.get("table_kind") != READINGS:
            return
        ts_choices = tuple(c for c in self.columns if c != self.get("participant_id_column"))
        ts = self._suggest_timestamp_column(ts_choices)
        yield self.q(
            "timestamp_column", "Which column holds the date and time of each reading?",
            "Readings are placed in time using this column.",
            suggestion=ts, samples=self._shown(ts), choices=ts_choices)
        ts_col = self.get("timestamp_column")
        yield self.q(
            "timestamp_format", f"How are the dates and times in '{ts_col}' written?",
            "Use Python date codes (e.g. %Y-%m-%d %H:%M:%S) or ISO8601. Rows that do not match are rejected "
            "at ingestion.", suggestion=self._suggest_format(ts_col), samples=self._shown(ts_col),
            choices=TIMESTAMP_FORMATS)
        yield self.q(
            "timezone", "Which timezone are these times in?",
            f"Answer '{OFFSETS}' if every time carries its own UTC offset (e.g. +01:00 or Z), a timezone name "
            f"such as Europe/Berlin, or '{LOCAL}' to keep them as local clock time without a timezone. "
            "A sample cannot reveal this, so nothing is suggested.", samples=self._shown(ts_col))
        if self.get("timezone") not in (None, OFFSETS, LOCAL):
            yield from self._basis_questions(
                "timezone", f"the timezone {self.get('timezone')}", "data dictionary, section 'Timestamps'",
                "all participants were recruited at one site in Berlin")

    def column_questions(self):
        """For a long export, its type and value columns; then concept, unit and always-asked details for every
        remaining column, or every type value."""
        if self._kind() is ConceptKind.OBSERVATION:
            yield from self._long_questions()
            if not self.has("long_value_column") and self.get("long_type_column") != NO:
                return
        concepts = self.s.all_concepts
        for col in self._items():
            suggested = self._suggest_concept(self._name(col))
            verb = "measure" if self._kind() is ConceptKind.OBSERVATION else "describe"
            yield self.q(
                f"map_column:{col}", f"Which concept does {self._called(col)} {verb}?",
                f"Enter a concept ID, '{SKIP}' to leave it out, or '{NEW}' to define a study concept for this study"
                + (" (Enter also leaves it out when nothing is suggested). " + self._closest_text(col)
                   if suggested is None else "."),
                suggestion=suggested, samples=self._shown(col), choices=self._kind_concepts(col),
                optional=True, subject=self._called(col).removeprefix("column "),
                suggestion_detail=concepts.get(suggested).description if suggested else None)
            if self.get(f"map_column:{col}") == NEW:
                yield from self._study_questions(col)
            concept = self._concept(col)
            if concept and concepts.get(concept).canonical_unit is not None:
                stored = concepts.get(concept).canonical_unit
                stated = self._suggest_unit(self._name(col), concept)
                unit = stated or (stored if concept in self.s.study_concepts() else None)
                yield self.q(
                    f"unit:{col}", f"Which unit is {self._called(col)} recorded in?",
                    f"Use a UCUM unit code, e.g. mg/dL, /min or kg. {concept} is stored in {stored}; "
                    "other units are converted when a conversion is defined.",
                    suggestion=unit, samples=self._shown(col),
                    suggestion_detail=(f"stated in the {'type' if self._type_of(col) else 'column'} name" if stated
                                       else "the unit you gave the study concept" if unit else None))
                if self.has(f"unit:{col}"):
                    yield from self._detail_questions(col, self.get(f"unit:{col}"))
            elif concept:
                yield from self._detail_questions(col, None)

    def _study_key(self, item: str, part: str) -> str:
        """Id of a question defining the study concept for a column or type, e.g. map_column_study_id:HR."""
        return follow_up(f"map_column:{item}", f"study_{part}")

    def _value_types(self) -> tuple[str, ...]:
        """Value types a study concept can have here: ingestion does not yet support categorical readings."""
        if self._kind() is ConceptKind.OBSERVATION:
            return tuple(v for v in VALUE_TYPES if v != ValueType.CATEGORICAL.value)
        return VALUE_TYPES

    def _study_questions(self, col: str):
        """Define a study concept for a column no existing concept fits; its kind follows the kind of file."""
        part = lambda name: self._study_key(col, name)  # noqa: E731
        yield self.q(
            part("id"), f"Short name (ID) for the new study concept for {self._called(col)}?",
            "lower_snake_case, e.g. breathing_rate. Use an existing concept instead if one fits. "
            + self._closest_text(col), suggestion=snake(self._name(col)))
        concept_id = self.get(part("id"))
        if concept_id is None:
            return
        yield self.q(part("description"), f"Describe {concept_id} in one sentence.",
                     "Say what is measured or recorded and how, e.g. 'Breaths per minute, from the wrist sensor'. "
                     "It is saved in the study concept registry.")
        if not self.has(part("description")):
            return
        types = self._value_types()
        readings = self._kind() is ConceptKind.OBSERVATION
        yield self.q(
            part("value_type"), f"What kind of values does {concept_id} have? ({'/'.join(types)})",
            "numeric: amounts with a unit; ordinal: ordered codes such as 1 to 5"
            + ("; categorical: labels such as left/right. " if not readings else
               ". Labels such as left/right (categorical) are not supported for readings yet. ")
            + f"{concept_id} is "
            + ("a measurement over time, as this file records readings." if readings
               else "a fact about each participant, as this file holds participant facts."),
            suggestion=self._suggest_value_type(col), samples=self._shown(col), choices=types)
        value_type = self.get(part("value_type"))
        if value_type is None:
            return
        if value_type == ValueType.NUMERIC.value:  # ordinal and categorical concepts take no unit
            yield self.q(
                part("unit"), f"Which unit should {concept_id} be stored in?",
                "A UCUM unit code the toolkit knows, e.g. /min, kg, h, % or 1 for a plain number.",
                suggestion=header_unit(self._name(col)), samples=self._shown(col))
            if not self.has(part("unit")):
                return
        yield self.q(
            part("domains"), f"Which PGHD domains does {concept_id} belong to? Enter any of "
            f"{', '.join(PGHD_DOMAINS)}, separated by commas, or press Enter for none.",
            "Descriptive only: used to count records per domain in reports.", optional=True)

    def _build_study_concept(self, item: str, domains: str) -> Concept:
        """The study concept from its answers; raises ConceptError or ValueError if they do not make one."""
        part = lambda name: self.get(self._study_key(item, name))  # noqa: E731
        return Concept(id=part("id"), kind=self._kind(), value_type=ValueType(part("value_type")),
                       description=part("description"), canonical_unit=part("unit") or None,
                       domains=tuple(d.strip() for d in domains.split(",") if d.strip()))

    def _study_concept(self, item: str) -> Concept | None:
        """The study concept fully defined for this column or type, if any."""
        if self.get(f"map_column:{item}") != NEW or not self.has(self._study_key(item, "domains")):
            return None
        try:
            return self._build_study_concept(item, self.get(self._study_key(item, "domains")))
        except (ConceptError, ValueError):
            return None  # checked when answered; an inconsistent hand-edited draft is asked again

    def _concept(self, item: str) -> str | None:
        """The concept a column or type is mapped to: an existing one, or its study concept once defined."""
        answer = self.get(f"map_column:{item}")
        if answer != NEW:
            return answer
        concept = self._study_concept(item)
        return concept.id if concept else None

    def _closest(self, item: str) -> list[Concept]:
        """Concepts of this file's kind (study concepts included) whose ID or description is like the column or
        type name; unrelated ones are left out."""
        own = self._study_concept(item)
        pool = [c for c in self.s.all_concepts.concepts.values()
                if c.kind is self._kind() and (own is None or c.id != own.id)]
        key = (item, self._kind(), tuple(sorted(c.id for c in pool)))
        if key not in self._closest_cache:
            self._closest_cache[key] = self._rank_closest(item, pool)
        return self._closest_cache[key]

    def _rank_closest(self, item: str, pool: list[Concept]) -> list[Concept]:
        name = self._name(item)
        words = set(_words(name)) - GENERIC_WORDS or set(_words(name))

        def score(c: Concept) -> float:
            shared = words & set(_words(c.id.replace("_", " ") + " " + c.description))
            return len(shared) / max(len(words), 1) + SequenceMatcher(None, snake(name), c.id).ratio()

        close = [c for c in pool if score(c) >= CLOSE_ENOUGH]
        return sorted(close, key=lambda c: (-score(c), c.id))[:SHOWN_CLOSEST]

    def _closest_text(self, item: str) -> str:
        closest = self._closest(item)
        if not closest:
            return "No existing concept looks close."
        return "Closest existing concepts: " + "; ".join(f"{c.id} ({c.description})" for c in closest) + "."

    def _suggest_value_type(self, item: str) -> str | None:
        """numeric if every sample value is a number; categorical (participant facts only) if none is."""
        samples = (self._samples.get(item, []) if self._type_of(item) is None
                   else self._type_samples().get(self._type_of(item), []))
        numbers = sum(_is_number(v) for v in samples)
        if samples and numbers == len(samples):
            return ValueType.NUMERIC.value
        if samples and numbers == 0 and ValueType.CATEGORICAL.value in self._value_types():
            return ValueType.CATEGORICAL.value
        return None

    def _long_questions(self):
        """Is this a long export (one column says what each reading is)? Then which column holds the values."""
        pid, ts = self.get("participant_id_column"), self.get("timestamp_column")
        candidates = tuple(c for c in self.columns if c not in (pid, ts))
        suggested = self._suggest_type_column(candidates)
        yield self.q(
            "long_type_column", "Does one column say what each reading is, as in a long export (e.g. a column "
            "'type' with heart_rate, steps)? Enter that column, or 'no'.",
            "In a long export every reading has its own row: one column names the kind of reading and another "
            "holds the value. Suggested from the column names and repeated values in the sample.",
            suggestion=suggested, samples=self._shown(suggested) if suggested != NO else (),
            choices=candidates + ((NO,) if NO not in candidates else ()))
        type_col = self.get("long_type_column")
        if type_col in (None, NO):
            return
        values = tuple(c for c in candidates if c != type_col)
        value_col = self._suggest_value_column(values)
        yield self.q(
            "long_value_column", "Which column holds the values?",
            f"Types found: {', '.join(self._type_samples())}. This list comes from a sample (the first "
            f"{MAX_PREVIEW_ROWS} rows of each file, in at most {TYPE_SAMPLE_FILES} files): rare types may be "
            "missing. Ingestion records any type you do not map in its list of unselected values, so nothing is "
            "lost silently.", suggestion=value_col, samples=self._shown(value_col), choices=values)

    def _long(self) -> bool:
        return self.get("long_type_column") not in (None, NO)

    def _type_samples(self, type_column: str | None = None) -> dict[str, list[str]]:
        key = ((type_column, None) if type_column
               else (self.get("long_type_column"), self.get("long_value_column")))
        if key not in self._long_reads:
            files = self._kept_files() if self.has("files") else self.group.files
            self._long_reads[key] = _type_samples(self.s.root, files, self.get("sheet"),
                                                  int(self.get("header_row")), *key)
        return self._long_reads[key]

    def _items(self) -> list[str]:
        """What is mapped to concepts: the remaining columns, or in a long export each type value."""
        if self._long():
            return [TYPE_MARK + value for value in self._type_samples()]
        return self._value_columns()

    def _type_of(self, item: str) -> str | None:
        """The type value of a long-export item, or None for a column."""
        return item[len(TYPE_MARK):] if self._long() and item.startswith(TYPE_MARK) else None

    def _name(self, item: str) -> str:
        """The text suggestions are read from: the column name, or the type value."""
        value = self._type_of(item)
        return item if value is None else value

    def _called(self, item: str) -> str:
        value = self._type_of(item)
        return f"column '{item}'" if value is None else f"type '{value}'"

    def _suggest_type_column(self, candidates: tuple[str, ...]) -> str:
        """A column named like 'type' whose sample values repeat, if another column is named like 'value'."""
        for col in candidates:
            samples = self._samples.get(col, [])
            if (set(_words(col)) & set(_TYPE_WORDS) and len(set(samples)) < len(samples)
                    and self._suggest_column(_VALUE_WORDS, tuple(c for c in candidates if c != col))):
                return col
        return NO

    def _suggest_value_column(self, values: tuple[str, ...]) -> str | None:
        return self._suggest_column(_VALUE_WORDS, values) or (values[0] if len(values) == 1 else None)

    def _detail_questions(self, col: str, unit: str | None):
        """Always-asked details of one mapped column; nothing here is ever suggested.

        Scale and sampling origin apply to readings only; the configuration has no such fields for attributes."""
        readings = self._kind() is ConceptKind.OBSERVATION
        if unit is not None and readings:
            yield self.q(
                f"scale:{col}", f"Are the values of {self._called(col)} scaled? Enter the factor that turns them "
                f"into {unit}, "
                "or press Enter if they are not scaled.",
                "For example 0.1 for a column 'Activity x10' that stores MET multiplied by 10.",
                samples=self._shown(col), optional=True)
            if self.get(f"scale:{col}"):
                yield from self._basis_questions(
                    f"scale:{col}", f"the scale factor {self.get(f'scale:{col}')}",
                    "data dictionary, column 'Activity x10'", "the column name says x10")
        yield self.q(
            f"error_codes:{col}", f"Does the source document error codes for {self._called(col)}? Enter them "
            "separated by "
            "commas, or press Enter if there are none.",
            "For example 999 if the data dictionary says 999 means 'calculation error'. Such values are flagged "
            "and left empty; the original stays in raw_value.", samples=self._shown(col), optional=True)
        if self.get(f"error_codes:{col}"):
            yield self.q(follow_up(f"error_codes:{col}", "evidence"), "Where are these error codes documented?",
                         "Error codes are only applied when documented, e.g. data dictionary, section 'LDL'.")
        if readings:
            yield from self._origin_questions(col)
        if self._type_of(col) is not None:
            return  # a type value is not a column: whether every file has it is not asked
        found = self.layout.coverage.get(col, 0)
        yield self.q(
            f"required:{col}", f"Must every file contain the column '{col}'? (yes/no)",
            "Answer yes to stop ingestion when a file lacks it, no to continue without it."
            + (f" It was found in {found} of {len(self.group.files)} files." if len(self.group.files) > 1 else ""),
            choices=YES_NO)

    def _origin_questions(self, col: str):
        yield self.q(
            f"sampling_origin:{col}", f"Were the readings of {self._called(col)} recorded as measured (native), "
            "filled in between "
            "real readings (interpolated), or is this unknown?",
            "Answer native, interpolated or unknown. Unknown is recorded honestly as unknown.", choices=ORIGINS)
        if self.get(f"sampling_origin:{col}") in ("native", "interpolated"):
            yield from self._basis_questions(
                f"sampling_origin:{col}", f"that the readings are {self.get(f'sampling_origin:{col}')}",
                "device manual, section 'Export'", "the device exports each reading as it is taken")

    def _basis_questions(self, key: str, what: str, evidence_example: str, rationale_example: str):
        """Is <what> documented? Then where (documented), or why it is assumed (assumption)."""
        documented = follow_up(key, "documented")
        yield self.q(
            documented, f"Is {what} documented by the data provider? (yes/no)",
            "Answer yes if a data dictionary, paper or the provider states it; no if it is your assumption.",
            choices=YES_NO)
        if self.get(documented) == "yes":
            yield self.q(follow_up(key, "evidence"), f"Where is {what} documented?", f"For example: {evidence_example}.")
        elif self.get(documented) == "no":
            yield self.q(follow_up(key, "rationale"), f"Why do you assume {what}?", f"For example: {rationale_example}.")

    # ---- checks
    def validate(self, q: Question, value: str) -> None:
        qid = q.id
        if qid == "include" and value not in q.choices:
            raise AnswerError(f"{self.group.files[0]} cannot be set up by the wizard; answer no.")
        readable = [t for t in self.s.tables if not t.group.problem]
        if qid == "include" and value == "no" and self is readable[-1]:
            if not any(t.included or t.is_open("include") for t in readable[:-1]):
                raise AnswerError("Set up at least one table; otherwise there is nothing to ingest.")
        if qid == "table_name":
            if not re.fullmatch(_SOURCE_NAME_RE, value):
                raise AnswerError("The name must start with a lowercase letter and use only lowercase letters, "
                                  "digits and underscores, e.g. device_export.")
            if any(t.included and t is not self and t.has("table_name") and t.name == value for t in self.s.tables):
                raise AnswerError(f"A table is already called '{value}'.")
        if qid == "files":
            self._validate_files(value)
        if qid == "sheet" and value not in q.choices:
            raise AnswerError(f"'{value}' is not one of the worksheets: {', '.join(q.choices)}.")
        if qid == "header_row":
            self._validate_header_row(value)
        if qid == "exclude" and value and not all(p.strip() for p in value.split(",")):
            raise AnswerError("Separate the paths or patterns with commas, without empty entries.")
        if qid == "exclude":
            kept = self._kept_files([p.strip() for p in value.split(",") if p.strip()])
            if not kept:
                raise AnswerError("That would leave no files in this table; leave the table out instead.")
            foreign = [f for f in kept if f not in self.group.files]
            if foreign:
                raise AnswerError(f"{foreign[0]} has a different layout and is set up as its own table; "
                                  "leave it out here.")
        if qid in ("participant_id_column", "timestamp_column") and value not in q.choices:
            raise AnswerError(f"'{value}' is not one of the columns: {', '.join(q.choices)}.")
        if qid == "participant_id_regex":
            self._validate_regex(value)
        if qid in ("long_type_column", "long_value_column") and value not in q.choices:
            raise AnswerError(f"'{value}' is not one of the options: {', '.join(q.choices)}.")
        if qid in ("long_type_column", "long_value_column") and value != NO:
            found, files = self.layout.coverage.get(value, 0), len(self.group.files)
            if found < files:
                raise AnswerError(f"'{value}' is only in {found} of {files} files; in a long export every file "
                                  "needs it. Set up the other files as their own table, or answer 'no'.")
        if qid == "long_type_column" and value != NO:
            if len(q.choices) < 3:
                raise AnswerError("A long export needs a column for the type and another for the values.")
            if not self._type_samples(value):
                raise AnswerError(f"The sample has no values in '{value}'.")
        if qid == "participant_id_format" and value:
            if not (value.isdigit() and 1 <= int(value) <= MAX_PAD_WIDTH):
                raise AnswerError(f"Enter a whole number from 1 to {MAX_PAD_WIDTH}, or press Enter for no padding.")
        if qid == "timestamp_format":
            samples = self._samples[self.get("timestamp_column")]
            parsed = _parse(samples, value)
            if samples and parsed.isna().all():
                raise AnswerError(f"None of the sample values match '{value}'.")
        if qid == "timezone":
            self._validate_timezone(value)
        if q.choices == ORIGINS and value not in ORIGINS:
            raise AnswerError("Please answer native, interpolated or unknown.")
        kind = qid.split(":")[0]
        if kind == "scale" and value:
            try:
                factor = float(value)
            except ValueError as exc:
                raise AnswerError(f"'{value}' is not a number; enter a positive factor such as 0.1.") from exc
            if not (math.isfinite(factor) and factor > 0):
                raise AnswerError("The factor must be a positive number, such as 0.1.")
        if kind == "error_codes" and value:
            self._error_codes(qid.split(":", 1)[1], value)
        if qid == "table_kind" and value not in q.choices:
            raise AnswerError(f"Please answer {READINGS} or {PARTICIPANTS}.")
        if qid == "table_kind" and value == READINGS and len(self._id_free_columns()) < 2:
            raise AnswerError("A readings file needs a participant ID, a timestamp and at least one value column; "
                              f"apart from the participant ID this file has only {len(self._id_free_columns())} column(s).")
        if qid.startswith("map_column:") and value and value != NEW:
            self._validate_concept(qid.split(":", 1)[1], value)
        if kind.startswith("map_column_study_"):
            self._validate_study(kind.removeprefix("map_column_study_"), qid.split(":", 1)[1], value)
        if qid.startswith("unit:"):
            self._validate_unit(self._concept(qid[len('unit:'):]), value)
        if qid.startswith("map_column:") and not value and qid == f"map_column:{self._items()[-1]}":
            if not any(self.get(f"map_column:{c}") or self.is_open(f"map_column:{c}")
                       for c in self._items()[:-1]):
                raise AnswerError("Map at least one column to a concept; otherwise there is nothing to ingest.")

    def _validate_files(self, value: str) -> None:
        if Path(value).is_absolute() or ".." in Path(value).parts:
            raise AnswerError("Give a path or pattern inside the folder, e.g. device/user_*/user_*.csv.")
        matched = self._matched_files(value)
        if not matched:
            raise AnswerError(f"No files in the folder match '{value}'.")
        others = [f for f in matched if Path(f).suffix.lower() not in SOURCE_SUFFIXES]
        if others:
            raise AnswerError(f"Only CSV and Excel (.xlsx) files can be set up for now; '{value}' also matches "
                              f"{others[0]}.")

    def _validate_header_row(self, value: str) -> None:
        word = self._row_word
        if not re.fullmatch(r"[1-9][0-9]*", value):
            raise AnswerError(f"Enter the {word} number, e.g. 3.")
        problem = self._header_problem(int(value))
        if problem:
            raise AnswerError(f"{problem} Enter another {word}.")

    def _validate_regex(self, value: str) -> None:
        try:
            compiled = re.compile(value)
        except re.error as exc:
            raise AnswerError(f"'{value}' is not a valid regular expression ({exc}).") from exc
        if compiled.groups != 1:
            raise AnswerError("The pattern needs exactly one group in brackets, around the ID, e.g. user_(\\d+).")
        for rel in self._kept_files():
            if not compiled.search(rel):
                raise AnswerError(f"'{value}' does not match the path {rel}.")

    def _validate_concept(self, col: str, concept_id: str) -> None:
        concepts = self.s.all_concepts
        if concept_id not in concepts:
            raise AnswerError(f"'{concept_id}' is not a known concept. Answer '{NEW}' to define a study concept.")
        kind = concepts.get(concept_id).kind
        if kind is not self._kind():
            if kind is ConceptKind.ATTRIBUTE:
                raise AnswerError(f"'{concept_id}' is a participant fact, but this file records readings over time; "
                                  "choose a measurement concept.")
            raise AnswerError(f"'{concept_id}' is a measurement over time, but this file holds facts about each "
                              "participant; choose a participant concept.")
        if kind is ConceptKind.ATTRIBUTE:
            for table, other in self._attribute_mappings(col):
                if table._concept(other) == concept_id:
                    where = f"column '{other}'" + (f" of table '{table.name}'" if table is not self else "")
                    raise AnswerError(f"'{concept_id}' is already mapped from {where}.")

    def _validate_study(self, part: str, col: str, value: str) -> None:
        """Checks for one answer defining a study concept: the same rules as for concepts in shared registries."""
        if part == "id":
            if not re.fullmatch(_SOURCE_NAME_RE, value):
                raise AnswerError("The ID must start with a lowercase letter and use only lowercase letters, digits "
                                  "and underscores, e.g. breathing_rate.")
            if value in self.s.concepts:
                raise AnswerError(f"'{value}' already exists as a concept. Go back ('back') and map the column to "
                                  "it, or choose another ID.")
            for table in self.s.included_tables():
                for item in table._items():
                    other = table._study_concept(item)
                    if other is not None and other.id == value and not (table is self and item == col):
                        raise AnswerError(f"'{value}' is already a study concept for {table._called(item)}. Go back "
                                          "('back') and map this column to it, or choose another ID.")
        elif part == "value_type" and value not in self._value_types():
            if value == ValueType.CATEGORICAL.value:
                raise AnswerError("Labels (categorical) are not supported for readings yet; answer numeric or "
                                  "ordinal, or skip this column.")
            raise AnswerError(f"Please answer {' or '.join(self._value_types())}.")
        elif part == "unit":
            _check_known_unit(value, "/min or kg")
        elif part == "domains":
            try:
                self._build_study_concept(col, value)
            except ConceptError as exc:
                raise AnswerError(str(exc)) from exc

    def _error_codes(self, col: str, text: str) -> list:
        """Codes from a comma-separated answer; numbers for numeric or ordinal concepts."""
        codes = [c.strip() for c in text.split(",") if c.strip()]
        if not codes:
            raise AnswerError("Enter at least one error code, or press Enter if there are none.")
        concept = self.s.all_concepts.get(self._concept(col))
        if concept.value_type is ValueType.CATEGORICAL:
            return codes
        numbers = []
        for code in codes:
            try:
                number = float(code)
            except ValueError:
                number = math.nan
            if not math.isfinite(number):
                raise AnswerError(f"'{code}' is not a number; error codes for {concept.id} must be numbers.")
            numbers.append(int(number) if number.is_integer() else number)
        return numbers

    def _validate_unit(self, concept_id: str, unit: str) -> None:
        _check_known_unit(unit, "mg/dL or /min")
        concept = self.s.all_concepts.get(concept_id)
        try:
            concept.factor_to_canonical(unit)
        except ConceptError as exc:
            raise AnswerError(f"'{unit}' cannot be converted to {concept.canonical_unit}, the unit {concept_id} "
                              "is stored in. Check the unit or the concept.") from exc

    def _validate_timezone(self, value: str) -> None:
        samples = self._samples[self.get("timestamp_column")]
        with_offset = any(_has_offset(v) for v in samples)
        if with_offset and not all(_has_offset(v) for v in samples):
            raise AnswerError("Some sample times carry a UTC offset and others do not. Ingestion cannot mix them; "
                              "the file needs to be cleaned or split first.")
        if value == OFFSETS:
            if samples and not with_offset:
                raise AnswerError("The sample times carry no UTC offset; give a timezone name or 'local'.")
        elif with_offset:
            raise AnswerError(f"The sample times already carry UTC offsets; answer '{OFFSETS}'.")
        elif value != LOCAL:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise AnswerError(f"'{value}' is not a known timezone name (e.g. Europe/Berlin).") from exc
            if value not in available_timezones():
                raise AnswerError(f"'{value}' is not a known timezone name (e.g. Europe/Berlin).")
        for other in self.s.included_tables():
            zone = other.get("timezone") if other is not self else None
            if zone and (zone == LOCAL) != (value == LOCAL):
                raise AnswerError(f"Table '{other.name}' keeps {'local clock time' if zone == LOCAL else 'a timezone'}; "
                                  "a source either keeps local clock time in every table or places every table in a "
                                  "timezone.")

    # ---- suggestions
    def _shown(self, column: str | None) -> tuple[str, ...]:
        """Sample values of a column, or of the readings of one type in a long export."""
        if not column:
            return ()
        value = self._type_of(column)
        samples = self._samples.get(column, []) if value is None else self._type_samples().get(value, [])
        return tuple(samples[:SHOWN_SAMPLES])

    def _multi_file(self) -> bool:
        return self.s.folder and len(self.group.files) > 1

    def _matched_files(self, pattern: str | None = None) -> list[str]:
        pattern = pattern if pattern is not None else self.get("files", self.group.pattern)
        if not _is_pattern(pattern):
            return [pattern] if (self.s.root / pattern).is_file() else []
        return sorted(p.relative_to(self.s.root).as_posix() for p in self.s.root.glob(pattern) if p.is_file())

    def _excluded(self) -> list[str]:
        return [p.strip() for p in (self.get("exclude") or "").split(",") if p.strip()]

    def _kept_files(self, excluded: list[str] | None = None) -> list[str]:
        excluded = self._excluded() if excluded is None else excluded
        return [f for f in self._matched_files() if not any(
            fnmatch.fnmatchcase(f, p) or ("/" not in p and fnmatch.fnmatchcase(f.rsplit("/", 1)[-1], p))
            for p in excluded)]

    def _suggest_table_name(self) -> str:
        pattern = self.group.pattern
        base = snake(pattern.split("/", 1)[0] if "/" in pattern else Path(pattern.replace("*", "")).stem)
        taken = {t.name for t in self.s.tables if t is not self and t.included and t.has("table_name")}
        name, n = base, 1
        while name in taken:
            n += 1
            name = f"{base}_{n}"
        return name

    def _suggest_participant_id(self) -> str | None:
        by_name = self._suggest_column(_ID_WORDS)
        if by_name or not self._multi_file():
            return by_name
        return PATH if self._suggest_regex() else None

    def _suggest_regex(self) -> str | None:
        """user_(\\d+) for files user_01.csv, user_02.csv: the first number that differs, after its fixed text."""
        files = self._kept_files() if self.has("files") else self.group.files
        parts = [re.split(r"(\d+)", f) for f in files]
        if len(files) < 2 or len({len(p) for p in parts}) != 1:
            return None
        for i in range(1, len(parts[0]), 2):
            if len({p[i] for p in parts}) > 1:
                before = "".join(parts[0][:i])
                prefix = before.rsplit("/", 1)[-1] or before
                regex = re.escape(prefix) + r"(\d+)"
                return regex if all(re.search(regex, f) for f in files) else None
        return None

    def _extractions(self, regex: str) -> str:
        examples = [f"{rel} -> {re.search(regex, rel).group(1)}" for rel in self._kept_files()[:3]
                    if re.search(regex, rel)]
        return "For example: " + "; ".join(examples)

    def _suggest_column(self, words: tuple[str, ...], among: tuple[str, ...] | None = None) -> str | None:
        among = tuple(self.columns) if among is None else among
        for word in words:
            for col in among:
                if word in re.split(r"[^a-z0-9]+", col.casefold()) or col.casefold() == word:
                    return col
        return None

    def _suggest_timestamp_column(self, among: tuple[str, ...]) -> str | None:
        by_name = self._suggest_column(_TIME_WORDS, among)
        if by_name:
            return by_name
        for col in among:
            if self._suggest_format(col):
                return col
        return None

    def _suggest_format(self, column: str | None) -> str | None:
        """The first candidate format that reads every sample value, unless candidates disagree on the result."""
        samples = self._samples.get(column, []) if column else []
        if not samples:
            return None
        fitting = []
        for fmt in TIMESTAMP_FORMATS:
            try:
                parsed = _parse(samples, fmt)
            except AnswerError:
                continue
            if parsed.notna().all():
                fitting.append((fmt, parsed))
        if not fitting or any(not p.equals(fitting[0][1]) for _, p in fitting[1:]):
            return None  # nothing fits, or e.g. day-first and month-first both fit: the analyst must choose
        return fitting[0][0]

    def _suggest_unit(self, column: str, concept_id: str) -> str | None:
        """The unit stated in the header, if the concept can take values in it."""
        unit = header_unit(column)
        try:
            self._validate_unit(concept_id, unit) if unit else None
        except AnswerError:
            return None
        return unit

    def _suggest_concept(self, column: str) -> str | None:
        """The one concept of this file's kind whose ID fits the column name; None if nothing or several fit.

        Matches: the same words as the ID (score 2); the ID's initials, e.g. HR (score 1); or specific words that
        all occur in the ID (score 1). Generic words such as 'count' or 'rate' never match on their own.
        """
        words = _words(column)
        specific = set(words) - GENERIC_WORDS
        if not words:
            return None
        scores: dict[str, int] = {}
        for cid in self._kind_concepts(column):
            id_words = _words(cid.replace("_", " "))
            initials = "".join(w[0] for w in id_words)
            if words == id_words:
                scores[cid] = 2
            elif (len(words) == 1 and len(words[0]) > 1 and words[0] == initials) or (
                    specific and set(words) <= set(id_words)):
                scores[cid] = 1
        best = max(scores.values(), default=0)
        winners = [cid for cid, score in scores.items() if score == best]
        return winners[0] if best and len(winners) == 1 else None

    def _suggest_table_kind(self) -> str | None:
        """Participants if every participant ID in the sample is different, readings if one repeats."""
        pid = self.get("participant_id_column")
        if pid == PATH:
            return READINGS  # one file per participant: rows are readings
        ids = self._samples.get(pid, [])
        if len(set(ids)) < len(ids):
            return READINGS
        if self._suggest_timestamp_column(tuple(c for c in self.columns if c != pid)):
            return None  # different IDs, but a column looks like time: the analyst must say which it is
        return PARTICIPANTS if len(ids) >= 2 else None

    def _kind(self) -> ConceptKind:
        return ConceptKind.ATTRIBUTE if self.get("table_kind") == PARTICIPANTS else ConceptKind.OBSERVATION

    def _id_free_columns(self) -> list[str]:
        return [c for c in self.columns if c != self.get("participant_id_column")]

    def _value_columns(self) -> list[str]:
        """Columns left to map: all but the participant ID and, for readings, the timestamp."""
        used = {self.get("participant_id_column"), self.get("timestamp_column")}
        return [c for c in self.columns if c not in used]

    def _attribute_mappings(self, column: str | None):
        """(table, column) pairs that may hold a participant concept, other than ``column`` of this table."""
        for table in self.s.included_tables():
            if table._kind() is ConceptKind.ATTRIBUTE:
                for col in table._value_columns():
                    if not (table is self and col == column):
                        yield table, col

    def _kind_concepts(self, column: str | None = None) -> tuple[str, ...]:
        """Concepts of this file's kind; a participant concept already mapped elsewhere is left out."""
        kind = self._kind()
        used = set()
        if kind is ConceptKind.ATTRIBUTE:
            used = {t._concept(c) for t, c in self._attribute_mappings(column)}
        return tuple(sorted(c.id for c in self.s.all_concepts.concepts.values() if c.kind is kind and c.id not in used))

    # ---- rendering
    def render(self, out: _Rendered) -> dict[str, Any]:
        table: dict[str, Any] = {"name": self.name, "files": self._render_files()}
        header_row = int(self.get("header_row"))
        if self.group.format == "xlsx":
            table["read"] = {"format": "xlsx", "sheet": self.get("sheet"), "header_row": header_row}
        elif header_row != 1:
            table["read"] = {"header_row": header_row}
        table["participant_id"] = self._render_participant_id()
        if self._kind() is ConceptKind.ATTRIBUTE:
            table["attributes"] = [self._attribute(col, out) for col in self._value_columns() if self._concept(col)]
            return self._with_skipped(table)
        tz = self.get("timezone")
        timestamp: dict[str, Any] = {"column": [self.get("timestamp_column")], "format": self.get("timestamp_format")}
        if tz not in (OFFSETS, LOCAL):
            timestamp["assume_timezone"] = tz
            timestamp.update(self._basis("timezone", f"A-TZ-{self.number:02d}",
                                         f"Timestamps in table '{self.name}' are local clock time in {tz}."
                                         if self.s.folder else f"Timestamps are local clock time in {tz}.", out))
        observations = []
        for col in self._items():
            concept = self._concept(col)
            if not concept:
                continue
            base = snake(self._name(col))
            stream_id, n = base, 1
            while stream_id in out.stream_ids:  # e.g. 'Heart Rate' and 'heart_rate'
                n += 1
                stream_id = f"{base}_{n}"
            out.stream_ids.add(stream_id)
            obs: dict[str, Any] = {"stream_id": stream_id, "concept": concept}
            if self._type_of(col) is None:
                obs["column"] = [col]
            else:
                obs["column"] = [self.get("long_value_column")]
                obs["where"] = {"column": [self.get("long_type_column")], "equals": self._type_of(col)}
            if self.has(f"unit:{col}"):
                obs["unit"] = self.get(f"unit:{col}")
            if self.get(f"scale:{col}"):
                factor = float(self.get(f"scale:{col}"))
                obs["scale"] = {"factor": factor, **self._basis(
                    f"scale:{col}", f"A-{stream_id.upper()}-SCALE",
                    f"Values of {self._called(col)} multiplied by {factor:g} give {obs['unit']}.", out)}
            obs.update(self._error_code_rules(col, stream_id, out))
            origin = self.get(f"sampling_origin:{col}")
            if origin != "unknown":
                obs["sampling_origin"] = {"value": origin, **self._basis(
                    f"sampling_origin:{col}", f"A-{stream_id.upper()}-ORIGIN",
                    f"Readings of {self._called(col)} are {origin}.", out)}
            if self.get(f"required:{col}") == "yes":
                obs["required"] = True
            observations.append(obs)
        table.update(timestamp=timestamp, observations=observations)
        return self._with_skipped(table)

    def _with_skipped(self, table: dict[str, Any]) -> dict[str, Any]:
        """Record the columns (or long-export types) the analyst left out; ingestion ignores this list."""
        left_out = [item for item in self._items() if self.get(f"map_column:{item}") == ""]
        skipped = {key: names for key, names in (
            ("columns", [i for i in left_out if self._type_of(i) is None]),
            ("types", [self._type_of(i) for i in left_out if self._type_of(i) is not None])) if names}
        if skipped:
            table["skipped"] = skipped
        return table

    def _render_files(self) -> dict[str, Any]:
        if not self.s.folder:
            return {"path": self.group.files[0]}
        pattern = self.get("files")
        files: dict[str, Any] = {"glob" if _is_pattern(pattern) else "path": pattern}
        excluded = self._excluded()
        if excluded:
            files["exclude"] = excluded
        return files

    def _render_participant_id(self) -> dict[str, Any]:
        column = self.get("participant_id_column")
        spec: dict[str, Any] = ({"from": "path", "regex": self.get("participant_id_regex")} if column == PATH
                                else {"from": "column", "column": [column]})
        if self.get("participant_id_format"):
            spec["format"] = f"{{0:0>{int(self.get('participant_id_format'))}}}"
        return spec

    def _attribute(self, col: str, out: _Rendered) -> dict[str, Any]:
        concept = self._concept(col)
        attribute: dict[str, Any] = {"concept": concept, "column": [col]}
        if self.has(f"unit:{col}"):
            attribute["unit"] = self.get(f"unit:{col}")
        attribute.update(self._error_code_rules(col, concept, out))
        if self.get(f"required:{col}") == "yes":
            attribute["required"] = True
        return attribute

    def _error_code_rules(self, col: str, name: str, out: _Rendered) -> dict[str, Any]:
        """A rule flagging documented error codes (registered in the flags), or nothing if there are none."""
        if not self.get(f"error_codes:{col}"):
            return {}
        codes = self._error_codes(col, self.get(f"error_codes:{col}"))
        flag = f"documented_error_code_{name}"
        out.flags[flag] = {"category": "documented_issue", "action": "set_null",
                           "description": f"Value documented by the source as an error code in {self._called(col)}.",
                           "evidence": self.get(follow_up(f"error_codes:{col}", "evidence"))}
        return {"rules": [{"when": {"equals": codes[0]} if len(codes) == 1 else {"in": codes}, "flag": flag}]}

    def _basis(self, key: str, assumption_id: str, statement: str, out: _Rendered) -> dict[str, Any]:
        """Configuration fields justifying an answer; an assumption is also recorded in ``out``."""
        if self.get(follow_up(key, "documented")) == "yes":
            return {"basis": "documented", "evidence": self.get(follow_up(key, "evidence"))}
        out.assumptions[assumption_id] = {"statement": statement, "rationale": self.get(follow_up(key, "rationale"))}
        return {"basis": "assumption", "assumption_ids": [assumption_id]}
