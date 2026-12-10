"""Deterministic benchmark scoring (mcq_agent.evaluation)."""

import json

from mcq_agent.evaluation import evaluate, load_questions
from mcq_agent.parser import parse_markdown

from tests.fakes import FIXTURE_LESSON, make_mcq


def _record(mcq, **changes):
    record = json.loads(mcq.model_dump_json())
    record.update(changes)
    return record


def test_clean_question_passes_all_checks():
    report = evaluate([_record(make_mcq("Why do clouds form over a warm lake?"))],
                      sources=[parse_markdown(FIXTURE_LESSON)])
    assert report["deterministic_pass_rate"] == 1.0
    assert report["failures_by_check"] == {}
    assert "source_grounding" in report["checks_run"]


def test_flags_all_of_the_above_key_mismatch_and_duplicates():
    good = make_mcq("Why do clouds form over a warm lake?")
    aota = make_mcq("Which processes move water between land and sky?", correct="All of the above",
                    distractors=("Only evaporation", "Only transpiration", "Only runoff"))
    wrong_key = _record(
        make_mcq("What makes rain fall from a cloud?", correct_index=2,
                 correct="Droplets merge until updrafts cannot hold them",
                 distractors=("Clouds cool until every droplet freezes solid",
                              "Wind pushes the whole cloud toward the ground",
                              "Dust particles dissolve and weigh the cloud down")),
        explanation="The correct answer is A because droplets merge.")
    duplicate = _record(make_mcq("Why do clouds form over a warm lake today?"))

    report = evaluate([_record(good), _record(aota), wrong_key, duplicate])

    assert report["failures_by_check"]["no_all_none_of_above"] == 1
    assert report["failures_by_check"]["explanation_key_agreement"] == 1
    assert report["duplicates"] == 1
    assert report["deterministic_pass_rate"] == 0.25


def test_numeric_options_are_not_near_identical_but_reworded_copies_are():
    numeric = make_mcq("What is V_out of the divider?", correct="Approximately 1.1 V",
                       distractors=("Approximately 2.2 V", "Approximately 1.65 V",
                                    "Approximately 3.3 V"))
    copied = make_mcq("Why does the lamp flicker at dusk?",
                      correct="Sensor noise crosses the single threshold",
                      distractors=("Sensor noise crosses the single threshold.",
                                   "The loop interval is far too short",
                                   "The lamp light reaches the sensor"))

    report = evaluate([_record(numeric), _record(copied)])

    assert report["questions"][0]["failures"] == {}
    assert "no_duplicate_options" in report["questions"][1]["failures"]


def test_load_questions_strips_difficulty_suffix_and_reports_positions(tmp_path):
    path = tmp_path / "run_accepted.json"
    path.write_text(json.dumps([
        _record(make_mcq("Why do clouds form? (Medium)", correct_index=0)),
        _record(make_mcq("What is runoff in a paved city? (Medium)", correct="Water flowing over land",
                         distractors=("Water stored deep underground", "Water rising as vapour",
                                      "Water trapped in leaves"), correct_index=0)),
    ]))

    questions = load_questions([path])
    report = evaluate(questions)

    assert questions[0]["question"] == "Why do clouds form?"
    assert report["answer_positions"] == {"A": 2}
    assert report["answer_position_max_share"] == 1.0
    assert report["by_tag"]["difficulty"]["medium"]["count"] == 2
