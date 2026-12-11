"""Setup session: the screen-independent logic behind ``pghd-ready new-source``.

A session asks one question at a time about a local source file and renders the answers as an ordinary
source configuration (YAML), which stays the single source of truth. Questions fall into three groups:

* file facts, read from the file and shown;
* suggestions, read from a bounded sample of rows; each one needs the analyst's confirmation;
* questions that are always asked, never suggested, such as the timezone.

The session performs no terminal input or output. Sample values are kept in memory for display only and
are never written into the rendered configuration.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import pandas as pd
import yaml

from .concepts import ConceptError, ConceptKind, ConceptRegistry, ValueType
from .units import is_known_unit
from .source_inspection import inspect_source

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
TIMEZONE_ASSUMPTION_ID = "A-TZ-01"


class AnswerError(ValueError):
    """An answer cannot be accepted; the message tells the analyst why, in plain language."""


class SetupError(ValueError):
    """The source cannot be set up with the wizard; the message tells the analyst why, in plain language."""


@dataclass(frozen=True)
class Question:
    """One question for the analyst. ``samples`` are for display only and never saved."""

    id: str
    prompt: str
    help: str
    suggestion: str | None = None
    samples: tuple[str, ...] = ()
    choices: tuple[str, ...] = ()
    optional: bool = False  # the column can be left out: 'skip', or Enter when nothing is suggested
    suggestion_detail: str | None = None  # explains the suggestion, e.g. the suggested concept's description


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
    """Guided creation of a source configuration for one local CSV file."""

    def __init__(self, path: Path, concepts: ConceptRegistry, columns: list[str], samples: dict[str, list[str]]):
        self.path = path
        self.concepts = concepts
        self.columns = columns
        self._samples = samples
        self.answers: dict[str, str] = {}

    @classmethod
    def start(cls, path: str | Path, concepts: ConceptRegistry, *, sample_rows: int = SAMPLE_ROWS) -> "SetupSession":
        path = Path(path)
        if path.suffix.lower() != ".csv":
            raise SetupError(f"{path.name}: only CSV files can be set up with the wizard for now.")
        report = inspect_source(path, preview_rows=sample_rows, scan_rows=sample_rows)
        problems = {i["code"]: i for i in report["issues"]}
        for code, message in (
            ("blank_header", "some columns have no name"),
            ("duplicate_header", "some column names are repeated"),
            ("columns_truncated", "the file has more columns than the wizard can show"),
            ("nontext_header", "some column names are not text"),
        ):
            if code in problems:
                raise SetupError(f"{path.name}: {message} ({', '.join(problems[code].get('coordinates') or [])}). "
                                 "Write this configuration by hand, or fix the header first.")
        columns = [c["value"] for c in report["header"]["columns"]]
        if len(columns) < 2:
            raise SetupError(f"{path.name}: the file has only {len(columns)} column(s); it needs a participant ID "
                             "and at least one other column.")
        samples: dict[str, list[str]] = {c: [] for c in columns}
        for record in report["preview"]:
            for cell in record["cells"]:
                if cell["column"] <= len(columns) and cell["value"] not in (None, ""):
                    samples[columns[cell["column"] - 1]].append(str(cell["value"]))
        return cls(path, concepts, columns, samples)

    # ----------------------------------------------------------------- questions
    @property
    def question(self) -> Question | None:
        """The next unanswered question, or None when the configuration is complete."""
        for q in self._questions():
            if q.id not in self.answers:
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
        self._validate(q, value)
        self.answers[q.id] = value

    def _questions(self):
        """All questions in order; later questions depend on earlier answers."""
        a = self.answers
        yield Question(
            "source_name", "Name for this data source",
            "A short lower_snake_case name, e.g. my_study. It is put in front of every participant ID.",
            suggestion=snake(self.path.stem))
        pid = self._suggest_column(_ID_WORDS)
        yield Question(
            "participant_id_column", "Which column holds the participant ID?",
            "Every row is linked to a participant through this column.",
            suggestion=pid, samples=self._shown(pid), choices=tuple(self.columns))
        yield Question(
            "table_kind", "Does this file record readings over time, or facts about each participant?",
            f"Answer '{READINGS}' (e.g. heart rate every minute) or '{PARTICIPANTS}' (one row per participant, "
            "e.g. sex, height). Suggested from whether participant IDs repeat in the sample.",
            suggestion=self._suggest_table_kind(), choices=(READINGS, PARTICIPANTS))
        yield from self._time_questions()
        why = ("Shifted dates are not real calendar dates, so weekdays and seasons cannot be analysed."
               if a.get("table_kind") == READINGS else
               "This applies to the whole source, e.g. visit or birth dates in this file and dates in other files.")
        yield Question(
            "date_shifted", "Were the dates in this source shifted, e.g. moved by a random number of days to protect "
            "privacy? (yes/no)", f"{why} A sample cannot reveal this, so nothing is suggested.", choices=YES_NO)
        yield from self._column_questions()

    def _time_questions(self):
        """Timestamp column, format and timezone; only for files that record readings over time."""
        a = self.answers
        if a.get("table_kind") != READINGS:
            return
        ts_choices = tuple(c for c in self.columns if c != a.get("participant_id_column"))
        ts = self._suggest_timestamp_column(ts_choices)
        yield Question(
            "timestamp_column", "Which column holds the date and time of each reading?",
            "Readings are placed in time using this column.",
            suggestion=ts, samples=self._shown(ts), choices=ts_choices)
        ts_col = a.get("timestamp_column")
        yield Question(
            "timestamp_format", f"How are the dates and times in '{ts_col}' written?",
            "Use Python date codes (e.g. %Y-%m-%d %H:%M:%S) or ISO8601. Rows that do not match are rejected "
            "at ingestion.", suggestion=self._suggest_format(ts_col), samples=self._shown(ts_col),
            choices=TIMESTAMP_FORMATS)
        yield Question(
            "timezone", "Which timezone are these times in?",
            f"Answer '{OFFSETS}' if every time carries its own UTC offset (e.g. +01:00 or Z), a timezone name "
            f"such as Europe/Berlin, or '{LOCAL}' to keep them as local clock time without a timezone. "
            "A sample cannot reveal this, so nothing is suggested.", samples=self._shown(ts_col))
        if a.get("timezone") not in (None, OFFSETS, LOCAL):
            yield from self._basis_questions(
                "timezone", f"the timezone {a['timezone']}", "data dictionary, section 'Timestamps'",
                "all participants were recruited at one site in Berlin")

    def _column_questions(self):
        """Concept, unit and always-asked details for every remaining column."""
        a = self.answers
        if "date_shifted" not in a:
            return
        for col in self._value_columns():
            suggested = self._suggest_concept(col)
            verb = "measure" if self._kind() is ConceptKind.OBSERVATION else "describe"
            yield Question(
                f"map_column:{col}", f"Which concept does column '{col}' {verb}?",
                f"Enter a concept ID, or '{SKIP}' to leave the column out"
                + (" (Enter also leaves it out when nothing is suggested)." if suggested is None else "."),
                suggestion=suggested, samples=self._shown(col), choices=self._kind_concepts(col),
                optional=True,
                suggestion_detail=self.concepts.get(suggested).description if suggested else None)
            concept = a.get(f"map_column:{col}")
            if concept and self.concepts.get(concept).canonical_unit is not None:
                stored = self.concepts.get(concept).canonical_unit
                unit = self._suggest_unit(col, concept)
                yield Question(
                    f"unit:{col}", f"Which unit is '{col}' recorded in?",
                    f"Use a UCUM unit code, e.g. mg/dL, /min or kg. {concept} is stored in {stored}; "
                    "other units are converted when a conversion is defined.",
                    suggestion=unit, samples=self._shown(col),
                    suggestion_detail="stated in the column name" if unit else None)
                if f"unit:{col}" in a:
                    yield from self._detail_questions(col, a[f"unit:{col}"])
            elif concept:
                yield from self._detail_questions(col, None)

    def _detail_questions(self, col: str, unit: str | None):
        """Always-asked details of one mapped column; nothing here is ever suggested.

        Scale and sampling origin apply to readings only; the configuration has no such fields for attributes."""
        a = self.answers
        readings = self._kind() is ConceptKind.OBSERVATION
        if unit is not None and readings:
            yield Question(
                f"scale:{col}", f"Are the values in '{col}' scaled? Enter the factor that turns them into {unit}, "
                "or press Enter if they are not scaled.",
                "For example 0.1 for a column 'Activity x10' that stores MET multiplied by 10.",
                samples=self._shown(col), optional=True)
            if a.get(f"scale:{col}"):
                yield from self._basis_questions(
                    f"scale:{col}", f"the scale factor {a[f'scale:{col}']}", "data dictionary, column 'Activity x10'",
                    "the column name says x10")
        yield Question(
            f"error_codes:{col}", f"Does the source document error codes for '{col}'? Enter them separated by "
            "commas, or press Enter if there are none.",
            "For example 999 if the data dictionary says 999 means 'calculation error'. Such values are flagged "
            "and left empty; the original stays in raw_value.", samples=self._shown(col), optional=True)
        if a.get(f"error_codes:{col}"):
            yield Question(follow_up(f"error_codes:{col}", "evidence"), "Where are these error codes documented?",
                           "Error codes are only applied when documented, e.g. data dictionary, section 'LDL'.")
        if readings:
            yield from self._origin_questions(col)
        yield Question(
            f"required:{col}", f"Must every file contain the column '{col}'? (yes/no)",
            "Answer yes to stop ingestion when a file lacks it, no to continue without it.", choices=YES_NO)

    def _origin_questions(self, col: str):
        a = self.answers
        yield Question(
            f"sampling_origin:{col}", f"Were the readings in '{col}' recorded as measured (native), filled in between "
            "real readings (interpolated), or is this unknown?",
            "Answer native, interpolated or unknown. Unknown is recorded honestly as unknown.", choices=ORIGINS)
        if a.get(f"sampling_origin:{col}") in ("native", "interpolated"):
            yield from self._basis_questions(
                f"sampling_origin:{col}", f"that the readings are {a[f'sampling_origin:{col}']}",
                "device manual, section 'Export'", "the device exports each reading as it is taken")

    def _basis_questions(self, key: str, what: str, evidence_example: str, rationale_example: str):
        """Is <what> documented? Then where (documented), or why it is assumed (assumption)."""
        documented = follow_up(key, "documented")
        yield Question(
            documented, f"Is {what} documented by the data provider? (yes/no)",
            "Answer yes if a data dictionary, paper or the provider states it; no if it is your assumption.",
            choices=YES_NO)
        if self.answers.get(documented) == "yes":
            yield Question(follow_up(key, "evidence"), f"Where is {what} documented?",
                           f"For example: {evidence_example}.")
        elif self.answers.get(documented) == "no":
            yield Question(follow_up(key, "rationale"), f"Why do you assume {what}?",
                           f"For example: {rationale_example}.")

    def _validate(self, q: Question, value: str) -> None:
        if q.id == "source_name" and not re.fullmatch(_SOURCE_NAME_RE, value):
            raise AnswerError("The name must start with a lowercase letter and use only lowercase letters, digits "
                              "and underscores, e.g. my_study.")
        if q.id in ("participant_id_column", "timestamp_column") and value not in q.choices:
            raise AnswerError(f"'{value}' is not one of the columns: {', '.join(q.choices)}.")
        if q.id == "timestamp_format":
            samples = self._samples[self.answers["timestamp_column"]]
            parsed = _parse(samples, value)
            if samples and parsed.isna().all():
                raise AnswerError(f"None of the sample values match '{value}'.")
        if q.id == "timezone":
            self._validate_timezone(value)
        if q.choices == YES_NO and value not in YES_NO:
            raise AnswerError("Please answer yes or no.")
        if q.choices == ORIGINS and value not in ORIGINS:
            raise AnswerError("Please answer native, interpolated or unknown.")
        kind = q.id.split(":")[0]
        if kind == "scale" and value:
            try:
                factor = float(value)
            except ValueError as exc:
                raise AnswerError(f"'{value}' is not a number; enter a positive factor such as 0.1.") from exc
            if not (math.isfinite(factor) and factor > 0):
                raise AnswerError("The factor must be a positive number, such as 0.1.")
        if kind == "error_codes" and value:
            self._error_codes(q.id.split(":", 1)[1], value)
        if q.id == "table_kind" and value not in q.choices:
            raise AnswerError(f"Please answer {READINGS} or {PARTICIPANTS}.")
        if q.id == "table_kind" and value == READINGS and len(self.columns) < 3:
            raise AnswerError("A readings file needs a participant ID, a timestamp and at least one value column; "
                              f"this file has only {len(self.columns)} columns.")
        if q.id.startswith("map_column:") and value:
            self._validate_concept(q.id.split(":", 1)[1], value)
        if q.id.startswith("unit:"):
            self._validate_unit(self.answers[f"map_column:{q.id[len('unit:'):]}"], value)
        if q.id.startswith("map_column:") and not value and q.id == f"map_column:{self._value_columns()[-1]}":
            if not any(self.answers.get(f"map_column:{c}") for c in self._value_columns()[:-1]):
                raise AnswerError("Map at least one column to a concept; otherwise there is nothing to ingest.")

    def _validate_concept(self, col: str, concept_id: str) -> None:
        if concept_id not in self.concepts:
            raise AnswerError(f"'{concept_id}' is not a known concept.")
        kind = self.concepts.get(concept_id).kind
        if kind is not self._kind():
            if kind is ConceptKind.ATTRIBUTE:
                raise AnswerError(f"'{concept_id}' is a participant fact, but this file records readings over time; "
                                  "choose a measurement concept.")
            raise AnswerError(f"'{concept_id}' is a measurement over time, but this file holds facts about each "
                              "participant; choose a participant concept.")
        if kind is ConceptKind.ATTRIBUTE:
            for other in self._value_columns():
                if other != col and self.answers.get(f"map_column:{other}") == concept_id:
                    raise AnswerError(f"'{concept_id}' is already mapped from column '{other}'.")

    def _error_codes(self, col: str, text: str) -> list:
        """Codes from a comma-separated answer; numbers for numeric or ordinal concepts."""
        codes = [c.strip() for c in text.split(",") if c.strip()]
        if not codes:
            raise AnswerError("Enter at least one error code, or press Enter if there are none.")
        concept = self.concepts.get(self.answers[f"map_column:{col}"])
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
        concept = self.concepts.get(concept_id)
        try:
            concept.factor_to_canonical(unit)
        except ConceptError as exc:
            raise AnswerError(f"'{unit}' cannot be converted to {concept.canonical_unit}, the unit {concept_id} "
                              "is stored in. Check the unit or the concept.") from exc

    def _validate_timezone(self, value: str) -> None:
        samples = self._samples[self.answers["timestamp_column"]]
        with_offset = any(_has_offset(v) for v in samples)
        if with_offset and not all(_has_offset(v) for v in samples):
            raise AnswerError("Some sample times carry a UTC offset and others do not. Ingestion cannot mix them; "
                              "the file needs to be cleaned or split first.")
        if value == OFFSETS:
            if samples and not with_offset:
                raise AnswerError("The sample times carry no UTC offset; give a timezone name or 'local'.")
            return
        if with_offset:
            raise AnswerError(f"The sample times already carry UTC offsets; answer '{OFFSETS}'.")
        if value == LOCAL:
            return
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise AnswerError(f"'{value}' is not a known timezone name (e.g. Europe/Berlin).") from exc
        if value not in available_timezones():
            raise AnswerError(f"'{value}' is not a known timezone name (e.g. Europe/Berlin).")

    # ----------------------------------------------------------------- suggestions
    def _shown(self, column: str | None) -> tuple[str, ...]:
        return tuple(self._samples.get(column, [])[:SHOWN_SAMPLES]) if column else ()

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
        """The one measurement concept whose ID fits the column name; None if nothing or several fit equally.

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
        pid = self.answers.get("participant_id_column")
        ids = self._samples.get(pid, [])
        if len(set(ids)) < len(ids):
            return READINGS
        if self._suggest_timestamp_column(tuple(c for c in self.columns if c != pid)):
            return None  # different IDs, but a column looks like time: the analyst must say which it is
        return PARTICIPANTS if len(ids) >= 2 else None

    def _kind(self) -> ConceptKind:
        return ConceptKind.ATTRIBUTE if self.answers.get("table_kind") == PARTICIPANTS else ConceptKind.OBSERVATION

    def _value_columns(self) -> list[str]:
        """Columns left to map: all but the participant ID and, for readings, the timestamp."""
        used = {self.answers.get("participant_id_column"), self.answers.get("timestamp_column")}
        return [c for c in self.columns if c not in used]

    def _kind_concepts(self, column: str | None = None) -> tuple[str, ...]:
        """Concepts of this file's kind; a participant concept already mapped from another column is left out."""
        kind = self._kind()
        used = set()
        if kind is ConceptKind.ATTRIBUTE:
            used = {self.answers.get(f"map_column:{c}") for c in self._value_columns() if c != column}
        return tuple(sorted(c.id for c in self.concepts.concepts.values() if c.kind is kind and c.id not in used))

    # ----------------------------------------------------------------- rendering
    def to_mapping(self) -> dict[str, Any]:
        """The source configuration as a mapping. Contains column names and answers only, never sample values."""
        if self.question is not None:
            raise AnswerError(f"Not finished: '{self.question.prompt}' is still unanswered.")
        a = self.answers
        assumptions: dict[str, Any] = {}
        flags: dict[str, Any] = {}
        table: dict[str, Any] = {
            "name": snake(self.path.stem),
            "files": {"path": self.path.name},
            "participant_id": {"from": "column", "column": [a["participant_id_column"]]},
        }
        if self._kind() is ConceptKind.ATTRIBUTE:
            table["attributes"] = [self._attribute(col, flags) for col in self._value_columns()
                                   if a.get(f"map_column:{col}")]
            return self._config(None, table, assumptions, flags)
        tz = a["timezone"]
        timestamp: dict[str, Any] = {"column": [a["timestamp_column"]], "format": a["timestamp_format"]}
        if tz not in (OFFSETS, LOCAL):
            timestamp["assume_timezone"] = tz
            timestamp.update(self._basis("timezone", TIMEZONE_ASSUMPTION_ID,
                                         f"Timestamps are local clock time in {tz}.", assumptions))
        observations, stream_ids = [], set()
        for col in self._value_columns():
            concept = a.get(f"map_column:{col}")
            if not concept:
                continue
            stream_id, n = snake(col), 1
            while stream_id in stream_ids:  # e.g. 'Heart Rate' and 'heart_rate'
                n += 1
                stream_id = f"{snake(col)}_{n}"
            stream_ids.add(stream_id)
            obs: dict[str, Any] = {"stream_id": stream_id, "concept": concept, "column": [col]}
            if f"unit:{col}" in a:
                obs["unit"] = a[f"unit:{col}"]
            if a.get(f"scale:{col}"):
                factor = float(a[f"scale:{col}"])
                obs["scale"] = {"factor": factor, **self._basis(
                    f"scale:{col}", f"A-{stream_id.upper()}-SCALE",
                    f"Values in '{col}' multiplied by {factor:g} give {obs['unit']}.", assumptions)}
            obs.update(self._error_code_rules(col, stream_id, flags))
            origin = a[f"sampling_origin:{col}"]
            if origin != "unknown":
                obs["sampling_origin"] = {"value": origin, **self._basis(
                    f"sampling_origin:{col}", f"A-{stream_id.upper()}-ORIGIN",
                    f"Readings in '{col}' are {origin}.", assumptions)}
            if a[f"required:{col}"] == "yes":
                obs["required"] = True
            observations.append(obs)
        table.update(timestamp=timestamp, observations=observations)
        return self._config(None if tz == LOCAL else "UTC", table, assumptions, flags)

    def _attribute(self, col: str, flags: dict[str, Any]) -> dict[str, Any]:
        concept = self.answers[f"map_column:{col}"]
        attribute: dict[str, Any] = {"concept": concept, "column": [col]}
        if f"unit:{col}" in self.answers:
            attribute["unit"] = self.answers[f"unit:{col}"]
        attribute.update(self._error_code_rules(col, concept, flags))
        if self.answers[f"required:{col}"] == "yes":
            attribute["required"] = True
        return attribute

    def _error_code_rules(self, col: str, name: str, flags: dict[str, Any]) -> dict[str, Any]:
        """A rule flagging documented error codes (registered in ``flags``), or nothing if there are none."""
        if not self.answers.get(f"error_codes:{col}"):
            return {}
        codes = self._error_codes(col, self.answers[f"error_codes:{col}"])
        flag = f"documented_error_code_{name}"
        flags[flag] = {"category": "documented_issue", "action": "set_null",
                       "description": f"Value documented by the source as an error code in '{col}'.",
                       "evidence": self.answers[follow_up(f"error_codes:{col}", "evidence")]}
        return {"rules": [{"when": {"equals": codes[0]} if len(codes) == 1 else {"in": codes}, "flag": flag}]}

    def _config(self, output_timezone: str | None, table: dict[str, Any], assumptions: dict[str, Any],
                flags: dict[str, Any]) -> dict[str, Any]:
        config: dict[str, Any] = {
            "source": self.answers["source_name"],
            "version": "1.0",
            "temporal": {"output_timezone": output_timezone, "date_shifted": self.answers["date_shifted"] == "yes"},
        }
        annotations = {k: v for k, v in (("assumptions", assumptions), ("flags", flags)) if v}
        if annotations:
            config["annotations"] = annotations
        config["tables"] = [table]
        return config

    def _basis(self, key: str, assumption_id: str, statement: str, assumptions: dict[str, Any]) -> dict[str, Any]:
        """Configuration fields justifying an answer; an assumption is also added to ``assumptions``."""
        if self.answers[follow_up(key, "documented")] == "yes":
            return {"basis": "documented", "evidence": self.answers[follow_up(key, "evidence")]}
        assumptions[assumption_id] = {"statement": statement, "rationale": self.answers[follow_up(key, "rationale")]}
        return {"basis": "assumption", "assumption_ids": [assumption_id]}

    def to_yaml(self) -> str:
        header = ("# Source configuration created with `pghd-ready new-source`.\n"
                  "# Review every value before use; it contains column names and your answers only.\n")
        return header + yaml.safe_dump(self.to_mapping(), sort_keys=False, allow_unicode=True)
