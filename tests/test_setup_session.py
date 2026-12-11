"""The setup session behind `pghd-ready new-source`, driven with scripted analyst answers. Fictional data only."""

import io

import pytest
import yaml

from pghd_ready import cli
from pghd_ready.core.concepts import ConceptRegistry
from pghd_ready.core.config import SourceConfig
from pghd_ready.core.ingest import ingest_source
from pghd_ready.core.setup_session import AnswerError, SetupSession

import synthetic_sources as syn

CSV = (
    "participant,time,HR,Glucose\n"
    "1,2024-03-01 08:00:00,72,101\n"
    "1,2024-03-01 08:05:00,75,99\n"
    "2,2024-03-01 08:00:00,70,110\n"
)


@pytest.fixture
def concepts():
    return ConceptRegistry.from_yaml_files(syn.CONCEPT_FILES)


@pytest.fixture
def source_file(tmp_path):
    path = tmp_path / "raw" / "readings.csv"
    path.parent.mkdir()
    path.write_text(CSV, encoding="utf-8")
    return path


def run(session, answers):
    """Answer every question: a scripted answer by question id, otherwise accept the suggestion (Enter)."""
    asked = []
    while session.question is not None:
        q = session.question
        asked.append(q)
        session.answer(answers.get(q.id, ""))
    return asked


BASIC = {"timezone": "local", "map_column:HR": "heart_rate", "unit:HR": "/min",
         "map_column:Glucose": "glucose_interstitial", "unit:Glucose": "mg/dL"}


def test_accepting_suggestions_produces_a_configuration_that_ingests(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, BASIC)
    config = SourceConfig.from_mapping(yaml.safe_load(session.to_yaml()))
    result = ingest_source(config, source_file.parent, concepts)
    obs = result.observations
    assert sorted(obs["stream_id"].unique()) == ["glucose", "hr"]
    assert len(obs) == 6
    assert sorted(obs["participant_id"].unique()) == ["readings:1", "readings:2"]


def test_suggestions_come_with_sample_values_and_can_be_corrected(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    asked = {q.id: q for q in run(session, {**BASIC, "timestamp_format": "ISO8601"})}
    assert asked["participant_id_column"].suggestion == "participant"
    assert asked["timestamp_column"].suggestion == "time"
    assert asked["timestamp_format"].suggestion == "%Y-%m-%d %H:%M:%S"
    assert asked["timestamp_format"].samples == ("2024-03-01 08:00:00", "2024-03-01 08:05:00", "2024-03-01 08:00:00")
    assert asked["map_column:HR"].samples == ("72", "75", "70")
    table = session.to_mapping()["tables"][0]
    assert table["timestamp"]["format"] == "ISO8601"
    assert table["participant_id"] == {"from": "column", "column": ["participant"]}


def test_day_first_or_month_first_dates_are_not_guessed(tmp_path, concepts):
    path = tmp_path / "ambiguous.csv"
    path.write_text("subject,when,HR\nA,03/04/2024 08:00,70\nA,05/04/2024 08:00,71\n", encoding="utf-8")
    session = SetupSession.start(path, concepts)
    asked = {q.id: q for q in run(session, {**BASIC, "timestamp_column": "when", "timestamp_format": "%d/%m/%Y %H:%M"})}
    assert asked["participant_id_column"].suggestion == "subject"
    assert asked["timestamp_format"].suggestion is None


def test_wrong_answers_are_refused_with_a_plain_reason(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    with pytest.raises(AnswerError, match="lowercase"):
        session.answer("My Study")
    session.answer("")  # accept the suggested name
    with pytest.raises(AnswerError, match="not one of the columns"):
        session.answer("nope")
    session.answer("")
    session.answer("")
    with pytest.raises(AnswerError, match="None of the sample values"):
        session.answer("%d.%m.%Y %H:%M")
    session.answer("")
    assert session.question.id == "timezone"
    with pytest.raises(AnswerError, match="not a known timezone"):
        session.answer("Mars/Olympus")
    with pytest.raises(AnswerError, match="carry no UTC offset"):
        session.answer("offset")
    session.answer("local")
    with pytest.raises(AnswerError, match="not a known measurement concept"):
        session.answer("body_weight")


def _ingest(session, source_file, concepts):
    config = SourceConfig.from_mapping(yaml.safe_load(session.to_yaml()))
    return ingest_source(config, source_file.parent, concepts).observations


def test_timezone_is_always_asked_without_a_suggestion(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    asked = {q.id: q for q in run(session, BASIC)}
    assert asked["timezone"].suggestion is None
    assert session.to_mapping()["temporal"]["output_timezone"] is None  # 'local': kept as clock time
    assert "assume_timezone" not in session.to_mapping()["tables"][0]["timestamp"]


@pytest.mark.parametrize("documented", ["yes", "no"])
def test_a_named_timezone_records_its_evidence_or_assumption(source_file, concepts, documented):
    session = SetupSession.start(source_file, concepts)
    run(session, {**BASIC, "timezone": "Europe/Berlin", "timezone_documented": documented,
                  "timezone_evidence": "Data dictionary, section 'Time'",
                  "timezone_rationale": "Single study site in Berlin"})
    config = session.to_mapping()
    ts = config["tables"][0]["timestamp"]
    assert ts["assume_timezone"] == "Europe/Berlin" and config["temporal"]["output_timezone"] == "UTC"
    if documented == "yes":
        assert ts["evidence"] == "Data dictionary, section 'Time'" and "annotations" not in config
    else:
        assert ts["assumption_ids"] == ["A-TZ-01"]
        assert config["annotations"]["assumptions"]["A-TZ-01"]["rationale"] == "Single study site in Berlin"
    obs = _ingest(session, source_file, concepts)
    assert str(obs["timestamp"].min()) == "2024-03-01 07:00:00+00:00"  # 08:00 Berlin (CET) is 07:00 UTC


def test_times_with_their_own_offsets(tmp_path, concepts):
    path = tmp_path / "app.csv"
    path.write_text("user,recorded_at,HR\n7,2024-03-01T08:00:00+01:00,70\n7,2024-03-01T08:05:00+01:00,71\n",
                    encoding="utf-8")
    session = SetupSession.start(path, concepts)
    asked = {q.id: q for q in run(session, {**BASIC, "timezone": "offset", "map_column:Glucose": ""})}
    assert asked["timestamp_column"].suggestion == "recorded_at"
    assert asked["participant_id_column"].suggestion == "user"
    with pytest.raises(AnswerError, match="already carry UTC offsets"):
        fresh = SetupSession.start(path, concepts)
        run(fresh, {**BASIC, "timezone": "local"})
    obs = _ingest(session, path, concepts)
    assert str(obs["timestamp"].min()) == "2024-03-01 07:00:00+00:00"


def test_saved_configuration_contains_no_sample_values(tmp_path, concepts):
    path = tmp_path / "private.csv"
    path.write_text("participant,time,HR\nsecret-id-981,2024-03-01 08:00:00,187\n", encoding="utf-8")
    session = SetupSession.start(path, concepts)
    asked = {q.id: q for q in run(session, BASIC)}
    assert "secret-id-981" in asked["participant_id_column"].samples  # shown on screen only
    text = session.to_yaml()
    for value in ("secret-id-981", "187", "2024-03-01"):
        assert value not in text


def test_at_least_one_column_must_be_mapped(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    with pytest.raises(AnswerError, match="Map at least one column"):
        run(session, {"timezone": "local", "map_column:HR": "skip", "map_column:Glucose": "skip"})


def test_unfinished_session_cannot_be_rendered(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    with pytest.raises(AnswerError, match="still unanswered"):
        session.to_yaml()


# ---------------------------------------------------------------------------- the new-source command
ANSWERS = ["", "", "", "", "local", "heart_rate", "/min", "glucose_interstitial", "mg/dL"]


def _new_source(monkeypatch, lines, *args):
    monkeypatch.setattr("sys.stdin", io.StringIO("".join(f"{line}\n" for line in lines)))
    return cli.main(["new-source", *args])


def test_command_saves_a_configuration_that_ingests(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    concept_args = ["--concepts", *map(str, syn.CONCEPT_FILES)]
    assert _new_source(monkeypatch, ANSWERS + [""], str(source_file), *concept_args) == 0
    saved = tmp_path / "configs" / "sources" / "readings.yaml"
    assert saved.is_file()
    out = capsys.readouterr().out
    assert "Which column holds the participant ID?" in out and "72, 75, 70" in out
    assert cli.main(["ingest", "--source", str(saved), *concept_args, "--data-root", str(source_file.parent),
                     "--out", str(tmp_path / "out")]) == 0


def test_command_never_overwrites_an_existing_file(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    existing = tmp_path / "keep.yaml"
    existing.write_text("original\n", encoding="utf-8")
    concept_args = ["--concepts", *map(str, syn.CONCEPT_FILES)]
    assert _new_source(monkeypatch, ANSWERS, str(source_file), *concept_args, "--out", str(existing)) == 1
    assert "already exists" in capsys.readouterr().err
    # at the save prompt, an existing path is refused and another one asked for
    assert _new_source(monkeypatch, ANSWERS + [str(existing), "new.yaml"], str(source_file), *concept_args) == 0
    assert existing.read_text(encoding="utf-8") == "original\n"
    assert (tmp_path / "new.yaml").is_file()


def test_command_explains_a_refused_answer_and_asks_again(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    lines = ["Bad Name"] + ANSWERS + [""]
    assert _new_source(monkeypatch, lines, str(source_file), "--concepts", *map(str, syn.CONCEPT_FILES)) == 0
    assert "must start with a lowercase letter" in capsys.readouterr().out


def test_command_saves_nothing_when_input_ends_early(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert _new_source(monkeypatch, ANSWERS[:3], str(source_file), "--concepts", *map(str, syn.CONCEPT_FILES)) == 1
    assert "Nothing was saved" in capsys.readouterr().err
    assert not (tmp_path / "configs").exists()


# ---------------------------------------------------------------------------- review findings
def _write(tmp_path, text, name="s.csv"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_columns_with_the_same_generated_stream_name_stay_distinct(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,Heart Rate,heart_rate\n1,2024-03-01 08:00:00,70,71\n")
    session = SetupSession.start(path, concepts)
    run(session, {**BASIC, "map_column:Heart Rate": "heart_rate", "unit:Heart Rate": "/min",
                  "map_column:heart_rate": "heart_rate", "unit:heart_rate": "/min"})
    config = SourceConfig.from_mapping(session.to_mapping())
    assert [o.stream_id for o in config.tables[0].observations] == ["heart_rate", "heart_rate_2"]


def test_an_invalid_timestamp_format_is_refused_not_a_crash(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    for _ in range(3):
        session.answer("")
    with pytest.raises(AnswerError, match="not a valid"):
        session.answer("%Q")


def test_an_invalid_timestamp_format_is_refused_without_samples(tmp_path, concepts):
    session = SetupSession.start(_write(tmp_path, "participant,time,HR\n1,,70\n"), concepts)
    for _ in range(3):
        session.answer("")
    assert session.question.id == "timestamp_format" and session.question.suggestion is None
    with pytest.raises(AnswerError, match="not a valid"):
        session.answer("%Q")


def test_sample_times_mixing_offsets_and_no_offsets_are_explained(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,HR\n1,2024-03-01T08:00:00+01:00,70\n1,2024-03-01T08:05:00,71\n")
    session = SetupSession.start(path, concepts)
    for _ in range(4):
        session.answer("" if session.question.suggestion else "ISO8601")
    for answer in ("offset", "local", "Europe/Berlin"):
        with pytest.raises(AnswerError, match="mix"):
            session.answer(answer)


@pytest.mark.parametrize("text, reason", [
    ("participant,time\n1,2024-03-01 08:00:00\n", "only"),
    ("participant,time,,HR\n1,2024-03-01 08:00:00,x,70\n", "no name"),
    ("participant,time,value,Value\n1,2024-03-01 08:00:00,1,2\n", "repeated"),
])
def test_files_the_wizard_cannot_map_are_refused_up_front(tmp_path, concepts, text, reason):
    from pghd_ready.core.setup_session import SetupError
    path = _write(tmp_path, text)
    with pytest.raises(SetupError, match=reason):
        session = SetupSession.start(path, concepts)
        run(session, {**BASIC, "participant_id_column": "participant", "timestamp_column": "time"})


def test_only_csv_files_are_accepted_for_now(tmp_path, concepts, monkeypatch, capsys):
    path = _write(tmp_path, "not really a workbook", name="s.xlsx")
    assert _new_source(monkeypatch, [], str(path), "--concepts", *map(str, syn.CONCEPT_FILES)) == 1
    assert "only CSV" in capsys.readouterr().err


# ---------------------------------------------------------------------------- default concept registries
GLUCOSE_ANSWERS = ["", "", "", "", "local", "heart_rate", "/min", "glucose_interstitial", "mg/dL", ""]


def test_without_concepts_the_shared_and_all_condition_registries_are_used(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)  # no configs/ here: the toolkit's own registries are used
    # CI installs the package (not editable), so point at the checkout explicitly rather than rely on install layout
    monkeypatch.setattr(cli, "TOOLKIT_ROOT", syn.REPO_ROOT)
    assert _new_source(monkeypatch, GLUCOSE_ANSWERS, str(source_file)) == 0
    out = capsys.readouterr().out
    assert "shared.yaml" in out and "cardiometabolic.yaml" in out  # the loaded files are listed
    saved = yaml.safe_load((tmp_path / "configs" / "sources" / "readings.yaml").read_text(encoding="utf-8"))
    assert [o["concept"] for o in saved["tables"][0]["observations"]] == ["heart_rate", "glucose_interstitial"]


def test_registries_in_the_current_folder_take_precedence(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "configs" / "concepts").mkdir(parents=True)
    (tmp_path / "configs" / "conditions").mkdir()
    (tmp_path / "configs" / "concepts" / "shared.yaml").write_text(
        "concepts:\n  heart_rate: {kind: observation, value_type: numeric, canonical_unit: /min, description: HR}\n",
        encoding="utf-8")
    (tmp_path / "configs" / "conditions" / "study.yaml").write_text(
        "concepts:\n  blood_ketone: {kind: observation, value_type: numeric, canonical_unit: mmol/L, "
        "description: Ketone}\n", encoding="utf-8")
    answers = ["", "", "", "", "local", "heart_rate", "/min", "blood_ketone", "mmol/L", ""]
    assert _new_source(monkeypatch, answers, str(source_file)) == 0
    assert "study.yaml" in capsys.readouterr().out


def test_missing_default_registries_are_explained(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "TOOLKIT_ROOT", tmp_path / "elsewhere")
    assert _new_source(monkeypatch, [], str(source_file)) == 1
    assert "--concepts" in capsys.readouterr().err


# ---------------------------------------------------------------------------- concept and unit suggestions
def _mapping_questions(tmp_path, concepts, header, answers=None):
    """Asked map_column/unit questions for a file with participant, time and the given measurement headers.

    A last column, Extra, is always mapped so that the others may be skipped."""
    values = ",".join("1" for _ in header)
    path = _write(tmp_path, f"participant,time,{','.join(header)},Extra\n1,2024-03-01 08:00:00,{values},1\n")
    session = SetupSession.start(path, concepts)
    answers = {"timezone": "local", **{f"map_column:{h}": "skip" for h in header},
               "map_column:Extra": "heart_rate", "unit:Extra": "/min", **(answers or {})}
    return session, {q.id: q for q in run(session, answers)}


@pytest.mark.parametrize("header, concept", [
    ("HR", "heart_rate"),
    ("Heart Rate", "heart_rate"),
    ("Glucose (mg/dL)", "glucose_interstitial"),
    ("Steps", "step_count"),
    ("Intensity", "activity_intensity_level"),
    ("Activity", None),  # several activity concepts fit equally well: no guess
    ("Sensor A", None),
    ("Minutes", None),   # words of a concept description are not enough
    ("Monitor", None),
    ("Count", None),     # one generic word is not enough
    ("Rate", None),
])
def test_a_concept_is_suggested_only_when_one_clearly_fits(tmp_path, concepts, header, concept):
    _, asked = _mapping_questions(tmp_path, concepts, [header])
    q = asked[f"map_column:{header}"]
    assert q.suggestion == concept
    if concept:
        assert concepts.get(concept).description in q.suggestion_detail
    else:
        assert q.suggestion_detail is None


def test_a_suggested_concept_can_be_accepted_corrected_or_skipped(tmp_path, concepts):
    session, _ = _mapping_questions(
        tmp_path, concepts, ["HR", "Glucose", "Steps"],
        {"map_column:HR": "", "unit:HR": "/min",  # Enter accepts heart_rate
         "map_column:Glucose": "glucose_interstitial", "unit:Glucose": "mg/dL",
         "map_column:Steps": "skip"})
    observations = session.to_mapping()["tables"][0]["observations"]
    assert [(o["column"], o["concept"]) for o in observations] == [(["HR"], "heart_rate"),
                                                                   (["Glucose"], "glucose_interstitial"),
                                                                   (["Extra"], "heart_rate")]


@pytest.mark.parametrize("header, unit", [
    ("Glucose (mmol/L)", "mmol/L"),
    ("Glucose [mg/dl]", "mg/dL"),
    ("HR (bpm)", "/min"),
    ("Glucose", None),            # the header states no unit
    ("Glucose (fasting)", None),  # bracketed text that is not a known unit
    ("Glucose (1)", None),        # a label, not a unit
    ("HR (min)", None),           # a known unit the concept cannot be converted from
    ("HR (m)", None),             # ambiguous: minutes or metres
])
def test_a_unit_is_suggested_only_from_the_header(tmp_path, concepts, header, unit):
    concept = "heart_rate" if header.startswith("HR") else "glucose_interstitial"
    unit_answer = unit or ("/min" if concept == "heart_rate" else "mg/dL")
    _, asked = _mapping_questions(tmp_path, concepts, [header],
                                  {f"map_column:{header}": concept, f"unit:{header}": unit_answer})
    assert asked[f"unit:{header}"].suggestion == unit


def test_unknown_and_unconvertible_units_are_refused_and_can_be_re_entered(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,HR\n1,2024-03-01 08:00:00,70\n")
    session = SetupSession.start(path, concepts)
    run(session, {"timezone": "local", "map_column:HR": "heart_rate", "unit:HR": "/min"})
    session.answers.pop("unit:HR")  # back at the unit question
    assert session.question.id == "unit:HR"
    with pytest.raises(AnswerError, match="not a unit the toolkit knows.*/min"):
        session.answer("bpm")
    with pytest.raises(AnswerError, match="cannot be converted"):
        session.answer("mg/dL")
    session.answer("/min")
    assert session.question is None


def test_command_shows_the_suggested_concept_description(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    answers = ["", "", "", "", "local", "", "/min", "", "mg/dL", ""]  # Enter accepts both concept suggestions
    assert _new_source(monkeypatch, answers, str(source_file), "--concepts", *map(str, syn.CONCEPT_FILES)) == 0
    out = capsys.readouterr().out
    assert "Heart rate in beats per minute" in out
    assert "press Enter to map 'HR' to heart_rate, or type 'skip'" in out
