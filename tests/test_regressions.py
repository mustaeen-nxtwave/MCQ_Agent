"""
Permanent regression tests for defects seen in the Phase 1 live benchmark
(benchmarks/applied_iot_v0_phase1_live). Texts are the real ones from that run.

  #2   length-parity repair leaked rationale into an option
  #8   distractor repair created a second defensible answer
  #9   wrong-key Critic failure routed to a distractor repair
  #4/#10 paraphrased (semantic) duplicate missed by the wording check
"""

import pytest

from mcq_agent.config import DuplicateDetection
from mcq_agent.critic import enforce_single_answer
from mcq_agent.pipeline import run_pipeline
from mcq_agent.reframer import FailureKind, route_critic_failure, route_validator_failure
from mcq_agent.schemas import Difficulty, MCQConfig, QuestionType
from mcq_agent.similarity import (
    DuplicateVerdict,
    concept_overlap,
    find_concept_duplicate,
    find_near_duplicate,
)
from mcq_agent.validators import validate_no_rationale_leakage

from tests.fakes import (
    FIXTURE_LESSON,
    FakeLLMClient,
    make_concept_map,
    make_critique,
    make_mcq,
    make_settings,
    mcq_list,
)

# ---------------------------------------------------------------------------
# #2 — rationale leakage from a length-parity repair
# ---------------------------------------------------------------------------

LEAKY_OPTION_2 = ("It stays the same, because the voltage across the resistor has not changed, "
                  "and students may assume voltage alone determines the power dissipated")


def test_2_rationale_language_in_option_is_detected():
    mcq = make_mcq("A resistor across a fixed 5 V supply is halved. What happens to its power?",
                   correct="It doubles, because P equals V squared over R at constant voltage",
                   distractors=("It quadruples, because both voltage and current double",
                                "It halves, because power is proportional to resistance",
                                LEAKY_OPTION_2))
    ok, reason = validate_no_rationale_leakage(mcq)
    assert not ok and "students may" in reason


@pytest.mark.parametrize("clean_option", [
    "Assume the multimeter is faulty and repeat the measurement",   # "assume" in a real option
    "The resistor is operating correctly and consuming no power",
    "Students' lab benches share one supply, so the voltage drops",
])
def test_2_ordinary_options_are_not_flagged(clean_option):
    mcq = make_mcq("What explains the reading?", correct="An open break stops all current",
                   distractors=(clean_option, "The supply has failed completely",
                                "The meter leads are reversed"))
    assert validate_no_rationale_leakage(mcq)[0]


def _config(n):
    return MCQConfig(num_questions=n, difficulty=Difficulty.MEDIUM,
                     question_type=QuestionType.SINGLE_CORRECT, max_regeneration_attempts=0)


def test_2_leaky_length_repair_is_rejected_before_the_critic(tmp_path):
    too_long = make_mcq(
        "A resistor across a fixed 5 V supply has its resistance halved. What happens to its power?",
        correct=("It doubles, because lowering resistance raises current and the power formula at "
                 "constant voltage is P equals V squared over R"),
        distractors=("It quadruples overall", "It halves overall", "It stays the same"),
    )
    leaky_fix = make_mcq(too_long.question,
                         correct="It doubles, because P equals V squared over R at constant voltage",
                         distractors=("It quadruples, because both voltage and current double",
                                      "It halves, because power is proportional to resistance",
                                      LEAKY_OPTION_2))
    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(too_long)],
        "CritiqueResult": lambda prompt: make_critique(True),
        "MCQ": [leaky_fix],
    })

    run = run_pipeline(FIXTURE_LESSON, _config(1), make_settings(tmp_path), client,
                       output_dir=tmp_path / "out")

    assert run.passed_count == 0
    assert client.count("MCQ") == 1                 # the length repair was attempted
    assert client.count("CritiqueResult") == 0      # but its leaky output never reached the Critic
    assert any("rationale/meta language" in " ".join(c.issues) for _m, c in run.rejected_mcqs)


# ---------------------------------------------------------------------------
# #8 — a distractor repair that creates a second defensible answer
# ---------------------------------------------------------------------------

def test_8_critic_pass_with_two_defensible_answers_is_overridden():
    critique = make_critique(True, defensible_answer_count=2)
    enforced = enforce_single_answer(critique)
    assert not enforced.passes
    assert "2 defensible answers" in enforced.issues[-1]


def test_8_repaired_distractor_that_is_also_valid_is_not_accepted(tmp_path):
    original = make_mcq(
        "FAILME: A voltmeter across a resistor in a powered series circuit reads 0 V. What does it indicate?",
        correct="No current flows, pointing to an open break elsewhere in the loop",
        distractors=("The supply has dropped to zero because the load draws too much",
                     "The resistor dissipates maximum power at thermal equilibrium",
                     "The meter leads are reversed so the reading shows as zero"))
    repaired = make_mcq(
        "A voltmeter across a resistor in a powered series circuit reads 0 V. What does it indicate?",
        correct="No current flows, pointing to an open break elsewhere in the loop",
        distractors=("The supply has dropped to zero because the load draws too much",
                     "The component has shorted and current still flows through it",
                     "The meter leads are reversed so the reading shows as zero"))

    def critic(prompt):
        if "FAILME" in prompt.split("<mcq_to_evaluate>")[-1]:
            return make_critique(False, ["Distractor C is implausible and self-contradictory"])
        # The Critic marks it as passing but counts two defensible answers.
        return make_critique(True, defensible_answer_count=2)

    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(original)],
        "CritiqueResult": critic,
        "MCQ": [repaired],
    })

    run = run_pipeline(FIXTURE_LESSON, _config(1), make_settings(tmp_path), client,
                       output_dir=tmp_path / "out")

    assert client.count("MCQ") == 1                 # distractor repair was attempted
    assert run.passed_count == 0                    # but its second valid answer was caught
    assert "defensible answers" in " ".join(run.rejected_mcqs[-1][1].issues)


# ---------------------------------------------------------------------------
# #9 — wrong-key failure must regenerate, never take a distractor repair
# ---------------------------------------------------------------------------

ISSUE_9 = ("CRITICAL: The marked correct answer (D, ~250 hours) is mathematically wrong. The "
           "correct weighted-average current is (0.1 × 50) + (0.9 × 1) = 5.9 mA, giving 339 hours.")


def test_9_wrong_key_routes_to_regeneration():
    critique = make_critique(False, [ISSUE_9], matches_marked_answer=False)
    route = route_critic_failure(critique)
    assert route.kind is FailureKind.WRONG_KEY
    assert route.action == "regenerate" and route.reframe_class is None


def test_9_wrong_key_text_overrides_inconsistent_booleans():
    # The Critic's booleans blame only a distractor, but its issue says the key is wrong.
    critique = make_critique(False, [ISSUE_9])
    assert route_critic_failure(critique).action == "regenerate"


def test_9_pipeline_regenerates_instead_of_repairing(tmp_path):
    wrong_key = make_mcq("FAILME: A 2000 mAh battery runs a sensor at 50 mA for 10% of the time. Runtime?",
                         correct="About 250 hours using the weighted average current",
                         distractors=("About 40 hours using only the active current",
                                      "About 2000 hours using only the sleep current",
                                      "About 80 hours using the simple mean current"))
    regenerated = make_mcq("A sensor's battery lasts longer after duty cycling. Which current sets runtime?",
                           correct="The time-weighted average current over the cycle",
                           distractors=("The peak current drawn while transmitting",
                                        "The sleep current alone during idle periods",
                                        "The supply's maximum rated output current"))

    def critic(prompt):
        if "FAILME" in prompt.split("<mcq_to_evaluate>")[-1]:
            return make_critique(False, [ISSUE_9], matches_marked_answer=False)
        return make_critique(True)

    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(wrong_key), mcq_list(regenerated)],
        "CritiqueResult": critic,
        "MCQ": [],                                  # a distractor repair must not happen
    })
    config = _config(1).model_copy(update={"max_regeneration_attempts": 1})

    run = run_pipeline(FIXTURE_LESSON, config, make_settings(tmp_path), client,
                       output_dir=tmp_path / "out")

    assert client.count("MCQ") == 0
    assert [m.question for m in run.final_mcqs] == [regenerated.question]


# ---------------------------------------------------------------------------
# #4/#10 — paraphrased duplicate
# ---------------------------------------------------------------------------

Q4 = {"question": "A student is troubleshooting a series LED circuit that produces no light. Which of "
                  "the following represents the correct priority order for fault-finding steps?",
      "options": [{"text": "Safety check → Verify supply voltage → Inspect wiring connections → "
                           "Examine components", "is_correct": True},
                  {"text": "Verify supply voltage → Safety check → Examine components → Inspect wiring",
                   "is_correct": False}]}
Q10 = {"question": "A student's LED circuit is completely dead. Which sequence correctly describes the "
                   "recommended order of fault-finding steps?",
       "options": [{"text": "Visually inspect the circuit for damage and remove power if unsafe → "
                            "Confirm the correct voltage is present at the circuit terminals → Trace "
                            "every wire against the schematic → Measure voltages across each part",
                    "is_correct": True},
                   {"text": "Trace every wire against the schematic → Confirm the voltage → Inspect "
                            "for damage → Measure voltages", "is_correct": False}]}
Q_USB = {"question": "A USB adapter is rated 5 V, 2 A. A 1 kΩ resistor is connected. What current flows?",
         "options": [{"text": "5 mA, set by the load resistance", "is_correct": True}]}


def test_4_10_wording_check_misses_the_paraphrase():
    match, _scores = find_near_duplicate(Q10, [Q4], DuplicateDetection())
    assert match is None


def test_4_10_concept_layer_sends_the_pair_to_the_judge():
    rules = DuplicateDetection()
    assert concept_overlap(Q10, Q4) >= rules.concept_overlap_threshold
    judged = []

    def judge(a, b):
        judged.append((a["question"], b["question"]))
        return True

    match, _best = find_concept_duplicate(Q10, [Q4], rules, judge)

    assert match is Q4 and len(judged) == 1


def test_unrelated_question_never_reaches_the_judge():
    rules = DuplicateDetection()
    assert concept_overlap(Q_USB, Q4) < rules.concept_overlap_threshold

    def judge(a, b):
        raise AssertionError("judge must not be called for clearly distinct questions")

    match, _best = find_concept_duplicate(Q_USB, [Q4], rules, judge)
    assert match is None


def test_4_10_semantic_duplicate_rejected_in_pipeline(tmp_path):
    first = make_mcq(Q4["question"], correct="Safety, then supply voltage, then wiring, then parts",
                     distractors=("Supply voltage, then safety, then parts, then wiring",
                                  "Wiring, then supply voltage, then safety, then parts",
                                  "Parts, then wiring, then safety, then supply voltage"))
    paraphrase = make_mcq(Q10["question"],
                          correct="Inspect for damage, confirm the voltage, trace wiring, measure parts",
                          distractors=("Trace wiring, confirm the voltage, inspect, measure parts",
                                       "Confirm the voltage, inspect, measure parts, trace wiring",
                                       "Measure parts, trace wiring, inspect, confirm the voltage"))
    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(first), mcq_list(paraphrase)],
        "CritiqueResult": lambda prompt: make_critique(True),
        "DuplicateVerdict": lambda prompt: DuplicateVerdict(same_objective=True,
                                                            reason="same fault-finding order"),
    })

    run = run_pipeline(FIXTURE_LESSON, _config(2), make_settings(tmp_path, guarantee_n_retries=1),
                       client, output_dir=tmp_path / "out")

    assert [m.question for m in run.final_mcqs] == [first.question]
    assert client.count("DuplicateVerdict") >= 1
    assert client.count("CritiqueResult") == 1      # the duplicate never reached the Critic


# ---------------------------------------------------------------------------
# Phase 1.1 benchmark crash — 529 Overloaded aborted the whole run
# ---------------------------------------------------------------------------

def test_overloaded_529_is_retried():
    import anthropic

    from mcq_agent.llm_client import AnthropicClient

    client = AnthropicClient(api_key="sk-ant-test", default_model="claude-sonnet-4-6")
    assert anthropic.OverloadedError in client._retryable


def test_failed_critic_call_rejects_only_that_question(tmp_path):
    import json

    first = make_mcq("BOOM: Why does a puddle shrink on a sunny afternoon?",
                     correct="Liquid water gains heat and leaves as vapour",
                     distractors=("Vapour cools and settles back as dew",
                                  "Rain from passing clouds refills it slowly",
                                  "Ice crystals form and sink into cracks"))
    second = make_mcq("Why does a bathroom mirror fog during a hot shower?")

    def critic(prompt):
        if "BOOM" in prompt.split("<mcq_to_evaluate>")[-1]:
            raise RuntimeError("529 Overloaded after retries")
        return make_critique(True)

    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(first, second)],
        "CritiqueResult": critic,
    })

    run = run_pipeline(FIXTURE_LESSON, _config(1), make_settings(tmp_path), client,
                       output_dir=tmp_path / "out")

    assert [m.question for m in run.final_mcqs] == [second.question]
    metrics = json.loads(next((tmp_path / "out").glob("*_metrics.json")).read_text())
    assert metrics["api_errors"] == 1


# ---------------------------------------------------------------------------
# Routing table
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("fields, kind, action, reframe_class", [
    ({"matches_marked_answer": False}, FailureKind.WRONG_KEY, "regenerate", None),
    ({"uniquely_correct": False}, FailureKind.AMBIGUOUS_ANSWER, "regenerate", None),
    ({"defensible_answer_count": 2}, FailureKind.AMBIGUOUS_ANSWER, "regenerate", None),
    ({"source_grounded": False}, FailureKind.SCOPE_FAILURE, "regenerate", None),
    ({"on_topic": False}, FailureKind.SCOPE_FAILURE, "regenerate", None),
    ({"clear_wording": False}, FailureKind.INCORRECT_LOGIC, "regenerate", None),
    ({"distractors_plausible": False}, FailureKind.BAD_DISTRACTOR, "repair", "C"),
    ({"length_parity": False, "distractors_plausible": True}, FailureKind.LENGTH_PARITY,
     "repair", "A"),
    ({"distractors_plausible": False, "matches_marked_answer": False}, FailureKind.WRONG_KEY,
     "regenerate", None),
])
def test_critic_failure_routing(fields, kind, action, reframe_class):
    route = route_critic_failure(make_critique(False, ["issue"], **fields))
    assert (route.kind, route.action, route.reframe_class) == (kind, action, reframe_class)


@pytest.mark.parametrize("names, action, reframe_class", [
    (["length_parity"], "repair", "A"),
    (["source_grounding"], "repair", "B"),
    (["source_grounding", "length_parity"], "repair", "E"),
    (["unique_options"], "repair", "C"),
    (["rationale_leakage", "length_parity"], "repair", "C"),
    (["explanation_key_agreement"], "regenerate", None),
    (["source_grounding", "unique_options"], "regenerate", None),
    (["option_count"], "reject", None),
    (["duplicate"], "reject", None),
    (["length_parity", "giveaway"], "reject", None),
])
def test_validator_failure_routing(names, action, reframe_class):
    route = route_validator_failure(names)
    assert (route.action, route.reframe_class) == (action, reframe_class)
