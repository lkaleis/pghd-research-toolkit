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

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import pandas as pd
import yaml

from .concepts import ConceptKind, ConceptRegistry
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
    optional: bool = False  # an empty answer without a suggestion is allowed (e.g. skip a column)


def snake(text: str) -> str:
    """Lower_snake_case form of a file or column name, used for generated identifiers."""
    s = re.sub(r"[^0-9a-z]+", "_", str(text).casefold()).strip("_")
    return s if re.fullmatch(_SOURCE_NAME_RE, s or "") else f"x_{s}".rstrip("_")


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
        if len(columns) < 3:
            raise SetupError(f"{path.name}: the file has only {len(columns)} column(s); it needs a participant ID, "
                             "a timestamp and at least one measurement column.")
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
        if not value:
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
            yield Question(
                "timezone_documented", f"Is the timezone {a['timezone']} documented by the data provider? (yes/no)",
                "Answer yes if a data dictionary, paper or the provider states it; no if it is your assumption.",
                choices=("yes", "no"))
            if a.get("timezone_documented") == "yes":
                yield Question("timezone_evidence", "Where is the timezone documented?",
                               "For example: data dictionary, section 'Timestamps'.")
            elif a.get("timezone_documented") == "no":
                yield Question("timezone_rationale", "Why do you assume this timezone?",
                               "For example: all participants were recruited at one site in Berlin.")
        for col in self._measurement_columns():
            yield Question(
                f"map_column:{col}", f"Which concept does column '{col}' measure?",
                "Enter a concept ID, or press Enter to leave the column out.",
                samples=self._shown(col), choices=self._observation_concepts(), optional=True)
            concept = a.get(f"map_column:{col}")
            if concept and self.concepts.get(concept).canonical_unit is not None:
                yield Question(f"unit:{col}", f"Which unit is '{col}' recorded in?",
                               "Use a UCUM unit code, e.g. mg/dL, /min or kg.", samples=self._shown(col))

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
        if q.id == "timezone_documented" and value not in q.choices:
            raise AnswerError("Please answer yes or no.")
        if q.id.startswith("map_column:") and value:
            if value not in self.concepts or self.concepts.get(value).kind is not ConceptKind.OBSERVATION:
                raise AnswerError(f"'{value}' is not a known measurement concept.")
        if q.id.startswith("map_column:") and not value and q.id == f"map_column:{self._measurement_columns()[-1]}":
            if not any(self.answers.get(f"map_column:{c}") for c in self._measurement_columns()[:-1]):
                raise AnswerError("Map at least one column to a concept; otherwise there is nothing to ingest.")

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

    def _measurement_columns(self) -> list[str]:
        used = {self.answers.get("participant_id_column"), self.answers.get("timestamp_column")}
        return [c for c in self.columns if c not in used]

    def _observation_concepts(self) -> tuple[str, ...]:
        return tuple(sorted(c.id for c in self.concepts.concepts.values() if c.kind is ConceptKind.OBSERVATION))

    # ----------------------------------------------------------------- rendering
    def to_mapping(self) -> dict[str, Any]:
        """The source configuration as a mapping. Contains column names and answers only, never sample values."""
        if self.question is not None:
            raise AnswerError(f"Not finished: '{self.question.prompt}' is still unanswered.")
        a = self.answers
        tz = a["timezone"]
        timestamp: dict[str, Any] = {"column": [a["timestamp_column"]], "format": a["timestamp_format"]}
        annotations: dict[str, Any] = {}
        if tz not in (OFFSETS, LOCAL):
            timestamp["assume_timezone"] = tz
            if a["timezone_documented"] == "yes":
                timestamp.update(basis="documented", evidence=a["timezone_evidence"])
            else:
                timestamp.update(basis="assumption", assumption_ids=[TIMEZONE_ASSUMPTION_ID])
                annotations = {"assumptions": {TIMEZONE_ASSUMPTION_ID: {
                    "statement": f"Timestamps are local clock time in {tz}.",
                    "rationale": a["timezone_rationale"]}}}
        observations, stream_ids = [], set()
        for col in self._measurement_columns():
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
            observations.append(obs)
        config: dict[str, Any] = {
            "source": a["source_name"],
            "version": "1.0",
            "temporal": {"output_timezone": None if tz == LOCAL else "UTC"},
        }
        if annotations:
            config["annotations"] = annotations
        config["tables"] = [{
            "name": snake(self.path.stem),
            "files": {"path": self.path.name},
            "participant_id": {"from": "column", "column": [a["participant_id_column"]]},
            "timestamp": timestamp,
            "observations": observations,
        }]
        return config

    def to_yaml(self) -> str:
        header = ("# Source configuration created with `pghd-ready new-source`.\n"
                  "# Review every value before use; it contains column names and your answers only.\n")
        return header + yaml.safe_dump(self.to_mapping(), sort_keys=False, allow_unicode=True)
