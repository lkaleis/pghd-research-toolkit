"""Setup session: the screen-independent logic behind ``pghd-ready new-source``.

A session asks one question at a time about a local CSV file, or a folder of CSV files, and renders the answers
as an ordinary source configuration (YAML), which stays the single source of truth. A folder becomes one table
per file layout: files whose paths differ only in numbers (e.g. one file per participant) form one table.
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
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import pandas as pd
import yaml

from .concepts import ConceptError, ConceptKind, ConceptRegistry, ValueType
from .config import normalize_header
from .units import is_known_unit
from .source_inspection import InspectionError, inspect_source

SAMPLE_ROWS = 20
SHOWN_SAMPLES = 3
_OFFSET_RE = re.compile(r"(?:Z|[+-]\d{2}:?\d{2})$")
_SOURCE_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")
_ID_WORDS = ("participant", "subject", "patient", "user", "person", "pid", "id")
_TIME_WORDS = ("timestamp", "datetime", "date", "time", "recorded")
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

    @property
    def pattern(self) -> str:
        """The files as one path, or a pattern with * where their numbers differ."""
        if len(self.files) == 1:
            return self.files[0]
        parts = [re.split(r"(\d+)", f) for f in self.files]
        return "".join(p if i % 2 == 0 or len({q[i] for q in parts}) == 1 else "*"
                       for i, p in enumerate(parts[0]))


def _inspect(root: Path, rel: str, sample_rows: int) -> tuple[list[str], dict[str, list[str]]]:
    """Columns and sample values of one CSV file; refuses headers the wizard cannot map."""
    report = inspect_source(root / rel, preview_rows=sample_rows, scan_rows=sample_rows)
    problems = {i["code"]: i for i in report["issues"]}
    for code, message in (
        ("blank_header", "some columns have no name"),
        ("duplicate_header", "some column names are repeated"),
        ("columns_truncated", "the file has more columns than the wizard can show"),
        ("nontext_header", "some column names are not text"),
    ):
        if code in problems:
            raise SetupError(f"{rel}: {message} ({', '.join(problems[code].get('coordinates') or [])}). "
                             "Write this configuration by hand, or fix the header first.")
    columns = [c["value"] for c in report["header"]["columns"]]
    samples: dict[str, list[str]] = {c: [] for c in columns}
    for record in report["preview"]:
        for cell in record["cells"]:
            if cell["column"] <= len(columns) and cell["value"] not in (None, ""):
                samples[columns[cell["column"] - 1]].append(str(cell["value"]))
    return columns, samples


def _group(root: Path, files: list[str], sample_rows: int,
           read: dict[str, tuple[list[str], dict[str, list[str]]]] | None = None) -> FileGroup:
    group = FileGroup(files)
    first_spelling: dict[str, str] = {}  # columns are matched as ingestion matches them: ignoring spacing and case
    for rel in files:
        columns, samples = read[rel] if read and rel in read else _inspect(root, rel, sample_rows)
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


class SetupSession:
    """Guided creation of a source configuration for a local CSV file or a folder of CSV files."""

    def __init__(self, root: Path, concepts: ConceptRegistry, groups: list[FileGroup], folder: bool,
                 name: str):
        self.root = root
        self.concepts = concepts
        self.folder = folder
        self.name = name  # file stem or folder name; the suggested source name
        self.answers: dict[str, str] = {}
        self.tables = [_Table(self, n, g) for n, g in enumerate(groups, 1)]

    @classmethod
    def start(cls, path: str | Path, concepts: ConceptRegistry, *, sample_rows: int = SAMPLE_ROWS) -> "SetupSession":
        path = Path(path)
        if path.is_dir():
            files = sorted(p.relative_to(path).as_posix() for p in path.rglob("*")
                           if p.is_file() and p.suffix.lower() == ".csv"
                           and not any(part.startswith(".") for part in p.relative_to(path).parts))
            if not files:
                raise SetupError(f"{path}: no CSV files found in this folder or its subfolders.")
            layouts: dict[str, list[str]] = {}
            read: dict[str, tuple[list[str], dict[str, list[str]]]] = {}
            unreadable: dict[str, str] = {}
            for rel in files:
                try:
                    read[rel] = _inspect(path, rel, sample_rows)
                except (SetupError, InspectionError) as exc:
                    unreadable[rel] = str(exc).removeprefix(f"{rel}: ")
                    layouts[rel] = [rel]  # its own table, which can only be left out
                    continue
                layouts.setdefault(re.sub(r"\d+", "#", rel), []).append(rel)
            if not read:
                raise SetupError(f"{path}: none of the CSV files can be set up by the wizard. "
                                 + " ".join(f"{rel}: {why}" for rel, why in unreadable.items()))
            groups = [FileGroup(group, problem=unreadable[group[0]]) if group[0] in unreadable
                      else _group(path, group, sample_rows, read) for group in layouts.values()]
            return cls(path, concepts, groups, folder=True, name=path.resolve().name)
        if path.suffix.lower() != ".csv":
            raise SetupError(f"{path.name}: only CSV files can be set up with the wizard for now.")
        group = _group(path.parent, [path.name], sample_rows)
        if len(group.columns) < 2:
            raise SetupError(f"{path.name}: the file has only {len(group.columns)} column(s); it needs a participant "
                             "ID and at least one other column.")
        return cls(path.parent, concepts, [group], folder=False, name=path.stem)

    # ----------------------------------------------------------------- questions
    @property
    def question(self) -> Question | None:
        """The next unanswered question, or None when the configuration is complete."""
        for q in self._questions():
            if q.key not in self.answers:
                return q
        return None

    def answer(self, value: str) -> None:
        """Answer the current question. An empty answer accepts the suggestion. Raises AnswerError if invalid."""
        q = self.question
        if q is None:
            raise AnswerError("Every question has been answered.")
        value = (value or "").strip()
        if q.optional and value.casefold() == SKIP:
            value = ""
        elif not value:
            if q.suggestion is not None:
                value = q.suggestion
            elif not q.optional:
                raise AnswerError("This question needs an answer.")
        if q.key == "source_name" and not re.fullmatch(_SOURCE_NAME_RE, value):
            raise AnswerError("The name must start with a lowercase letter and use only lowercase letters, digits "
                              "and underscores, e.g. my_study.")
        if q.choices == YES_NO and value not in YES_NO:
            raise AnswerError("Please answer yes or no.")
        if q.table is not None:
            self.tables[q.table - 1].validate(q, value)
        self.answers[q.key] = value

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
            if "date_shifted" not in self.answers:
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

    # ----------------------------------------------------------------- rendering
    def to_mapping(self) -> dict[str, Any]:
        """The source configuration as a mapping. Contains column names and answers only, never sample values."""
        if self.question is not None:
            raise AnswerError(f"Not finished: '{self.question.prompt}' is still unanswered.")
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
                  "# Review every value before use; it contains column names and your answers only.\n")
        return header + yaml.safe_dump(self.to_mapping(), sort_keys=False, allow_unicode=True)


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
        self.group = group
        self.columns = group.columns
        self._samples = group.samples
        self.prefix = f"{number}/" if session.folder else ""

    # ---- answers of this table
    def key(self, qid: str) -> str:
        return self.prefix + qid

    def get(self, qid: str, default: Any = None) -> Any:
        return self.s.answers.get(self.key(qid), default)

    def has(self, qid: str) -> bool:
        return self.key(qid) in self.s.answers

    def q(self, qid: str, prompt: str, help: str, **kw: Any) -> Question:
        return Question(qid, prompt, help, key=self.key(qid), table=self.number, **kw)

    @property
    def included(self) -> bool:
        return not self.s.folder or self.get("include") == "yes"

    @property
    def structure_done(self) -> bool:
        """Everything before the column questions is answered."""
        last = "table_kind" if self.get("table_kind") != READINGS else "timezone"
        if self.get("timezone") not in (None, OFFSETS, LOCAL):
            documented = self.get(follow_up("timezone", "documented"))
            last = follow_up("timezone", {"yes": "evidence", "no": "rationale"}.get(documented, "documented"))
        return self.has(last)

    @property
    def name(self) -> str:
        return self.get("table_name") if self.s.folder else snake(self.s.name)

    # ---- questions
    def structure_questions(self):
        """Files, participant ID, kind of file and timestamps."""
        if self.s.folder:
            yield from self._file_questions()
            if not self.included:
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

    def _file_questions(self):
        g = self.group
        if g.problem:
            yield self.q("include", f"{g.files[0]} cannot be set up by the wizard: {g.problem} It will be left out; "
                         "you can add it to the configuration by hand later. (press Enter)",
                         "Files the wizard cannot read safely are never guessed at.", suggestion="no", choices=("no",))
            return
        shown_columns = ", ".join(g.columns[:8]) + (", ..." if len(g.columns) > 8 else "")
        yield self.q(
            "include", f"Found {len(g.files)} file(s) like '{g.pattern}'. Set them up as one table? (yes/no)",
            f"Columns: {shown_columns}. Example files: {', '.join(g.files[:3])}.",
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
        """Concept, unit and always-asked details for every remaining column."""
        for col in self._value_columns():
            suggested = self._suggest_concept(col)
            verb = "measure" if self._kind() is ConceptKind.OBSERVATION else "describe"
            yield self.q(
                f"map_column:{col}", f"Which concept does column '{col}' {verb}?",
                f"Enter a concept ID, or '{SKIP}' to leave the column out"
                + (" (Enter also leaves it out when nothing is suggested)." if suggested is None else "."),
                suggestion=suggested, samples=self._shown(col), choices=self._kind_concepts(col),
                optional=True,
                suggestion_detail=self.s.concepts.get(suggested).description if suggested else None)
            concept = self.get(f"map_column:{col}")
            if concept and self.s.concepts.get(concept).canonical_unit is not None:
                stored = self.s.concepts.get(concept).canonical_unit
                unit = self._suggest_unit(col, concept)
                yield self.q(
                    f"unit:{col}", f"Which unit is '{col}' recorded in?",
                    f"Use a UCUM unit code, e.g. mg/dL, /min or kg. {concept} is stored in {stored}; "
                    "other units are converted when a conversion is defined.",
                    suggestion=unit, samples=self._shown(col),
                    suggestion_detail="stated in the column name" if unit else None)
                if self.has(f"unit:{col}"):
                    yield from self._detail_questions(col, self.get(f"unit:{col}"))
            elif concept:
                yield from self._detail_questions(col, None)

    def _detail_questions(self, col: str, unit: str | None):
        """Always-asked details of one mapped column; nothing here is ever suggested.

        Scale and sampling origin apply to readings only; the configuration has no such fields for attributes."""
        readings = self._kind() is ConceptKind.OBSERVATION
        if unit is not None and readings:
            yield self.q(
                f"scale:{col}", f"Are the values in '{col}' scaled? Enter the factor that turns them into {unit}, "
                "or press Enter if they are not scaled.",
                "For example 0.1 for a column 'Activity x10' that stores MET multiplied by 10.",
                samples=self._shown(col), optional=True)
            if self.get(f"scale:{col}"):
                yield from self._basis_questions(
                    f"scale:{col}", f"the scale factor {self.get(f'scale:{col}')}",
                    "data dictionary, column 'Activity x10'", "the column name says x10")
        yield self.q(
            f"error_codes:{col}", f"Does the source document error codes for '{col}'? Enter them separated by "
            "commas, or press Enter if there are none.",
            "For example 999 if the data dictionary says 999 means 'calculation error'. Such values are flagged "
            "and left empty; the original stays in raw_value.", samples=self._shown(col), optional=True)
        if self.get(f"error_codes:{col}"):
            yield self.q(follow_up(f"error_codes:{col}", "evidence"), "Where are these error codes documented?",
                         "Error codes are only applied when documented, e.g. data dictionary, section 'LDL'.")
        if readings:
            yield from self._origin_questions(col)
        found = self.group.coverage.get(col, 0)
        yield self.q(
            f"required:{col}", f"Must every file contain the column '{col}'? (yes/no)",
            "Answer yes to stop ingestion when a file lacks it, no to continue without it."
            + (f" It was found in {found} of {len(self.group.files)} files." if len(self.group.files) > 1 else ""),
            choices=YES_NO)

    def _origin_questions(self, col: str):
        yield self.q(
            f"sampling_origin:{col}", f"Were the readings in '{col}' recorded as measured (native), filled in between "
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
            if not any(t.included for t in readable[:-1]):
                raise AnswerError("Set up at least one table; otherwise there is nothing to ingest.")
        if qid == "table_name":
            if not re.fullmatch(_SOURCE_NAME_RE, value):
                raise AnswerError("The name must start with a lowercase letter and use only lowercase letters, "
                                  "digits and underscores, e.g. device_export.")
            if any(t.included and t is not self and t.has("table_name") and t.name == value for t in self.s.tables):
                raise AnswerError(f"A table is already called '{value}'.")
        if qid == "files":
            self._validate_files(value)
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
        if qid.startswith("map_column:") and value:
            self._validate_concept(qid.split(":", 1)[1], value)
        if qid.startswith("unit:"):
            self._validate_unit(self.get(f"map_column:{qid[len('unit:'):]}"), value)
        if qid.startswith("map_column:") and not value and qid == f"map_column:{self._value_columns()[-1]}":
            if not any(self.get(f"map_column:{c}") for c in self._value_columns()[:-1]):
                raise AnswerError("Map at least one column to a concept; otherwise there is nothing to ingest.")

    def _validate_files(self, value: str) -> None:
        if Path(value).is_absolute() or ".." in Path(value).parts:
            raise AnswerError("Give a path or pattern inside the folder, e.g. device/user_*/user_*.csv.")
        matched = self._matched_files(value)
        if not matched:
            raise AnswerError(f"No files in the folder match '{value}'.")
        others = [f for f in matched if not f.lower().endswith(".csv")]
        if others:
            raise AnswerError(f"Only CSV files can be set up for now; '{value}' also matches {others[0]}.")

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
        if concept_id not in self.s.concepts:
            raise AnswerError(f"'{concept_id}' is not a known concept.")
        kind = self.s.concepts.get(concept_id).kind
        if kind is not self._kind():
            if kind is ConceptKind.ATTRIBUTE:
                raise AnswerError(f"'{concept_id}' is a participant fact, but this file records readings over time; "
                                  "choose a measurement concept.")
            raise AnswerError(f"'{concept_id}' is a measurement over time, but this file holds facts about each "
                              "participant; choose a participant concept.")
        if kind is ConceptKind.ATTRIBUTE:
            for table, other in self._attribute_mappings(col):
                if table.get(f"map_column:{other}") == concept_id:
                    where = f"column '{other}'" + (f" of table '{table.name}'" if table is not self else "")
                    raise AnswerError(f"'{concept_id}' is already mapped from {where}.")

    def _error_codes(self, col: str, text: str) -> list:
        """Codes from a comma-separated answer; numbers for numeric or ordinal concepts."""
        codes = [c.strip() for c in text.split(",") if c.strip()]
        if not codes:
            raise AnswerError("Enter at least one error code, or press Enter if there are none.")
        concept = self.s.concepts.get(self.get(f"map_column:{col}"))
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
        if not is_known_unit(unit):
            code = WRITTEN_UNITS.get(unit.casefold())
            hint = f" Did you mean {code}?" if code and is_known_unit(code) else " Use a UCUM code such as mg/dL or /min."
            raise AnswerError(f"'{unit}' is not a unit the toolkit knows.{hint}")
        concept = self.s.concepts.get(concept_id)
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
        return tuple(self._samples.get(column, [])[:SHOWN_SAMPLES]) if column else ()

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
            used = {t.get(f"map_column:{c}") for t, c in self._attribute_mappings(column)}
        return tuple(sorted(c.id for c in self.s.concepts.concepts.values() if c.kind is kind and c.id not in used))

    # ---- rendering
    def render(self, out: _Rendered) -> dict[str, Any]:
        table: dict[str, Any] = {"name": self.name, "files": self._render_files(),
                                 "participant_id": self._render_participant_id()}
        if self._kind() is ConceptKind.ATTRIBUTE:
            table["attributes"] = [self._attribute(col, out) for col in self._value_columns()
                                   if self.get(f"map_column:{col}")]
            return table
        tz = self.get("timezone")
        timestamp: dict[str, Any] = {"column": [self.get("timestamp_column")], "format": self.get("timestamp_format")}
        if tz not in (OFFSETS, LOCAL):
            timestamp["assume_timezone"] = tz
            timestamp.update(self._basis("timezone", f"A-TZ-{self.number:02d}",
                                         f"Timestamps in table '{self.name}' are local clock time in {tz}."
                                         if self.s.folder else f"Timestamps are local clock time in {tz}.", out))
        observations = []
        for col in self._value_columns():
            concept = self.get(f"map_column:{col}")
            if not concept:
                continue
            stream_id, n = snake(col), 1
            while stream_id in out.stream_ids:  # e.g. 'Heart Rate' and 'heart_rate'
                n += 1
                stream_id = f"{snake(col)}_{n}"
            out.stream_ids.add(stream_id)
            obs: dict[str, Any] = {"stream_id": stream_id, "concept": concept, "column": [col]}
            if self.has(f"unit:{col}"):
                obs["unit"] = self.get(f"unit:{col}")
            if self.get(f"scale:{col}"):
                factor = float(self.get(f"scale:{col}"))
                obs["scale"] = {"factor": factor, **self._basis(
                    f"scale:{col}", f"A-{stream_id.upper()}-SCALE",
                    f"Values in '{col}' multiplied by {factor:g} give {obs['unit']}.", out)}
            obs.update(self._error_code_rules(col, stream_id, out))
            origin = self.get(f"sampling_origin:{col}")
            if origin != "unknown":
                obs["sampling_origin"] = {"value": origin, **self._basis(
                    f"sampling_origin:{col}", f"A-{stream_id.upper()}-ORIGIN",
                    f"Readings in '{col}' are {origin}.", out)}
            if self.get(f"required:{col}") == "yes":
                obs["required"] = True
            observations.append(obs)
        table.update(timestamp=timestamp, observations=observations)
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
        concept = self.get(f"map_column:{col}")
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
                           "description": f"Value documented by the source as an error code in '{col}'.",
                           "evidence": self.get(follow_up(f"error_codes:{col}", "evidence"))}
        return {"rules": [{"when": {"equals": codes[0]} if len(codes) == 1 else {"in": codes}, "flag": flag}]}

    def _basis(self, key: str, assumption_id: str, statement: str, out: _Rendered) -> dict[str, Any]:
        """Configuration fields justifying an answer; an assumption is also recorded in ``out``."""
        if self.get(follow_up(key, "documented")) == "yes":
            return {"basis": "documented", "evidence": self.get(follow_up(key, "evidence"))}
        out.assumptions[assumption_id] = {"statement": statement, "rationale": self.get(follow_up(key, "rationale"))}
        return {"basis": "assumption", "assumption_ids": [assumption_id]}
