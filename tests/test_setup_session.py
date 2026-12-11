"""The setup session behind `pghd-ready new-source`, driven with scripted analyst answers. Fictional data only."""

import io

import pytest
import yaml

from pghd_ready import cli
from pghd_ready.core.concepts import ConceptRegistry
from pghd_ready.core.config import ConfigError, SourceConfig
from pghd_ready.core.ingest import ingest_source
from pghd_ready.core.setup_session import AnswerError, SetupError, SetupSession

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


OPEN = object()  # scripted answer: leave the question open


def run(session, answers):
    """Answer every question: a scripted answer by question id, else accept the suggestion (Enter), else a
    neutral answer to always-asked questions, else leave an optional detail out (Enter)."""
    asked = []
    while session.question is not None:
        q = session.question
        asked.append(q)
        default = "" if q.suggestion is not None else NEUTRAL.get(q.id.split(":")[0], "")
        answer = answers.get(q.key, answers.get(q.id, default))
        if answer is OPEN:
            session.leave_open()
        else:
            session.answer(answer)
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
    with pytest.raises(AnswerError, match="line number"):
        session.answer("first")
    session.answer("")  # the header is on line 1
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
    with pytest.raises(AnswerError, match="not one of the options"):
        session.answer("kind")
    session.answer("")  # not a long export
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


# ---------------------------------------------------------------------------- skipped columns and study concepts
def test_skipped_columns_are_recorded_and_the_configuration_still_ingests(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, {**BASIC, "map_column:Glucose": "skip"})
    table = session.to_mapping()["tables"][0]
    assert table["skipped"] == {"columns": ["Glucose"]}
    result = ingest_source(SourceConfig.from_mapping(session.to_mapping()), source_file.parent, concepts)
    assert set(result.observations["stream_id"]) == {"hr"}


def test_skipped_types_of_a_long_export_are_recorded(tmp_path, concepts):
    session = SetupSession.start(_write(tmp_path, LONG_CSV, name="long.csv"), concepts)
    run(session, LONG)
    assert session.to_mapping()["tables"][0]["skipped"] == {"types": ["note"]}


BREATHING_CSV = ("participant,time,HR,Breathing Rate\n1,2024-03-01 08:00:00,72,14\n"
                 "1,2024-03-01 08:05:00,75,15\n2,2024-03-01 08:00:00,70,13\n")
HR_ONLY = {"timezone": "local", "map_column:HR": "heart_rate", "unit:HR": "/min"}
NEW_BREATHING = {**HR_ONLY, "map_column:Breathing Rate": "new",
                 "map_column_study_description:Breathing Rate": "Breaths per minute, from the wrist sensor",
                 "map_column_study_unit:Breathing Rate": "/min",
                 "map_column_study_domains:Breathing Rate": "physiological"}


def test_the_closest_existing_concepts_are_shown_before_a_new_one_is_made(tmp_path, concepts):
    session = SetupSession.start(_write(tmp_path, BREATHING_CSV), concepts)
    asked = {q.key: q for q in run(session, {**HR_ONLY, "map_column:Breathing Rate": "skip"})}
    question = asked["map_column:Breathing Rate"]
    assert question.suggestion is None
    assert "Closest existing concepts: heart_rate" in question.help and f"'new'" in question.help


def test_a_study_concept_is_defined_saved_separately_and_ingests(tmp_path, concepts):
    path = _write(tmp_path, BREATHING_CSV)
    session = SetupSession.start(path, concepts)
    asked = {q.key: q for q in run(session, NEW_BREATHING)}
    assert asked["map_column_study_id:Breathing Rate"].suggestion == "breathing_rate"
    assert asked["map_column_study_value_type:Breathing Rate"].suggestion == "numeric"  # every sample is a number
    assert asked["unit:Breathing Rate"].suggestion == "/min"
    assert "heart_rate" in asked["map_column_study_id:Breathing Rate"].help  # the near matches, once more
    registry = session.study_registry()
    assert registry == {"concepts": {"breathing_rate": {
        "kind": "observation", "value_type": "numeric", "description": "Breaths per minute, from the wrist sensor",
        "canonical_unit": "/min", "domains": ["physiological"]}}}
    study_file = tmp_path / "s.concepts.yaml"
    study_file.write_text(yaml.safe_dump(registry), encoding="utf-8")
    merged = ConceptRegistry.from_yaml_files([*syn.CONCEPT_FILES, study_file])  # no conflict with shared concepts
    result = ingest_source(SourceConfig.from_mapping(session.to_mapping()), tmp_path, merged)
    assert sorted(result.observations["stream_id"].unique()) == ["breathing_rate", "hr"]


@pytest.mark.parametrize("key,answer,match", [
    ("map_column_study_id:Breathing Rate", "heart_rate", "already exists"),
    ("map_column_study_id:Breathing Rate", "Breathing Rate", "lowercase"),
    ("map_column_study_value_type:Breathing Rate", "number", "numeric or ordinal"),
    ("map_column_study_unit:Breathing Rate", "breaths", "not a unit the toolkit knows"),
    ("map_column_study_domains:Breathing Rate", "respiratory", "unknown domain"),
])
def test_a_study_concept_must_pass_the_same_checks_as_shared_concepts(tmp_path, concepts, key, answer, match):
    session = SetupSession.start(_write(tmp_path, BREATHING_CSV), concepts)
    with pytest.raises(AnswerError, match=match):
        run(session, {**NEW_BREATHING, key: answer})


def test_a_study_concept_for_participant_facts_has_no_unit(tmp_path, concepts):
    path = _write(tmp_path, "subject,Handedness\n1,left\n2,right\n")
    session = SetupSession.start(path, concepts)
    asked = [q.id for q in run(session, {"table_kind": "participants", "map_column:Handedness": "new",
                                         "map_column_study_description:Handedness": "Dominant hand, self-reported"})]
    assert not any(a.startswith(("unit:", "map_column_study_unit:")) for a in asked)
    assert session.study_registry()["concepts"]["handedness"] == {
        "kind": "attribute", "value_type": "categorical", "description": "Dominant hand, self-reported"}
    assert session.to_mapping()["tables"][0]["attributes"][0]["concept"] == "handedness"


def test_an_ordinal_study_concept_for_readings_has_no_unit_and_ingests(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,HR,Mood\n1,2024-03-01 08:00:00,72,3\n1,2024-03-01 08:05:00,75,4\n")
    session = SetupSession.start(path, concepts)
    asked = [q.key for q in run(session, {**HR_ONLY, "map_column:Mood": "New",  # any capitalisation
                                          "map_column_study_value_type:Mood": "ordinal",
                                          "map_column_study_description:Mood": "Mood from 1 (low) to 5 (high)"})]
    assert "map_column_study_unit:Mood" not in asked and "unit:Mood" not in asked
    assert session.trial_run().problem is None


def test_readings_cannot_get_a_categorical_study_concept(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,HR,Posture\n1,2024-03-01 08:00:00,72,sit\n1,2024-03-01 08:05:00,75,lie\n")
    session = SetupSession.start(path, concepts)
    asked = {q.key: q for q in run(session, {**HR_ONLY, "map_column:Posture": "new",
                                             "map_column_study_description:Posture": "Body posture",
                                             "map_column_study_value_type:Posture": "ordinal"})}
    question = asked["map_column_study_value_type:Posture"]
    assert question.choices == ("numeric", "ordinal") and question.suggestion is None
    session.go_back("map_column_study_value_type:Posture")
    with pytest.raises(AnswerError, match="not supported for readings"):
        session.answer("categorical")


def test_near_matches_include_study_concepts_and_leave_out_unrelated_ones(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,Breathing Rate,Breathing Rate Night,Handedness\n"
                            "1,2024-03-01 08:00:00,14,12,left\n1,2024-03-01 08:05:00,15,11,left\n")
    session = SetupSession.start(path, concepts)
    asked = {q.key: q for q in run(session, {
        "timezone": "local", "map_column:Breathing Rate": "new",
        "map_column_study_description:Breathing Rate": "Breaths per minute",
        "map_column_study_unit:Breathing Rate": "/min", "unit:Breathing Rate": "/min",
        "map_column:Breathing Rate Night": "breathing_rate", "unit:Breathing Rate Night": "/min",
        "map_column:Handedness": "skip"})}
    assert "breathing_rate (Breaths per minute)" in asked["map_column:Breathing Rate Night"].help
    assert "No existing concept looks close" in asked["map_column:Handedness"].help


def test_a_study_concept_survives_a_draft(tmp_path, concepts):
    path = _write(tmp_path, BREATHING_CSV)
    session = SetupSession.start(path, concepts)
    run(session, {**NEW_BREATHING, "timezone": OPEN})
    resumed = SetupSession.resume(path, concepts, _save_draft(tmp_path, session))
    run(resumed, {"timezone": "local"})
    assert "breathing_rate" in resumed.study_registry()["concepts"]


def test_without_study_concepts_there_is_no_study_registry(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, BASIC)
    assert session.study_registry() is None


# ---------------------------------------------------------------------------- going back
TWO_TIMES = ("participant,time,logged,HR\n"
             "1,2024-03-01 08:00:00,01/03/2024 08:01,72\n"
             "1,2024-03-01 08:05:00,01/03/2024 08:06,75\n")


def test_going_back_re_asks_dependent_questions_and_keeps_the_rest(tmp_path, concepts):
    session = SetupSession.start(_write(tmp_path, TWO_TIMES), concepts)
    run(session, {**BASIC, "map_column:logged": "skip"})
    assert session.to_mapping()["tables"][0]["timestamp"]["column"] == ["time"]
    session.go_back("timestamp_column")
    assert session.question.id == "timestamp_column"
    assert "time" in session.take_note("timestamp_column")  # the earlier answer is shown
    asked = [q.id for q in run(session, {"timestamp_column": "logged", "timestamp_format": "%d/%m/%Y %H:%M",
                                         "timezone": "local", "map_column:time": "skip"})]
    # its format, the timezone (it shows other times now) and the freed column
    assert asked == ["timestamp_column", "timestamp_format", "timezone", "map_column:time"]
    table = session.to_mapping()["tables"][0]
    assert table["timestamp"] == {"column": ["logged"], "format": "%d/%m/%Y %H:%M"}
    assert [o["concept"] for o in table["observations"]] == ["heart_rate"]  # unrelated answers kept
    assert session.answers["source_name"] == "s"


def test_giving_the_same_answer_again_keeps_everything(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, BASIC)
    finished = session.to_mapping()
    session.go_back("participant_id_column")
    session.answer("participant")
    assert session.question is None and session.to_mapping() == finished


def test_a_changed_answer_re_asks_questions_whose_wording_depends_on_it(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, {**BASIC, "timezone": "Europe/Berlin", "timezone_documented": "no", "timezone_rationale": "one site"})
    session.go_back("timezone")
    session.answer("Europe/Paris")
    assert session.question.id == "timezone_documented"  # "Is the timezone Europe/Paris documented ...?"
    assert "no" in session.take_note("timezone_documented")


def test_only_an_earlier_question_can_be_gone_back_to(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    session.answer("")
    with pytest.raises(AnswerError, match="not an earlier question"):
        session.go_back("timezone")
    assert [a.key for a in session.answered()] == ["source_name"]


def test_a_draft_saved_after_going_back_asks_the_later_questions_again(tmp_path, source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, {**BASIC, "timezone": "Europe/Berlin", "timezone_documented": "no", "timezone_rationale": "one site"})
    session.go_back("timezone")
    assert "timezone_documented" not in session.to_draft_mapping()["draft"]["answers"]
    resumed = SetupSession.resume(source_file, concepts, _save_draft(tmp_path, session))
    resumed.answer("Europe/Paris")
    assert resumed.question.id == "timezone_documented"


def test_changing_the_value_column_of_a_long_export_re_asks_units(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,type,value,value_mmol\n1,2024-03-01 08:00:00,glucose,101,5.6\n"
                            "1,2024-03-01 08:05:00,glucose,99,5.5\n", name="long.csv")
    session = SetupSession.start(path, concepts)
    run(session, {"timezone": "local", "long_type_column": "type", "long_value_column": "value",
                  "map_column:type=glucose": "glucose_interstitial", "unit:type=glucose": "mg/dL"})
    session.go_back("long_value_column")
    asked = [q.id for q in run(session, {"long_value_column": "value_mmol", "map_column:type=glucose":
                                         "glucose_interstitial", "unit:type=glucose": "mmol/L"})]
    assert "unit:type=glucose" in asked
    assert session.to_mapping()["tables"][0]["observations"][0]["unit"] == "mmol/L"


def test_a_question_left_open_can_be_gone_back_to(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, {**BASIC, "timezone": OPEN})
    assert ("timezone", "Which timezone are these times in?", None, None) in session.answered()
    session.go_back("timezone")
    session.answer("local")
    assert session.question is None and not session.left_open


# ---------------------------------------------------------------------------- trial run
def _files(root):
    return sorted((p.relative_to(root).as_posix(), p.stat().st_mtime_ns) for p in root.rglob("*"))


def test_a_clean_trial_run_counts_what_was_found_and_writes_nothing(tmp_path, source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, BASIC)
    before = _files(tmp_path)
    trial = session.trial_run()
    assert _files(tmp_path) == before
    assert (trial.readings, trial.events, trial.participants, trial.participant_facts) == (6, 0, 2, 0)
    assert trial.rejected == {} and trial.problem is None
    assert "6 readings" in trial.text() and "No rows were rejected" in trial.text()


def test_a_trial_run_explains_rejected_rows_in_plain_language(tmp_path, concepts):
    path = _write(tmp_path, CSV + "2,not a time,71,100\n,2024-03-01 08:10:00,71,100\n")
    session = SetupSession.start(path, concepts)
    run(session, {**BASIC, "timestamp_format": "%Y-%m-%d %H:%M:%S"})  # not suggested: a sample value does not fit
    trial = session.trial_run()
    assert trial.rejected == {"the timestamp text does not match the declared format": 1,
                              "no participant identifier could be determined for the row": 1}
    assert "2 rows were rejected" in trial.text()
    assert "1 row: no participant identifier could be determined for the row" in trial.text()


def test_a_trial_run_reads_only_the_first_rows_of_each_file(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, BASIC)
    trial = session.trial_run(row_limit=2)
    assert trial.readings == 4  # two rows, two mapped columns
    assert "first 2 rows" in trial.text() and "later rows are not checked" in trial.text()


def test_a_trial_run_that_cannot_ingest_says_why(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, BASIC)
    source_file.unlink()  # e.g. moved after the questions were answered
    trial = session.trial_run()
    assert "readings.csv" in trial.problem and "Error" not in trial.problem
    assert trial.text().startswith("The trial run stopped: ")


def test_a_trial_run_needs_every_question_answered(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    with pytest.raises(AnswerError, match="still unanswered"):
        session.trial_run()


# ---------------------------------------------------------------------------- drafts
def test_a_question_left_open_makes_a_draft_that_is_refused(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    asked = [q.id for q in run(session, {**BASIC, "timezone": OPEN})]
    assert "timezone" in asked and "map_column:HR" in asked  # the rest is still asked
    with pytest.raises(AnswerError, match="1 open question.*Which timezone"):
        session.to_yaml()
    draft = yaml.safe_load(session.to_draft_yaml())
    assert draft["draft"]["open_questions"] == {"timezone": "Which timezone are these times in?"}
    assert draft["draft"]["answers"]["map_column:HR"] == "heart_rate"
    assert "timezone" not in draft["draft"]["answers"]
    with pytest.raises(ConfigError, match="draft with 1 open question.*Which timezone"):
        SourceConfig.from_mapping(draft)


def test_a_draft_contains_no_sample_values(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, {**BASIC, "timezone": OPEN})
    text = session.to_draft_yaml()
    for value in ("72", "101", "08:05", "2024-03-01"):
        assert value not in text


def test_a_draft_can_be_saved_at_any_point(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    for _ in range(3):  # name, header line, participant ID
        session.answer("")
    draft = yaml.safe_load(session.to_draft_yaml())["draft"]
    assert draft["open_questions"] == {"table_kind": session.question.prompt}
    assert draft["answers"] == {"source_name": "readings", "header_row": "1", "participant_id_column": "participant"}


def test_questions_that_depend_on_an_open_question_are_not_asked(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    asked = [q.id for q in run(session, {**BASIC, "timezone": "Europe/Berlin", "timezone_documented": OPEN,
                                         "map_column:HR": OPEN})]
    assert "timezone_evidence" not in asked and "timezone_rationale" not in asked
    assert "unit:HR" not in asked and "unit:Glucose" in asked
    assert list(yaml.safe_load(session.to_draft_yaml())["draft"]["open_questions"]) == [
        "timezone_documented", "map_column:HR"]


def _save_draft(tmp_path, session, name="draft.yaml"):
    path = tmp_path / name
    path.write_text(session.to_draft_yaml(), encoding="utf-8")
    return path


def test_a_resumed_draft_keeps_earlier_answers_and_asks_only_the_open_questions(tmp_path, source_file, concepts):
    finished = SetupSession.start(source_file, concepts)
    run(finished, BASIC)
    session = SetupSession.start(source_file, concepts)
    run(session, {**BASIC, "timezone": OPEN})
    resumed = SetupSession.resume(source_file, concepts, _save_draft(tmp_path, session))
    assert [q.id for q in run(resumed, {"timezone": "local"})] == ["timezone"]
    assert resumed.to_mapping() == finished.to_mapping()


def test_a_resumed_draft_keeps_a_skipped_column_skipped(tmp_path, source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, {**BASIC, "map_column:HR": "skip", "timezone": OPEN})
    resumed = SetupSession.resume(source_file, concepts, _save_draft(tmp_path, session))
    run(resumed, {"timezone": "local"})
    assert [o["concept"] for o in resumed.to_mapping()["tables"][0]["observations"]] == ["glucose_interstitial"]


def test_an_earlier_answer_that_no_longer_fits_is_asked_again(tmp_path, source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, {**BASIC, "timezone": OPEN})
    path = _save_draft(tmp_path, session)
    draft = yaml.safe_load(path.read_text(encoding="utf-8"))
    draft["draft"]["answers"]["timestamp_format"] = "%d.%m.%Y %H:%M"  # e.g. edited by hand
    path.write_text(yaml.safe_dump(draft), encoding="utf-8")
    resumed = SetupSession.resume(source_file, concepts, path)
    assert resumed.question.id == "timestamp_format"
    assert "None of the sample values" in resumed.take_note("timestamp_format")


def test_answers_added_to_a_draft_by_hand_are_used(tmp_path, source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, {**BASIC, "timezone": OPEN})
    path = _save_draft(tmp_path, session)
    text = path.read_text(encoding="utf-8").replace("  answers:\n", "  answers:\n    timezone: local\n")
    path.write_text(text.replace("header_row: '1'", "header_row: 1").replace("date_shifted: 'no'", "date_shifted: no"),
                    encoding="utf-8")
    resumed = SetupSession.resume(source_file, concepts, path)
    assert resumed.question is None
    assert resumed.to_mapping()["temporal"]["date_shifted"] is False


def test_a_column_or_table_left_open_may_still_be_used(tmp_path, source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, {**BASIC, "map_column:HR": OPEN, "map_column:Glucose": "skip"})  # HR may still be mapped
    assert session.left_open == ["map_column:HR"]
    folder = SetupSession.start(_study(tmp_path), concepts)
    run(folder, {**STUDY, "1/include": OPEN, "2/include": "no", "3/include": "no"})
    assert folder.left_open == ["1/include"]


def test_columns_are_not_asked_while_the_kind_of_file_is_open(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    asked = [q.id for q in run(session, {**BASIC, "table_kind": OPEN})]
    assert asked[-1] == "table_kind" and session.question is None


def test_saving_straight_after_resuming_keeps_every_earlier_answer(tmp_path, source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, {**BASIC, "timezone": OPEN})
    resumed = SetupSession.resume(source_file, concepts, _save_draft(tmp_path, session))
    assert resumed.to_draft_mapping()["draft"]["answers"] == session.answers


def test_only_a_draft_can_be_resumed(tmp_path, source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    run(session, BASIC)
    config = tmp_path / "config.yaml"
    config.write_text(session.to_yaml(), encoding="utf-8")
    with pytest.raises(SetupError, match="not a draft"):
        SetupSession.resume(source_file, concepts, config)


# ---------------------------------------------------------------------------- the new-source command
ANSWERS = ["", "", "", "", "", "", "local", "no", "", *column("heart_rate", "/min"), *column("glucose_interstitial", "mg/dL")]


def _new_source(monkeypatch, lines, *args):
    monkeypatch.setattr("sys.stdin", io.StringIO("".join(f"{line}\n" for line in lines)))
    return cli.main(["new-source", *args])


def test_command_saves_a_configuration_that_ingests(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    concept_args = ["--concepts", *map(str, syn.CONCEPT_FILES)]
    assert _new_source(monkeypatch, ANSWERS + ["", "", ""], str(source_file), *concept_args) == 0  # trial, save, where
    saved = tmp_path / "configs" / "sources" / "readings.yaml"
    assert saved.is_file()
    out = capsys.readouterr().out
    assert "Which column holds the participant ID?" in out and "72, 75, 70" in out
    assert "Trial run on the first 300 rows of 1 file" in out and "6 readings" in out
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
    assert _new_source(monkeypatch, ANSWERS + ["no", str(existing), "new.yaml"], str(source_file), *concept_args) == 0
    assert existing.read_text(encoding="utf-8") == "original\n"
    assert (tmp_path / "new.yaml").is_file()


def test_command_explains_a_refused_answer_and_asks_again(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    lines = ["Bad Name"] + ANSWERS + ["no", ""]
    assert _new_source(monkeypatch, lines, str(source_file), "--concepts", *map(str, syn.CONCEPT_FILES)) == 0
    assert "must start with a lowercase letter" in capsys.readouterr().out


def test_command_saves_a_draft_and_resumes_it_into_a_configuration(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    concept_args = ["--concepts", *map(str, syn.CONCEPT_FILES)]
    lines = [*ANSWERS[:6], "later", *ANSWERS[7:], ""]  # leave the timezone open; save where suggested
    assert _new_source(monkeypatch, lines, str(source_file), *concept_args) == 0
    saved = tmp_path / "configs" / "sources" / "readings.yaml"
    assert "Which timezone are these times in?" in yaml.safe_load(saved.read_text())["draft"]["open_questions"].values()
    out = capsys.readouterr().out
    assert "1 open question" in out and "--resume" in out
    # ingesting the draft fails and names the open question
    ingest = ["ingest", "--source", str(saved), *concept_args, "--data-root", str(source_file.parent),
              "--out", str(tmp_path / "out")]
    assert cli.main(ingest) == 1
    assert "Which timezone" in capsys.readouterr().err
    # resuming asks only the open question; the finished configuration replaces the draft
    assert _new_source(monkeypatch, ["local", "no", ""], str(source_file), *concept_args, "--resume", str(saved)) == 0
    assert capsys.readouterr().out.count("> ") == 3  # the timezone, the trial run and where to save
    assert "draft" not in yaml.safe_load(saved.read_text())
    assert cli.main([*ingest[:-1], str(tmp_path / "out2")]) == 0


def test_command_saves_a_draft_when_asked_to_stop(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert _new_source(monkeypatch, ["", "", "save", "draft.yaml"], str(source_file),
                       "--concepts", *map(str, syn.CONCEPT_FILES)) == 0
    draft = yaml.safe_load((tmp_path / "draft.yaml").read_text())["draft"]
    assert draft["answers"] == {"source_name": "readings", "header_row": "1"}
    assert list(draft["open_questions"]) == ["participant_id_column"]


def test_resuming_never_overwrites_another_existing_file(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    concept_args = ["--concepts", *map(str, syn.CONCEPT_FILES)]
    assert _new_source(monkeypatch, ["", "", "save", "draft.yaml"], str(source_file), *concept_args) == 0
    existing = tmp_path / "keep.yaml"
    existing.write_text("original\n", encoding="utf-8")
    resume = [str(source_file), *concept_args, "--resume", "draft.yaml"]
    assert _new_source(monkeypatch, ANSWERS[2:], *resume, "--out", str(existing)) == 1
    assert "already exists" in capsys.readouterr().err
    assert _new_source(monkeypatch, [*ANSWERS[2:], "no", str(existing), "new.yaml"], *resume) == 0
    assert existing.read_text(encoding="utf-8") == "original\n"
    assert "already exists" in capsys.readouterr().out
    assert "tables" in yaml.safe_load((tmp_path / "new.yaml").read_text())


def test_command_goes_back_to_an_earlier_question(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    lines = ["my_study", "", "back", "1", "", *ANSWERS[1:], "no", ""]  # rename, then go back to question 1
    assert _new_source(monkeypatch, lines, str(source_file), "--concepts", *map(str, syn.CONCEPT_FILES)) == 0
    out = capsys.readouterr().out
    assert "1. Name for this data source -> my_study" in out and "Your earlier answer was 'my_study'" in out
    assert (tmp_path / "configs" / "sources" / "readings.yaml").is_file()


def test_command_goes_back_after_a_trial_run(tmp_path, source_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    lines = [*ANSWERS, "", "back", "7", "Europe/Berlin", "no", "one site", "no", ""]  # trial, then the timezone
    assert _new_source(monkeypatch, lines, str(source_file), "--concepts", *map(str, syn.CONCEPT_FILES)) == 0
    out = capsys.readouterr().out
    assert "6 readings" in out and "7. Which timezone are these times in? -> local" in out
    saved = yaml.safe_load((tmp_path / "configs" / "sources" / "readings.yaml").read_text(encoding="utf-8"))
    assert saved["tables"][0]["timestamp"]["assume_timezone"] == "Europe/Berlin"
    assert [o["concept"] for o in saved["tables"][0]["observations"]] == ["heart_rate", "glucose_interstitial"]


def _typed(path, scripted):
    """The lines an analyst types for ``scripted`` answers (see run)."""
    session, lines = SetupSession.start(path, ConceptRegistry.from_yaml_files(syn.CONCEPT_FILES)), []
    while session.question is not None:
        q = session.question
        lines.append(scripted.get(q.key, "" if q.suggestion is not None else NEUTRAL.get(q.id.split(":")[0], "")))
        session.answer(lines[-1])
    return lines


def test_command_saves_a_study_registry_next_to_the_configuration(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path, BREATHING_CSV)
    concept_args = ["--concepts", *map(str, syn.CONCEPT_FILES)]
    (tmp_path / "configs" / "sources").mkdir(parents=True)
    taken = tmp_path / "configs" / "sources" / "taken.concepts.yaml"
    taken.write_text("concepts: {}\n", encoding="utf-8")
    lines = [*_typed(path, NEW_BREATHING), "no", "configs/sources/taken.yaml", ""]  # a registry there is never replaced
    assert _new_source(monkeypatch, lines, str(path), *concept_args) == 0
    out = capsys.readouterr().out
    assert "taken.concepts.yaml already exists" in out
    registry = tmp_path / "configs" / "sources" / "s.concepts.yaml"
    assert "breathing_rate" in yaml.safe_load(registry.read_text(encoding="utf-8"))["concepts"]
    assert taken.read_text(encoding="utf-8") == "concepts: {}\n"
    assert f"configs/sources/s.concepts.yaml" in out.split("ingest with:")[1]
    assert cli.main(["ingest", "--source", "configs/sources/s.yaml", *concept_args, str(registry),
                     "--data-root", str(tmp_path), "--out", str(tmp_path / "out")]) == 0
    for shared in syn.CONCEPT_FILES:  # the shared and condition registries are never written to
        assert "breathing_rate" not in shared.read_text(encoding="utf-8")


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
    for _ in range(5):  # name, header line, participant ID, kind of file, timestamp column
        session.answer("")
    with pytest.raises(AnswerError, match="not a valid"):
        session.answer("%Q")


def test_an_invalid_timestamp_format_is_refused_without_samples(tmp_path, concepts):
    session = SetupSession.start(_write(tmp_path, "participant,time,HR\n1,,70\n"), concepts)
    for answer in ("", "", "", "readings", ""):  # one row: the kind of file cannot be suggested
        session.answer(answer)
    assert session.question.id == "timestamp_format" and session.question.suggestion is None
    with pytest.raises(AnswerError, match="not a valid"):
        session.answer("%Q")


def test_sample_times_mixing_offsets_and_no_offsets_are_explained(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,HR\n1,2024-03-01T08:00:00+01:00,70\n1,2024-03-01T08:05:00,71\n")
    session = SetupSession.start(path, concepts)
    for _ in range(6):
        session.answer("" if session.question.suggestion else "ISO8601")
    for answer in ("offset", "local", "Europe/Berlin"):
        with pytest.raises(AnswerError, match="mix"):
            session.answer(answer)


def test_a_file_with_a_single_column_is_refused_up_front(tmp_path, concepts):
    with pytest.raises(SetupError, match="only 1 column"):
        SetupSession.start(_write(tmp_path, "participant\n1\n"), concepts)


@pytest.mark.parametrize("text, reason", [
    ("participant,time,,HR\n1,2024-03-01 08:00:00,x,70\n", "no name"),
    ("participant,time,value,Value\n1,2024-03-01 08:00:00,1,2\n", "repeated"),
])
def test_a_header_the_wizard_cannot_map_is_explained_at_the_header_question(tmp_path, concepts, text, reason):
    session = SetupSession.start(_write(tmp_path, text), concepts)
    session.answer("")
    q = session.question
    assert q.id == "header_row" and q.suggestion is None and reason in q.help
    with pytest.raises(AnswerError, match=reason):
        session.answer("1")


def test_only_csv_and_excel_files_are_accepted(tmp_path, concepts, monkeypatch, capsys):
    path = _write(tmp_path, "a\tb\n", name="s.tsv")
    assert _new_source(monkeypatch, [], str(path), "--concepts", *map(str, syn.CONCEPT_FILES)) == 1
    assert "only CSV and Excel" in capsys.readouterr().err


def test_a_damaged_workbook_is_refused_with_a_plain_reason(tmp_path, concepts, monkeypatch, capsys):
    pytest.importorskip("openpyxl")
    path = _write(tmp_path, "not really a workbook", name="s.xlsx")
    assert _new_source(monkeypatch, [], str(path), "--concepts", *map(str, syn.CONCEPT_FILES)) == 1
    assert "s.xlsx" in capsys.readouterr().err


# ---------------------------------------------------------------------------- default concept registries
GLUCOSE_ANSWERS = ANSWERS + ["no", ""]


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
    answers = ["", "", "", "", "", "", "local", "no", "", *column("heart_rate", "/min"), *column("blood_ketone", "mmol/L"), "no", ""]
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
    answers = ["", "", "", "", "", "", "local", "no", "", *column("", "/min"), *column("", "mg/dL"), "no", ""]  # Enter accepts both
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
    for _ in range(3):  # name, header line, participant ID
        session.answer("")
    with pytest.raises(AnswerError, match="timestamp"):
        session.answer("readings")


def test_participants_is_not_suggested_when_a_column_looks_like_time(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,HR\n1,2024-03-01 08:00:00,70\n2,2024-03-01 08:00:00,71\n")
    session = SetupSession.start(path, concepts)
    for _ in range(3):  # name, header line, participant ID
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


# ---------------------------------------------------------------------------- folders, several tables
def _study(tmp_path):
    """A fictional study folder: one file per participant, an app export and a profile file."""
    root = tmp_path / "my_study"
    for n, rows in (("01", "2024-03-01 08:00:00,70\n2024-03-01 08:01:00,72\n"), ("02", "2024-03-01 09:00:00,80\n")):
        (root / "device" / f"user_{n}").mkdir(parents=True)
        (root / "device" / f"user_{n}" / f"user_{n}.csv").write_text("Timestamp,HR\n" + rows, encoding="utf-8")
    (root / "app").mkdir()
    (root / "app" / "app.csv").write_text("user,recorded_at,Steps\n1,2024-03-01 08:00:00,100\n1,2024-03-01 08:05:00,120\n",
                                          encoding="utf-8")
    (root / "profile.csv").write_text("subject,Sex\n1,F\n2,M\n", encoding="utf-8")
    return root


# Tables are numbered in path order: 1 app/app.csv, 2 device/user_*/user_*.csv, 3 profile.csv.
STUDY = {"source_name": "", "1/timezone": "local", "2/timezone": "local",
         "1/participant_id_format": "3", "2/participant_id_format": "3", "3/participant_id_format": "3",
         "2/unit:HR": "/min", "1/unit:Steps": "{steps}"}


def test_a_folder_becomes_one_table_per_file_layout(tmp_path, concepts):
    root = _study(tmp_path)
    session = SetupSession.start(root, concepts)
    asked = {q.key: q for q in run(session, STUDY)}
    assert asked["source_name"].suggestion == "my_study"
    assert asked["2/files"].suggestion == "device/user_*/user_*.csv"
    assert asked["1/files"].suggestion == "app/app.csv" and asked["3/files"].suggestion == "profile.csv"
    assert asked["2/table_name"].suggestion == "device"
    assert asked["2/participant_id_column"].suggestion == "file path"
    assert asked["2/participant_id_regex"].suggestion == r"user_(\d+)"
    assert "device/user_01/user_01.csv -> 01" in asked["2/participant_id_regex"].suggestion_detail
    assert asked["1/participant_id_column"].suggestion == "user"
    assert asked["3/table_kind"].suggestion == "participants"
    assert sum(q.key == "date_shifted" for q in asked.values()) == 1  # once for the whole source

    config = SourceConfig.from_mapping(yaml.safe_load(session.to_yaml()))
    assert [t.name for t in config.tables] == ["app", "device", "profile"]
    assert config.tables[1].glob == "device/user_*/user_*.csv"
    assert config.tables[1].participant_id.regex == r"user_(\d+)"
    result = ingest_source(config, root, concepts)
    hr = result.observations.query("stream_id == 'hr'")
    assert sorted(hr["participant_id"].unique()) == ["my_study:001", "my_study:002"] and len(hr) == 3
    assert result.observations.query("stream_id == 'steps'")["participant_id"].unique().tolist() == ["my_study:001"]
    assert sorted(result.participant_attributes["participant_id"]) == ["my_study:001", "my_study:002"]


def test_a_table_can_be_left_out_but_not_all_of_them(tmp_path, concepts):
    root = _study(tmp_path)
    session = SetupSession.start(root, concepts)
    run(session, {**STUDY, "1/include": "no", "3/include": "no"})
    assert [t["name"] for t in session.to_mapping()["tables"]] == ["device"]
    session = SetupSession.start(root, concepts)
    with pytest.raises(AnswerError, match="at least one table"):
        run(session, {**STUDY, "1/include": "no", "2/include": "no", "3/include": "no"})


def test_a_pattern_that_catches_other_files_suggests_excluding_them(tmp_path, concepts):
    root = _study(tmp_path)
    (root / "device" / "user_02" / "user_02_backup.csv").write_text("Timestamp,HR\n2024-03-01 09:00:00,80\n",
                                                                     encoding="utf-8")
    session = SetupSession.start(root, concepts)
    # tables: 1 app, 2 device, 3 the backup file (its own layout), 4 profile
    asked = {q.key: q for q in run(session, {**STUDY, "2/files": "device/*/*.csv", "3/include": "no",
                                             "4/participant_id_format": "3"})}
    assert asked["2/exclude"].suggestion == "device/user_02/user_02_backup.csv"
    table = session.to_mapping()["tables"][1]
    assert table["files"] == {"glob": "device/*/*.csv", "exclude": ["device/user_02/user_02_backup.csv"]}


@pytest.mark.parametrize("key, bad, reason", [
    ("1/files", "nothing/*.csv", "No files"),
    ("1/files", "../elsewhere.csv", "inside"),
    ("2/participant_id_regex", r"patient_(\d+)", "does not match"),
    ("2/participant_id_regex", r"user_\d+", "one group"),
    ("1/participant_id_format", "x", "whole number"),
    ("2/table_name", "app", "already"),
])
def test_invalid_folder_answers_are_refused(tmp_path, concepts, key, bad, reason):
    session = SetupSession.start(_study(tmp_path), concepts)
    while session.question.key != key:
        q = session.question
        session.answer(STUDY.get(q.key, "" if q.suggestion is not None else NEUTRAL.get(q.id.split(":")[0], "")))
    with pytest.raises(AnswerError, match=reason):
        session.answer(bad)


def test_tables_cannot_mix_local_clock_time_and_a_timezone(tmp_path, concepts):
    session = SetupSession.start(_study(tmp_path), concepts)
    with pytest.raises(AnswerError, match="local clock time"):
        run(session, {**STUDY, "2/timezone": "Europe/Berlin"})


def test_a_participant_concept_comes_from_one_table_only(tmp_path, concepts):
    root = _study(tmp_path)
    (root / "baseline.csv").write_text("subject,Gender\n1,F\n2,M\n", encoding="utf-8")
    session = SetupSession.start(root, concepts)
    with pytest.raises(AnswerError, match="already mapped"):
        # tables: 1 app, 2 baseline (Gender), 3 device, 4 profile (Sex)
        run(session, {**STUDY, "2/participant_id_format": "3", "3/participant_id_format": "3",
                      "4/participant_id_format": "3", "3/timezone": "local", "3/unit:HR": "/min",
                      "2/map_column:Gender": "sex", "4/map_column:Sex": "sex"})


def test_command_accepts_a_folder(tmp_path, monkeypatch, capsys):
    root = _study(tmp_path)
    monkeypatch.chdir(tmp_path)
    session_answers = []
    session = SetupSession.start(root, ConceptRegistry.from_yaml_files(syn.CONCEPT_FILES))
    while session.question is not None:
        q = session.question
        answer = STUDY.get(q.key, "" if q.suggestion is not None else NEUTRAL.get(q.id.split(":")[0], ""))
        session_answers.append(answer)
        session.answer(answer)
    assert _new_source(monkeypatch, session_answers + ["no", ""], str(root), "--concepts", *map(str, syn.CONCEPT_FILES)) == 0
    out = capsys.readouterr().out
    assert f"--data-root {root}" in out
    assert (tmp_path / "configs" / "sources" / "my_study.yaml").is_file()


def test_a_file_the_wizard_cannot_read_is_named_and_left_out(tmp_path, concepts):
    root = _study(tmp_path)
    (root / "notes.csv").write_text(UNPARSABLE, encoding="utf-8")
    session = SetupSession.start(root, concepts)
    # tables: 1 app, 2 device, 3 notes (unreadable), 4 profile
    asked = {q.key: q for q in run(session, {**STUDY, "4/participant_id_format": "3"})}
    assert "notes.csv" in asked["3/include"].prompt and "could not be parsed" in asked["3/include"].prompt
    assert asked["3/include"].choices == ("no",)
    assert [t["name"] for t in session.to_mapping()["tables"]] == ["app", "device", "profile"]
    with pytest.raises(AnswerError, match="cannot be set up"):
        fresh = SetupSession.start(root, concepts)
        run(fresh, {**STUDY, "3/include": "yes"})


def test_columns_that_differ_only_in_spacing_or_case_are_one_column(tmp_path, concepts):
    root = tmp_path / "s"
    for n, header in (("1", "Timestamp,Sensor B "), ("2", "Timestamp,sensor b")):
        (root / f"p{n}").mkdir(parents=True)
        (root / f"p{n}" / "data.csv").write_text(f"{header}\n2024-03-01 08:00:00,5\n", encoding="utf-8")
    session = SetupSession.start(root, concepts)
    assert session.tables[0].columns == ["Timestamp", "Sensor B "]
    assert session.tables[0].group.coverage["Sensor B "] == 2


UNPARSABLE = "".join(f'a,"b"{n}\n' for n in range(40))  # text after a closing quote on every line


def test_leaving_out_every_readable_table_is_refused_even_when_an_unreadable_file_comes_last(tmp_path, concepts):
    root = tmp_path / "s"
    root.mkdir()
    (root / "a.csv").write_text("user,Timestamp,HR\n1,2024-03-01 08:00:00,60\n", encoding="utf-8")
    (root / "z.csv").write_text(UNPARSABLE, encoding="utf-8")
    session = SetupSession.start(root, concepts)
    session.answer("study")
    assert session.question.key == "1/include"
    with pytest.raises(AnswerError, match="at least one table"):
        session.answer("no")


def test_a_folder_with_only_unreadable_files_is_refused_up_front(tmp_path, concepts):
    root = tmp_path / "s"
    root.mkdir()
    (root / "z.csv").write_text(UNPARSABLE, encoding="utf-8")
    with pytest.raises(SetupError, match="none of the files"):
        SetupSession.start(root, concepts)


def _at(session, key, answers):
    """Answer until the question with this key is asked."""
    while session.question.key != key:
        q = session.question
        session.answer(answers.get(q.key, "" if q.suggestion is not None else NEUTRAL.get(q.id.split(":")[0], "")))


def test_an_exclusion_that_leaves_no_files_is_refused(tmp_path, concepts):
    session = SetupSession.start(_study(tmp_path), concepts)
    _at(session, "2/exclude", {**STUDY, "1/include": "no"})
    with pytest.raises(AnswerError, match="no files"):
        session.answer("user_*.csv")


def test_a_file_pattern_cannot_reach_into_another_tables_files(tmp_path, concepts):
    session = SetupSession.start(_study(tmp_path), concepts)
    _at(session, "2/exclude", {**STUDY, "1/include": "no", "2/files": "**/*.csv"})
    with pytest.raises(AnswerError, match="own table"):
        session.answer("skip")


def test_the_id_examples_use_the_files_that_are_kept(tmp_path, concepts):
    root = _study(tmp_path)
    (root / "device" / "user_03").mkdir()
    (root / "device" / "user_03" / "user_03.csv").write_text("Timestamp,HR\n2024-03-01 08:00:00,70\n", encoding="utf-8")
    session = SetupSession.start(root, concepts)
    _at(session, "2/participant_id_regex", {**STUDY, "1/include": "no", "2/exclude": "device/user_01/user_01.csv"})
    detail = session.question.suggestion_detail or ""
    assert "user_02" in detail and "user_01" not in detail


# ---------------------------------------------------------------------------- preamble lines, Excel workbooks
PREAMBLE_CSV = "Device export\nExported on,2024-03-02\n" + CSV


def test_lines_before_the_header_are_found_and_skipped(tmp_path, concepts):
    path = tmp_path / "raw" / "export.csv"
    path.parent.mkdir()
    path.write_text(PREAMBLE_CSV, encoding="utf-8")
    session = SetupSession.start(path, concepts)
    asked = {q.key: q for q in run(session, BASIC)}
    assert asked["header_row"].suggestion == "3"
    assert asked["header_row"].suggestion_detail.startswith("line 1: Device export")
    mapping = session.to_mapping()
    assert mapping["tables"][0]["read"] == {"header_row": 3}
    result = ingest_source(SourceConfig.from_mapping(mapping), path.parent, concepts)
    assert len(result.observations) == 6


def test_a_header_line_that_cannot_be_read_is_refused(tmp_path, concepts):
    path = _write(tmp_path, "note,note\n" + CSV)  # line 1 repeats a name
    session = SetupSession.start(path, concepts)
    session.answer("")
    assert session.question.suggestion == "2"
    with pytest.raises(AnswerError, match="repeated.*Enter another line"):
        session.answer("1")


def _workbook(path, sheets):
    """Write a fictional workbook: {sheet name: (rows, hidden)}."""
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook()
    book.remove(book.active)
    for name, (rows, hidden) in sheets.items():
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
        if hidden:
            sheet.sheet_state = "hidden"
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)
    return path


def _readings_rows():
    from datetime import datetime
    return [["Exported from the study app"],
            ["participant", "time", "HR"],
            [1, datetime(2024, 3, 1, 8, 0), 70], [1, datetime(2024, 3, 1, 8, 5), 72],
            [2, datetime(2024, 3, 1, 9, 0), 80]]


def test_a_worksheet_is_never_picked_for_the_analyst(tmp_path, concepts):
    path = _workbook(tmp_path / "raw" / "study.xlsx", {
        "Notes": ([["About this export"]], False), "Readings": (_readings_rows(), False), "Old": ([["x"]], True)})
    session = SetupSession.start(path, concepts)
    session.answer("")
    q = session.question
    assert q.id == "sheet" and q.suggestion is None
    assert q.choices == ("Notes", "Readings", "Old") and "Old (hidden)" in q.help
    with pytest.raises(AnswerError, match="needs an answer"):
        session.answer("")
    with pytest.raises(AnswerError, match="not one of the worksheets"):
        session.answer("readings")
    session.answer("Readings")
    assert session.question.id == "header_row" and session.question.suggestion == "2"
    asked = {q.id: q for q in run(session, {"timezone": "local", "map_column:HR": "heart_rate", "unit:HR": "/min"})}
    assert asked["timestamp_format"].suggestion == "%Y-%m-%d %H:%M:%S"  # Excel dates as ingestion reads them
    mapping = session.to_mapping()
    assert mapping["tables"][0]["files"] == {"path": "study.xlsx"}
    assert mapping["tables"][0]["read"] == {"format": "xlsx", "sheet": "Readings", "header_row": 2}
    result = ingest_source(SourceConfig.from_mapping(mapping), path.parent, concepts)
    assert len(result.observations) == 3
    assert sorted(result.observations["participant_id"].unique()) == ["study:1", "study:2"]


def test_without_the_excel_reader_the_wizard_says_how_to_install_it(tmp_path, concepts, monkeypatch):
    path = _workbook(tmp_path / "raw" / "study.xlsx", {"Readings": (_readings_rows(), False)})
    (path.parent / "other.csv").write_text(CSV, encoding="utf-8")
    monkeypatch.setitem(__import__("sys").modules, "openpyxl", None)  # as if it were not installed
    with pytest.raises(SetupError, match=r"Excel support is not installed.*pip install -e '\.\[excel\]'"):
        SetupSession.start(path, concepts)
    session = SetupSession.start(path.parent, concepts)  # in a folder, the workbook is left out
    _at(session, "2/include", {"1/timezone": "local", "1/unit:HR": "/min", "1/unit:Glucose": "mg/dL"})  # 1 other.csv
    assert "study.xlsx" in session.question.prompt and "Excel support is not installed" in session.question.prompt


def test_workbooks_in_a_folder_share_a_table_and_a_worksheet(tmp_path, concepts):
    root = tmp_path / "study"
    for n in ("01", "02"):
        _workbook(root / f"user_{n}.xlsx", {"Readings": (_readings_rows(), False), f"Notes {n}": ([["x"]], False)})
    (root / "~$user_01.xlsx").write_bytes(b"lock file left by Excel")
    session = SetupSession.start(root, concepts)
    assert len(session.tables) == 1
    asked = {q.key: q for q in run(session, {"sheet": "Readings", "timezone": "local", "participant_id_column": "participant",
                                             "map_column:HR": "heart_rate", "unit:HR": "/min"})}
    assert asked["1/sheet"].choices == ("Readings",)  # only worksheets found in every workbook
    table = session.to_mapping()["tables"][0]
    assert table["files"] == {"glob": "user_*.xlsx"}
    assert table["read"] == {"format": "xlsx", "sheet": "Readings", "header_row": 2}


def test_command_shows_the_first_lines_of_a_file_one_per_line(tmp_path, monkeypatch, capsys):
    path = tmp_path / "raw" / "export.csv"
    path.parent.mkdir()
    path.write_text(PREAMBLE_CSV, encoding="utf-8")
    _new_source(monkeypatch, ["", ""], str(path), "--concepts", *map(str, syn.CONCEPT_FILES))
    out = capsys.readouterr().out
    assert "\n    line 1: Device export\n    line 2: Exported on, 2024-03-02\n" in out


@pytest.mark.parametrize("text, line", [
    ("id,value\n1,2\n3,4,a late note\n", "1"),  # a wider data row further down is not the header
    ('"Exported" by app v2\n\n' + CSV, "3"),  # a line the CSV reader cannot parse
    (PREAMBLE_CSV, "3"),
])
def test_the_suggested_header_line(tmp_path, concepts, text, line):
    session = SetupSession.start(_write(tmp_path, text), concepts)
    session.answer("")
    assert session.question.id == "header_row" and session.question.suggestion == line


def test_a_wider_data_row_does_not_split_a_folder(tmp_path, concepts):
    root = tmp_path / "s"
    root.mkdir()
    (root / "user_1.csv").write_text("id,ts,value\n1,2024-01-01 08:00,5\n", encoding="utf-8")
    (root / "user_2.csv").write_text("id,ts,value\n2,2024-01-01 08:00,5\n2,2024-01-01 08:05,6,late note\n",
                                      encoding="utf-8")
    assert len(SetupSession.start(root, concepts).tables) == 1


def test_files_split_by_their_header_line_say_why(tmp_path, concepts):
    root = tmp_path / "s"
    root.mkdir()
    (root / "user_1.csv").write_text(CSV, encoding="utf-8")
    (root / "user_2.csv").write_text("Device export\n\n" + CSV, encoding="utf-8")
    session = SetupSession.start(root, concepts)
    assert len(session.tables) == 2
    session.answer("")
    assert "line 1" in session.question.help and "separate table" in session.question.help


@pytest.mark.parametrize("bad", ["²", "0", "two"])
def test_a_header_line_must_be_a_plain_number(source_file, concepts, bad):
    session = SetupSession.start(source_file, concepts)
    session.answer("")
    with pytest.raises(AnswerError, match="line number"):
        session.answer(bad)


def test_a_header_with_an_unnamed_column_is_named_but_not_suggested(tmp_path, concepts):
    session = SetupSession.start(_write(tmp_path, "id,value,\n1,2,x\n"), concepts)
    session.answer("")
    q = session.question
    assert q.suggestion is None and "Line 1 looks like the header" in q.help and "no name" in q.help


def test_a_folder_file_with_a_bad_header_line_can_still_be_set_up(tmp_path, concepts):
    root = _study(tmp_path)
    (root / "notes.csv").write_text("Notes export,x,x\nsubject,Sex\n1,F\n2,M\n", encoding="utf-8")
    session = SetupSession.start(root, concepts)
    # tables: 1 app, 2 device, 3 notes, 4 profile
    _at(session, "3/include", {**STUDY, "1/include": "no", "2/unit:HR": "/min"})
    assert "could not be read at line 1" in session.question.help
    _at(session, "3/header_row", {})
    assert session.question.suggestion is None
    session.answer("2")
    assert session.question.key == "3/participant_id_column" and session.question.choices == ("subject", "Sex")


# ---------------------------------------------------------------------------- long exports
LONG_CSV = (
    "participant,time,type,value\n"
    "1,2024-03-01 08:00:00,glucose,101\n"
    "1,2024-03-01 08:00:00,steps,40\n"
    "1,2024-03-01 08:05:00,glucose,99\n"
    "1,2024-03-01 08:05:00,note,felt fine\n"
    "2,2024-03-01 08:00:00,glucose,110\n"
)
LONG = {"timezone": "local", "map_column:type=glucose": "glucose_interstitial", "unit:type=glucose": "mg/dL",
        "map_column:type=steps": "step_count", "unit:type=steps": "{steps}", "map_column:type=note": "skip"}


def test_a_long_export_becomes_one_stream_per_type(tmp_path, concepts):
    path = _write(tmp_path, LONG_CSV, name="long.csv")
    session = SetupSession.start(path, concepts)
    asked = {q.key: q for q in run(session, LONG)}
    assert asked["long_type_column"].suggestion == "type"
    assert asked["long_value_column"].suggestion == "value"
    help_text = asked["long_value_column"].help
    assert "glucose, steps, note" in help_text and "sample" in help_text and "unselected" in help_text
    assert "type 'glucose'" in asked["map_column:type=glucose"].prompt
    assert asked["map_column:type=glucose"].samples == ("101", "99", "110")
    observations = session.to_mapping()["tables"][0]["observations"]
    assert [(o["stream_id"], o["column"], o["where"]) for o in observations] == [
        ("glucose", ["value"], {"column": ["type"], "equals": "glucose"}),
        ("steps", ["value"], {"column": ["type"], "equals": "steps"})]
    result = ingest_source(SourceConfig.from_mapping(session.to_mapping()), path.parent, concepts)
    assert sorted(result.observations.groupby("stream_id").size().items()) == [("glucose", 3), ("steps", 1)]
    assert list(result.unselected_values["value"]) == ["note"]  # skipped types are recorded, not ingested


def test_a_file_without_a_type_column_is_not_long(source_file, concepts):
    session = SetupSession.start(source_file, concepts)
    asked = {q.key: q for q in run(session, BASIC)}
    assert asked["long_type_column"].suggestion == "no"
    assert "long_value_column" not in asked
    assert "where" not in session.to_mapping()["tables"][0]["observations"][0]


def test_type_values_from_every_file_of_a_folder_are_listed(tmp_path, concepts):
    root = tmp_path / "s"
    root.mkdir()
    (root / "user_1.csv").write_text("time,metric,value\n2024-03-01 08:00:00,heart_rate,70\n"
                                     "2024-03-01 08:01:00,heart_rate,71\n", encoding="utf-8")
    (root / "user_2.csv").write_text("time,metric,value\n2024-03-01 08:00:00,heart_rate,80\n"
                                     "2024-03-01 08:00:00,Glucose (mg/dL),101\n", encoding="utf-8")
    session = SetupSession.start(root, concepts)
    asked = {q.key: q for q in run(session, {"1/timezone": "local", "1/participant_id_column": "file path",
                                             "1/unit:type=heart_rate": "/min",
                                             "1/map_column:type=Glucose (mg/dL)": "glucose_interstitial"})}
    assert "heart_rate, Glucose (mg/dL)" in asked["1/long_value_column"].help
    assert asked["1/map_column:type=heart_rate"].suggestion == "heart_rate"  # read from the type value
    assert asked["1/unit:type=Glucose (mg/dL)"].suggestion == "mg/dL"
    assert not any(key.startswith("1/required:") for key in asked)  # a type value is not a column
    streams = {o["stream_id"]: o for o in session.to_mapping()["tables"][0]["observations"]}
    assert streams["glucose_mg_dl"]["where"] == {"column": ["metric"], "equals": "Glucose (mg/dL)"}
    result = ingest_source(SourceConfig.from_mapping(session.to_mapping()), root, concepts)
    assert len(result.observations) == 4


def test_a_type_column_needs_another_column_for_the_values(tmp_path, concepts):
    session = SetupSession.start(_write(tmp_path, "participant,time,type\n1,2024-03-01 08:00:00,a\n"
                                                   "1,2024-03-01 08:01:00,a\n"), concepts)
    _at(session, "long_type_column", {"timezone": "local"})
    with pytest.raises(AnswerError, match="another for the values"):
        session.answer("type")


def test_command_names_a_type_value_plainly(tmp_path, monkeypatch, capsys):
    path = _write(tmp_path, LONG_CSV, name="long.csv")
    _new_source(monkeypatch, ["", "", "", "", "", "", "local", "no", "", ""], str(path),
                "--concepts", *map(str, syn.CONCEPT_FILES))
    out = capsys.readouterr().out
    assert "Which concept does type 'glucose' measure?" in out and "type=" not in out


def test_type_values_are_matched_without_surrounding_spaces_as_ingestion_does(tmp_path, concepts):
    path = _write(tmp_path, LONG_CSV.replace(",glucose,", ", glucose ,"), name="long.csv")
    session = SetupSession.start(path, concepts)
    run(session, LONG)
    observations = session.to_mapping()["tables"][0]["observations"]
    assert observations[0]["where"] == {"column": ["type"], "equals": "glucose"}
    result = ingest_source(SourceConfig.from_mapping(session.to_mapping()), path.parent, concepts)
    assert (result.observations["stream_id"] == "glucose").sum() == 3


def test_a_wide_file_with_a_type_like_column_is_not_suggested_as_long(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,HR,Meal Type\n1,2024-03-01 08:00:00,70,Breakfast\n"
                            "1,2024-03-01 08:05:00,72,Breakfast\n")
    session = SetupSession.start(path, concepts)
    _at(session, "long_type_column", {"timezone": "local"})
    assert session.question.suggestion == "no"


def test_error_codes_of_a_type_are_described_plainly(tmp_path, concepts):
    session = SetupSession.start(_write(tmp_path, LONG_CSV, name="long.csv"), concepts)
    run(session, {**LONG, "error_codes:type=glucose": "999", "error_codes_evidence:type=glucose": "data dictionary"})
    assert "type=" not in yaml.safe_dump(session.to_mapping())


def test_type_values_are_read_from_a_bounded_number_of_files(tmp_path, concepts):
    from pghd_ready.core import setup_session
    root = tmp_path / "s"
    root.mkdir()
    for n in range(setup_session.TYPE_SAMPLE_FILES + 3):
        (root / f"user_{n:02d}.csv").write_text(f"time,metric,value\n2024-03-01 08:00:00,m{n},1\n"
                                                f"2024-03-01 08:01:00,m{n},2\n", encoding="utf-8")
    session = SetupSession.start(root, concepts)
    _at(session, "1/long_value_column", {"1/timezone": "local", "1/participant_id_column": "file path"})
    listed = session.question.help.split("Types found: ", 1)[1].split(".", 1)[0].split(", ")
    assert listed == [f"m{n}" for n in range(setup_session.TYPE_SAMPLE_FILES)]
    assert f"{setup_session.TYPE_SAMPLE_FILES} files" in session.question.help


def test_the_type_and_value_columns_must_be_in_every_file(tmp_path, concepts):
    root = tmp_path / "s"
    root.mkdir()
    (root / "user_1.csv").write_text("time,metric,value\n2024-03-01 08:00:00,steps,4\n2024-03-01 08:01:00,steps,5\n",
                                     encoding="utf-8")
    (root / "user_2.csv").write_text("time,value\n2024-03-01 08:00:00,4\n", encoding="utf-8")
    session = SetupSession.start(root, concepts)
    _at(session, "1/long_type_column", {"1/timezone": "local", "1/participant_id_column": "file path"})
    with pytest.raises(AnswerError, match="1 of 2 files"):
        session.answer("metric")


def test_a_column_named_no_keeps_its_samples(tmp_path, concepts):
    path = _write(tmp_path, "participant,time,no,value\n1,2024-03-01 08:00:00,5,6\n1,2024-03-01 08:01:00,7,8\n")
    session = SetupSession.start(path, concepts)
    asked = {q.key: q for q in run(session, {"timezone": "local", "map_column:no": "heart_rate", "unit:no": "/min",
                                             "map_column:value": "skip"})}
    assert asked["long_type_column"].choices.count("no") == 1
    assert asked["map_column:no"].samples == ("5", "7")


# ---------------------------------------------------------------------------- round trip: the wearable demo
# Answers that rebuild the synthetic wearable demo configuration through the wizard. Not covered by the wizard, so
# left out here and compared without: meal events and their event schema, one stream read from two column names
# (HR / Heart Rate), device labels, native sampling intervals, stream flags, range rules, and the profile file (its
# header repeats 'Time', which the wizard refuses).
DEMO_ANSWERS = {
    "source_name": "wearable_demo",
    # table 1: the long-format app export
    "1/participant_id_format": "3", "1/timezone": "offset",
    "1/map_column:type=glucose": "glucose_interstitial", "1/unit:type=glucose": "mmol/L",
    "1/sampling_origin:type=glucose": "native", "1/sampling_origin_documented:type=glucose": "yes",
    "1/sampling_origin_evidence:type=glucose": "README.md, section 'Fictional data dictionary': each app export row "
                                               "is one reading as recorded, not interpolated",
    "1/map_column:type=steps": "skip", "1/map_column:type=Glucose": "skip",
    # table 2: one device file per participant
    "2/participant_id_format": "3", "2/timezone": "Europe/Berlin", "2/timezone_documented": "no",
    "2/timezone_rationale": "The fictional device export carries no timezone information; the demo study site is "
                            "assumed to be in Berlin.",
    "2/map_column:Sensor A": "glucose_interstitial", "2/unit:Sensor A": "mg/dL", "2/required:Sensor A": "yes",
    "2/map_column:Sensor B ": "glucose_interstitial", "2/unit:Sensor B ": "mg/dL",
    "2/unit:HR": "/min", "2/unit:Heart Rate": "/min",
    "2/map_column:Activity x10": "physical_activity_met", "2/unit:Activity x10": "{MET}", "2/scale:Activity x10": "0.1",
    "2/scale_documented:Activity x10": "yes",
    "2/scale_evidence:Activity x10": "README.md, section 'Fictional data dictionary': 'Activity x10' is MET "
                                     "multiplied by 10",
    **{f"2/map_column:{col}": "skip" for col in ("Unnamed: 0", "Meal", "Kcal", "Carbs", "Amount", "Photo", "Note")},
    # table 3: the profile file cannot be set up by the wizard
    "3/include": "no",
}


def test_the_wizard_rebuilds_the_wearable_demo_configuration(tmp_path, concepts):
    root = syn.write_wide_source(tmp_path / "raw")
    session = SetupSession.start(root, concepts)
    run(session, DEMO_ANSWERS)
    rebuilt = ingest_source(SourceConfig.from_mapping(yaml.safe_load(session.to_yaml())), root, concepts)
    demo = ingest_source(SourceConfig.from_yaml(syn.DEMO_CONFIG), root, concepts)

    def readings(result):
        obs = result.observations
        return sorted(zip(obs["participant_id"], obs["concept"], obs["timestamp"].astype(str), obs["value"].astype(str),
                          obs["is_interpolated"].astype(str)))

    def rejected(result):
        rej = result.rejected_records
        rej = rej[rej["table"].isin(["app_export", "device_export"])]
        return sorted(zip(rej["source_file"], rej["source_row"], rej["reason"]))

    assert len(readings(demo)) > 20
    assert readings(rebuilt) == readings(demo)
    assert rejected(rebuilt) == rejected(demo)
    tables = {t["name"]: t for t in session.to_mapping()["tables"]}
    assert set(tables) == {"app_export", "device_export"}
    assert tables["app_export"]["observations"][0]["where"] == {"column": ["type"], "equals": "glucose"}
    assert tables["device_export"]["timestamp"]["assume_timezone"] == "Europe/Berlin"
