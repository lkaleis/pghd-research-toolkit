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


# Answers to always-asked questions that tests do not care about (by question id prefix).
NEUTRAL = {"date_shifted": "no", "sampling_origin": "unknown", "required": "no", "table_kind": "readings"}


def run(session, answers):
    """Answer every question: a scripted answer by question id, else accept the suggestion (Enter), else a
    neutral answer to always-asked questions, else leave an optional detail out (Enter)."""
    asked = []
    while session.question is not None:
        q = session.question
        asked.append(q)
        default = "" if q.suggestion is not None else NEUTRAL.get(q.id.split(":")[0], "")
        session.answer(answers.get(q.id, default))
    return asked


def column(concept, unit):
    """Typed answers for one mapped column: concept, unit, no scaling, no error codes, origin unknown, not required."""
    return [concept, unit, "", "", "unknown", "no"]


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
    session.answer("")  # participant ID
    session.answer("")  # readings
    session.answer("")  # timestamp column
    with pytest.raises(AnswerError, match="None of the sample values"):
        session.answer("%d.%m.%Y %H:%M")
    session.answer("")
    assert session.question.id == "timezone"
    with pytest.raises(AnswerError, match="not a known timezone"):
        session.answer("Mars/Olympus")
    with pytest.raises(AnswerError, match="carry no UTC offset"):
        session.answer("offset")
    session.answer("local")
    session.answer("no")  # dates not shifted
    with pytest.raises(AnswerError, match="participant fact"):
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
ANSWERS = ["", "", "", "", "", "local", "no", *column("heart_rate", "/min"), *column("glucose_interstitial", "mg/dL")]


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
    for _ in range(4):  # name, participant ID, kind of file, timestamp column
        session.answer("")
    with pytest.raises(AnswerError, match="not a valid"):
        session.answer("%Q")


def test_an_invalid_timestamp_format_is_refused_without_samples(tmp_path, concepts):
    session = SetupSession.start(_write(tmp_path, "participant,time,HR\n1,,70\n"), concepts)
    for answer in ("", "", "readings", ""):  # one row: the kind of file cannot be suggested
        session.answer(answer)
    assert session.question.id == "timestamp_format" and session.question.suggestion is None
    with pytest.raises(AnswerError, match="not a valid"):
        session.answer("%Q")


def test_sample_times_mixing_offsets_and_no_offsets_are_explained(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,HR\n1,2024-03-01T08:00:00+01:00,70\n1,2024-03-01T08:05:00,71\n")
    session = SetupSession.start(path, concepts)
    for _ in range(5):
        session.answer("" if session.question.suggestion else "ISO8601")
    for answer in ("offset", "local", "Europe/Berlin"):
        with pytest.raises(AnswerError, match="mix"):
            session.answer(answer)


@pytest.mark.parametrize("text, reason", [
    ("participant\n1\n", "only"),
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
GLUCOSE_ANSWERS = ANSWERS + [""]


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
    answers = ["", "", "", "", "", "local", "no", *column("heart_rate", "/min"), *column("blood_ketone", "mmol/L"), ""]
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
    answers = ["", "", "", "", "", "local", "no", *column("", "/min"), *column("", "mg/dL"), ""]  # Enter accepts both
    assert _new_source(monkeypatch, answers, str(source_file), "--concepts", *map(str, syn.CONCEPT_FILES)) == 0
    out = capsys.readouterr().out
    assert "Heart rate in beats per minute" in out
    assert "press Enter to map 'HR' to heart_rate, or type 'skip'" in out


# ---------------------------------------------------------------------------- always-asked details
ACTIVITY_CSV = "participant,time,Activity x10,LDL\n1,2024-03-01 08:00:00,25,120\n1,2024-03-01 08:05:00,10,999\n"
ACTIVITY = {"timezone": "local", "map_column:Activity x10": "physical_activity_met", "unit:Activity x10": "{MET}",
            "map_column:LDL": "heart_rate", "unit:LDL": "/min"}  # LDL stands in for any numeric column


def _activity(tmp_path, concepts, answers):
    path = _write(tmp_path, ACTIVITY_CSV)
    session = SetupSession.start(path, concepts)
    asked = {q.id: q for q in run(session, {**ACTIVITY, **answers})}
    config = SourceConfig.from_mapping(yaml.safe_load(session.to_yaml()))
    return asked, session.to_mapping(), ingest_source(config, path.parent, concepts)


def test_always_asked_questions_never_show_a_suggestion(tmp_path, concepts):
    asked, _, _ = _activity(tmp_path, concepts, {
        "scale:Activity x10": "0.1", "scale_documented:Activity x10": "yes", "scale_evidence:Activity x10": "Dictionary",
        "error_codes:LDL": "999", "error_codes_evidence:LDL": "Dictionary",
        "sampling_origin:LDL": "native", "sampling_origin_documented:LDL": "no",
        "sampling_origin_rationale:LDL": "Device stores raw readings"})
    always = [q for q in asked.values() if q.id.split(":")[0].startswith(
        ("date_shifted", "scale", "error_codes", "sampling_origin", "required"))]
    assert len(always) >= 12 and all(q.suggestion is None for q in always)


@pytest.mark.parametrize("answer, shifted", [("yes", True), ("no", False)])
def test_date_shifting_is_recorded(tmp_path, concepts, answer, shifted):
    _, config, _ = _activity(tmp_path, concepts, {"date_shifted": answer})
    assert config["temporal"]["date_shifted"] is shifted


def test_a_documented_scale_factor_rescales_values(tmp_path, concepts):
    _, config, result = _activity(tmp_path, concepts, {
        "scale:Activity x10": "0.1", "scale_documented:Activity x10": "yes",
        "scale_evidence:Activity x10": "Data dictionary: 'Activity x10' is MET x 10"})
    obs = config["tables"][0]["observations"][0]
    assert obs["scale"] == {"factor": 0.1, "basis": "documented",
                            "evidence": "Data dictionary: 'Activity x10' is MET x 10"}
    met = result.observations.query("stream_id == 'activity_x10'")["value"].tolist()
    assert met == pytest.approx([2.5, 1.0])


def test_an_assumed_scale_factor_is_recorded_as_an_assumption(tmp_path, concepts):
    _, config, _ = _activity(tmp_path, concepts, {
        "scale:Activity x10": "0.1", "scale_documented:Activity x10": "no",
        "scale_rationale:Activity x10": "The column name says x10"})
    scale = config["tables"][0]["observations"][0]["scale"]
    assert scale["basis"] == "assumption"
    assumption = config["annotations"]["assumptions"][scale["assumption_ids"][0]]
    assert assumption["rationale"] == "The column name says x10" and "0.1" in assumption["statement"]


def test_documented_error_codes_are_flagged_and_emptied(tmp_path, concepts):
    _, config, result = _activity(tmp_path, concepts, {
        "error_codes:LDL": "998, 999", "error_codes_evidence:LDL": "Data dictionary: 998/999 mean errors"})
    rule = config["tables"][0]["observations"][1]["rules"][0]
    flag = config["annotations"]["flags"][rule["flag"]]
    assert rule["when"] == {"in": [998, 999]}
    assert flag["category"] == "documented_issue" and flag["action"] == "set_null"
    assert flag["evidence"] == "Data dictionary: 998/999 mean errors"
    ldl = result.observations.query("stream_id == 'ldl'").sort_values("raw_value")
    assert ldl["value"].isna().tolist() == [False, True]  # 120 kept, 999 emptied
    assert rule["flag"] in ldl["quality_flags"].iloc[1] and ldl["raw_value"].iloc[1] == "999"


@pytest.mark.parametrize("origin, expected", [("native", False), ("interpolated", True)])
def test_a_declared_sampling_origin_needs_a_basis(tmp_path, concepts, origin, expected):
    _, config, result = _activity(tmp_path, concepts, {
        "sampling_origin:LDL": origin, "sampling_origin_documented:LDL": "yes",
        "sampling_origin_evidence:LDL": "Device manual"})
    assert config["tables"][0]["observations"][1]["sampling_origin"] == {
        "value": origin, "basis": "documented", "evidence": "Device manual"}
    assert result.observations.query("stream_id == 'ldl'")["is_interpolated"].tolist() == [expected, expected]


def test_a_required_stream_is_recorded(tmp_path, concepts):
    _, config, _ = _activity(tmp_path, concepts, {"required:LDL": "yes"})
    observations = config["tables"][0]["observations"]
    assert observations[1]["required"] is True and "required" not in observations[0]


def test_leaving_out_optional_details_adds_no_empty_sections(tmp_path, concepts):
    _, config, result = _activity(tmp_path, concepts, {})
    assert "annotations" not in config
    for obs in config["tables"][0]["observations"]:
        assert set(obs) == {"stream_id", "concept", "column", "unit"}
    assert result.observations["is_interpolated"].isna().all()  # unknown stays unknown


@pytest.mark.parametrize("question, bad, reason", [
    ("scale:Activity x10", "abc", "number"),
    ("scale:Activity x10", "0", "positive"),
    ("error_codes:LDL", "ERR", "numbers"),
    ("sampling_origin:LDL", "maybe", "native, interpolated or unknown"),
    ("required:LDL", "maybe", "yes or no"),
    ("date_shifted", "", "needs an answer"),
])
def test_invalid_details_are_refused(tmp_path, concepts, question, bad, reason):
    session = SetupSession.start(_write(tmp_path, ACTIVITY_CSV), concepts)
    while session.question.id != question:
        q = session.question
        session.answer(ACTIVITY.get(q.id, NEUTRAL.get(q.id.split(":")[0], "")))
    with pytest.raises(AnswerError, match=reason):
        session.answer(bad)


@pytest.mark.parametrize("bad, reason", [(",", "at least one"), ("nan", "not a number"), ("inf", "not a number")])
def test_error_codes_must_be_real_numbers(tmp_path, concepts, bad, reason):
    session = SetupSession.start(_write(tmp_path, ACTIVITY_CSV), concepts)
    while session.question.id != "error_codes:LDL":
        q = session.question
        session.answer(ACTIVITY.get(q.id, NEUTRAL.get(q.id.split(":")[0], "")))
    with pytest.raises(AnswerError, match=reason):
        session.answer(bad)


@pytest.mark.parametrize("bad", ["inf", "1e400", "-1", "nan"])
def test_scale_factors_must_be_positive_and_finite(tmp_path, concepts, bad):
    session = SetupSession.start(_write(tmp_path, ACTIVITY_CSV), concepts)
    while session.question.id != "scale:Activity x10":
        q = session.question
        session.answer(ACTIVITY.get(q.id, NEUTRAL.get(q.id.split(":")[0], "")))
    with pytest.raises(AnswerError, match="positive"):
        session.answer(bad)


def test_column_names_never_collide_with_follow_up_questions(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,LDL,LDL_evidence\n1,2024-03-01 08:00:00,120,7\n")
    session = SetupSession.start(path, concepts)
    asked = [q.id for q in run(session, {
        "timezone": "local", "map_column:LDL": "heart_rate", "unit:LDL": "/min",
        "map_column:LDL_evidence": "heart_rate", "unit:LDL_evidence": "/min",
        "error_codes:LDL": "999", "error_codes_evidence:LDL": "see dictionary",
        "error_codes:LDL_evidence": "998", "error_codes_evidence:LDL_evidence": "see page 2"})]
    assert len(asked) == len(set(asked))
    rules = [o["rules"][0]["when"] for o in session.to_mapping()["tables"][0]["observations"]]
    assert rules == [{"equals": 999}, {"equals": 998}]


# ---------------------------------------------------------------------------- participant attributes
PROFILE_CSV = "subject,Sex,Weight (lb),Height (in),Age\nA1,F,150,65,40\nA2,M,180,70,999\n"
PROFILE = {"timezone": "local", "map_column:Height (in)": "skip"}


def _profile(tmp_path, concepts, answers=None):
    path = _write(tmp_path, PROFILE_CSV, name="profile.csv")
    session = SetupSession.start(path, concepts)
    asked = {q.id: q for q in run(session, {**PROFILE, "table_kind": "", **(answers or {})})}
    return session, asked, path


def test_a_one_row_per_participant_file_is_suggested_as_participant_facts(tmp_path, concepts):
    session, asked, path = _profile(tmp_path, concepts, {"unit:Age": "a"})
    assert asked["table_kind"].suggestion == "participants"
    assert not {"timestamp_column", "timestamp_format", "timezone"} & set(asked)
    assert asked["map_column:Sex"].suggestion == "sex" and "unit:Sex" not in asked  # categorical: no unit
    assert asked["map_column:Weight (lb)"].suggestion == "body_weight"
    assert asked["unit:Weight (lb)"].suggestion == "[lb_av]"
    assert not any(q.split(":")[0] in ("scale", "sampling_origin") for q in asked)  # not part of attributes
    config = SourceConfig.from_mapping(yaml.safe_load(session.to_yaml()))
    table = config.tables[0]
    assert table.timestamp is None and not table.observations
    attributes = ingest_source(config, path.parent, concepts).participant_attributes
    weight = attributes.query("concept == 'body_weight'").sort_values("participant_id")["value_num"].tolist()
    assert weight == pytest.approx([150 * 0.45359237, 180 * 0.45359237])
    sex = attributes.query("concept == 'sex'").sort_values("participant_id")["value_text"].tolist()
    assert sex == ["F", "M"]


def test_attribute_error_codes_and_required_columns_are_recorded(tmp_path, concepts):
    session, _, path = _profile(tmp_path, concepts, {
        "unit:Age": "a", "error_codes:Age": "999", "error_codes_evidence:Age": "Dictionary: 999 = unknown",
        "required:Sex": "yes"})
    attributes = {a["concept"]: a for a in session.to_mapping()["tables"][0]["attributes"]}
    assert attributes["age"]["rules"] == [{"when": {"equals": 999}, "flag": "documented_error_code_age"}]
    assert attributes["sex"]["required"] is True and "required" not in attributes["age"]
    config = SourceConfig.from_mapping(yaml.safe_load(session.to_yaml()))
    ages = ingest_source(config, path.parent, concepts).participant_attributes.query("concept == 'age'")
    assert ages.sort_values("participant_id")["value_num"].isna().tolist() == [False, True]


def test_readings_are_suggested_when_participants_repeat(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    asked = {q.id: q for q in run(session, BASIC)}
    assert asked["table_kind"].suggestion == "readings"


def test_concepts_must_match_the_kind_of_file(tmp_path, concepts, source_file):
    session = SetupSession.start(_write(tmp_path, PROFILE_CSV, name="profile.csv"), concepts)
    while session.question.id != "map_column:Sex":
        session.answer(NEUTRAL.get(session.question.id, "") if session.question.id != "table_kind" else "")
    with pytest.raises(AnswerError, match="measurement"):
        session.answer("heart_rate")
    readings = SetupSession.start(source_file, concepts)
    while readings.question.id != "map_column:HR":
        q = readings.question
        readings.answer(BASIC.get(q.id, NEUTRAL.get(q.id.split(":")[0], "")))
    with pytest.raises(AnswerError, match="participant"):
        readings.answer("body_weight")


def test_an_attribute_concept_can_only_be_mapped_once(tmp_path, concepts):
    path = _write(tmp_path, "subject,Sex,Gender\nA1,F,F\nA2,M,M\n", name="p.csv")
    session = SetupSession.start(path, concepts)
    while session.question.id != "map_column:Gender":
        q = session.question
        session.answer({"map_column:Sex": "sex", "table_kind": "participants"}.get(q.id, NEUTRAL.get(q.id.split(":")[0], "")))
    with pytest.raises(AnswerError, match="already"):
        session.answer("sex")


def test_the_kind_of_file_must_be_readings_or_participants(tmp_path, concepts):
    session = SetupSession.start(_write(tmp_path, PROFILE_CSV, name="profile.csv"), concepts)
    while session.question.id != "table_kind":
        session.answer("")
    with pytest.raises(AnswerError, match="readings or participants"):
        session.answer("both")


def test_a_two_column_participant_file_is_accepted(tmp_path, concepts):
    path = _write(tmp_path, "subject,Sex\nA1,F\nA2,M\n", name="p.csv")
    session = SetupSession.start(path, concepts)
    run(session, {})
    assert session.to_mapping()["tables"][0]["attributes"] == [{"concept": "sex", "column": ["Sex"]}]


def test_a_readings_file_needs_a_timestamp_and_a_value_column(tmp_path, concepts):
    session = SetupSession.start(_write(tmp_path, "subject,Sex\nA1,F\nA1,M\n", name="p.csv"), concepts)
    session.answer("")
    session.answer("")
    with pytest.raises(AnswerError, match="timestamp"):
        session.answer("readings")


def test_participants_is_not_suggested_when_a_column_looks_like_time(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,HR\n1,2024-03-01 08:00:00,70\n2,2024-03-01 08:00:00,71\n")
    session = SetupSession.start(path, concepts)
    session.answer("")
    session.answer("")
    assert session.question.id == "table_kind" and session.question.suggestion is None


def test_an_attribute_concept_already_used_is_not_suggested_again(tmp_path, concepts):
    path = _write(tmp_path, "subject,Weight (lb),Weight (kg)\nA1,150,68\nA2,180,82\n", name="p.csv")
    session = SetupSession.start(path, concepts)
    asked = {q.id: q for q in run(session, {"unit:Weight (lb)": "[lb_av]", "map_column:Weight (kg)": "skip"})}
    assert asked["map_column:Weight (lb)"].suggestion == "body_weight"
    assert asked["map_column:Weight (kg)"].suggestion is None
    assert "body_weight" not in asked["map_column:Weight (kg)"].choices


def test_the_date_shift_question_fits_a_file_without_times(tmp_path, concepts):
    _, asked, _ = _profile(tmp_path, concepts, {"unit:Age": "a"})
    assert "weekdays" not in asked["date_shifted"].help
