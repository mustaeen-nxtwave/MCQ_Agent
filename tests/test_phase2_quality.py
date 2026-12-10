"""
Phase 2 quality requirements (regressions from the Phase 1.1 live benchmark):

  1. Two options must not lead with the same answer value (#3: "About 200 hours" twice).
  2. The keyed answer must be fully supported by the supplied source (#9: "at the
     0.25 W rating is unsafe" when the source only says exceeding it is a problem).
"""

import pytest

from mcq_agent.config import Settings
from mcq_agent.critic import enforce_single_answer
from mcq_agent.generator import DEFAULT_PROMPT_EXAMPLES, prompt_examples
from mcq_agent.reframer import FailureKind, route_critic_failure, route_validator_failure
from mcq_agent.validators import run_all_validators_named, validate_distinct_answer_values

from tests.fakes import FIXTURE_LESSON, REPO_ROOT, make_critique, make_mcq


def test_3_duplicate_answer_values_are_detected():
    mcq = make_mcq(
        "An IoT sensor node has a 1800 mAh battery and draws an average of 9 mA. How long will it last?",
        correct="About 200 hours, obtained by dividing battery capacity by average current",
        distractors=("About 200 hours, calculated using the peak current draw instead",
                     "About 16200 hours, obtained by multiplying capacity by current",
                     "About 1800 hours, by treating the mAh rating as the runtime"),
        correct_index=3)
    ok, reason = validate_distinct_answer_values(mcq)
    assert not ok and "A/D" in reason


@pytest.mark.parametrize("options", [
    ("Approximately 1.1 V", "Approximately 2.2 V", "Approximately 1.65 V", "Approximately 3.3 V"),
    ("2 A, because the supply is rated for it", "2 mA, scaled by the resistance",
     "5 mA, set by the load", "10 mA, from the wattage"),            # 2 A ≠ 2 mA
    ("Safe — 25 mW", "Unsafe — 500 mW", "Safe — 50 mW", "Unsafe — 250 mW"),  # value not leading
])
def test_distinct_values_are_not_flagged(options):
    mcq = make_mcq("Which value is correct?", correct=options[0], distractors=options[1:])
    assert validate_distinct_answer_values(mcq)[0]


def test_duplicate_answer_values_route_to_a_distractor_repair():
    route = route_validator_failure(["distinct_answer_values"])
    assert (route.action, route.reframe_class) == ("repair", "C")


def test_duplicate_answer_values_runs_in_the_pipeline_checks(tmp_path):
    from mcq_agent.parser import parse_markdown
    from mcq_agent.schemas import Difficulty, MCQConfig, QuestionType

    mcq = make_mcq("Which runtime is right?", correct="About 200 hours, by average current",
                   distractors=("About 200 hours, by peak current", "About 50 hours, by peak",
                                "About 1800 hours, from mAh"))
    config = MCQConfig(num_questions=1, difficulty=Difficulty.MEDIUM,
                       question_type=QuestionType.SINGLE_CORRECT)
    names = [n for n, _r in run_all_validators_named(mcq, parse_markdown(FIXTURE_LESSON),
                                                      config, Settings())]
    assert "distinct_answer_values" in names


ISSUE_9 = ("The keyed answer treats operating exactly at the 0.25 W rating as unsafe; the source "
           "only states that exceeding the rating makes the resistor hot or fail.")


def test_9_outside_knowledge_answer_routes_to_regeneration():
    critique = make_critique(False, [ISSUE_9], answer_fully_supported=False,
                             distractors_plausible=True)
    route = route_critic_failure(critique)
    assert route.kind is FailureKind.SCOPE_FAILURE and route.action == "regenerate"


def test_9_critic_pass_without_source_support_is_overridden():
    critique = make_critique(True, answer_fully_supported=False)
    enforced = enforce_single_answer(critique)
    assert not enforced.passes
    assert "outside the source" in enforced.issues[-1]


def test_critic_prompt_asks_for_source_support():
    prompt = (REPO_ROOT / "prompts" / "critic.txt").read_text(encoding="utf-8")
    assert "answer_fully_supported" in prompt and "outside knowledge" in prompt


def test_prompt_examples_come_from_the_spec_or_neutral_defaults():
    assert prompt_examples(Settings(spec_file=None)) is DEFAULT_PROMPT_EXAMPLES
    iot = prompt_examples(Settings(spec_file=str(REPO_ROOT / "specs" / "applied_iot.yaml")))
    assert "MQTT" in iot.anti_patterns
    neutral = " ".join(DEFAULT_PROMPT_EXAMPLES.model_dump().values())
    assert not [t for t in ("IoT", "MQTT", "ESP32", "ROS", "rclpy") if t in neutral]
