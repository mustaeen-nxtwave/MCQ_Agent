"""Fixes from the human review of the Phase 5.5 RMA benchmark (offline).

Q3 — the source names two possible causes, the stem rules neither out, yet one is keyed.
Q6 — the key is correct but the explanation's numbers for the distractors are wrong.
"""

from __future__ import annotations

import json
from collections import Counter

import pytest

from mcq_agent.authoring import (
    DraftOption,
    QuestionDraft,
    admits_alternatives,
    author_blueprint,
    unshown_option_values,
)
from mcq_agent.quality import FailureCode, FamilyCritique, decide_critique, route

from tests.fakes import REPO_ROOT, FakeLLMClient
from tests.test_authoring import (
    Generator,
    _check,
    critique,
    good,
    passing_critic,
    settings_for,
    world,  # noqa: F401 — fixture
)

REVIEWED = REPO_ROOT / "benchmarks" / "applied_iot_v0_phase5_5_rma" / "run1" / "review_sheet.json"


def reviewed(n: int) -> QuestionDraft:
    """Question n (1-based) of the human-reviewed Phase 5.5 RMA run, as a draft."""
    item = json.loads(REVIEWED.read_text(encoding="utf-8"))["items"][n - 1]
    return QuestionDraft(
        stem=item["stem"], solution=item["worked_solution"]["solution"],
        result=item["worked_solution"]["result"],
        options=[DraftOption(label=l, text=t) for l, t in item["options"].items()],
        correct_label=item["key"], explanation=item["explanation"],
        source_excerpt=item["source_excerpt"], source_ref=item["source"]["id"])


def as_checked(draft: QuestionDraft) -> QuestionDraft:
    """Point the draft at the shared test section so only the checks under test can fire."""
    from tests.test_authoring import SECTION_TEXT
    return draft.model_copy(update={"source_ref": "rm:section-2",
                                    "source_excerpt": SECTION_TEXT[:60]})


# ---------------------------------------------------------------------------
# Q3 — ambiguity: several causes in the source, none ruled out by the stem
# ---------------------------------------------------------------------------

def test_reviewed_q3_is_rejected_as_ambiguous():
    draft = reviewed(3)
    assert "the solution says more than one answer fits" in admits_alternatives(draft)
    codes = _check(as_checked(draft))
    assert FailureCode.AMBIGUOUS in codes and route(codes) == "regenerate"


UNDERSPECIFIED = good().model_copy(update={
    "stem": "A 5.0 V circuit with a 220 Ω resistor and an LED shows only 1.8 V across the "
            "resistor. Which of the following best explains the discrepancy?",
    "solution": "By KVL the LED drops 3.2 V. Two explanations are plausible: the LED's forward "
                "voltage is higher than assumed, or the supply is lower than 5.0 V.",
    "result": "LED forward voltage higher than assumed"})


def test_working_that_admits_two_causes_is_rejected():
    assert FailureCode.AMBIGUOUS in _check(UNDERSPECIFIED)


def test_a_stem_that_rules_the_alternative_out_is_fine():
    determined = UNDERSPECIFIED.model_copy(update={
        "stem": "A circuit's supply is measured at exactly 5.0 V; with a 220 Ω resistor and an "
                "LED, only 1.8 V appears across the resistor. Which best explains this?",
        "solution": "The supply is measured at 5.0 V, so by KVL the LED drops 5.0 − 1.8 = 3.2 V: "
                    "its forward voltage is higher than the assumed 2.0 V."})
    assert admits_alternatives(determined) is None
    assert FailureCode.AMBIGUOUS not in _check(determined)


@pytest.mark.parametrize("n", [10, 9])
def test_distinguishing_questions_and_confirmations_are_not_flagged(n):
    # Q10 asks which measurement tells the causes apart; Q9's working says
    # "also consistent with KCL" as a confirmation, not an alternative.
    assert admits_alternatives(reviewed(n)) is None


def test_critic_must_judge_unique_determination_beyond_the_options():
    assert "key_uniquely_determined" in FamilyCritique.model_json_schema()["properties"]
    prompt = (REPO_ROOT / "prompts" / "family_critic.txt").read_text(encoding="utf-8")
    assert "even when the other possibilities are not among the options" in prompt
    codes = decide_critique(critique(key_uniquely_determined=False, defensible_answer_count=1),
                            "A", is_variant=False)
    assert codes == {FailureCode.AMBIGUOUS} and route(codes) == "regenerate"


def test_critic_flagged_ambiguity_is_regenerated_not_accepted(world, tmp_path):
    seen = Counter()

    def critic(prompt):
        seen["n"] += 1
        if seen["n"] == 1:
            return critique(key_uniquely_determined=False, rationale="supply could be low too")
        return passing_critic(prompt)
    spec, bundle, artifact, blueprint = world()
    gen = Generator()
    client = FakeLLMClient({"QuestionDraft": gen, "FamilyCritique": critic})
    dataset = author_blueprint(blueprint, spec, settings_for(tmp_path, critic_concurrency=1),
                               client, bundle, artifact.scope)
    first = next(q for q in dataset.questions if q.path == "after_regeneration")
    assert first.rejected_drafts[0]["codes"] == ["ambiguous"]
    assert not dataset.failed_slots


def test_generator_is_told_to_rule_alternatives_out():
    prompt = (REPO_ROOT / "prompts" / "family_generator.txt").read_text(encoding="utf-8")
    assert "the stem must state the information that rules out all but one" in prompt


# ---------------------------------------------------------------------------
# Q6 — correct key, wrong explanation arithmetic
# ---------------------------------------------------------------------------

def power_draft(explanation: str) -> QuestionDraft:
    return good().model_copy(update={
        "stem": "A 330 Ω resistor is connected across a 12 V supply. What power does it dissipate?",
        "solution": "P = 12² ÷ 330 = 144 ÷ 330 ≈ 0.436 W", "result": "0.436 W",
        "options": [DraftOption(label=l, text=t) for l, t in zip(
            "ABCD", ["Approximately 0.436 W", "Approximately 0.218 W", "Approximately 0.036 W",
                     "Approximately 0.872 W"])],
        "correct_label": "A", "explanation": explanation})


def test_reviewed_q6_unshown_distractor_arithmetic_is_caught():
    draft = reviewed(6)
    assert set(unshown_option_values(draft)) == {"A", "B"}       # 0.044 W and 0.218 W
    codes = _check(as_checked(draft))
    assert FailureCode.EXPLANATION_WORDING in codes and route(codes) == "repair"


def test_wrong_calculation_in_the_explanation_is_rejected_even_with_a_correct_key():
    draft = power_draft("P = 144 ÷ 330 ≈ 0.436 W. The 0.036 W option results from using "
                        "V ÷ R: 12 ÷ 330 = 0.044 W.")
    codes = _check(draft)
    assert FailureCode.INCORRECT_CALCULATION in codes and route(codes) == "regenerate"
    key_wrong_in_explanation = power_draft("P = 144 ÷ 330 = 0.536 W, so the answer is 0.436 W.")
    assert FailureCode.INCORRECT_CALCULATION in _check(key_wrong_in_explanation)


def test_shown_and_correct_distractor_arithmetic_passes():
    draft = power_draft("P = 144 ÷ 330 ≈ 0.436 W. The 0.218 W option results from halving the "
                        "answer: 0.436 ÷ 2 = 0.218 W. The 0.036 W option comes from forgetting to "
                        "square: 12 ÷ 330 ≈ 0.036 W.")
    assert unshown_option_values(draft) == []
    codes = _check(draft)
    assert FailureCode.INCORRECT_CALCULATION not in codes
    assert FailureCode.EXPLANATION_WORDING not in codes


def test_value_not_produced_by_the_shown_calculation_is_still_flagged():
    # Q6 pattern: the working is right (12 ÷ 330 ≈ 0.036) but the option says 0.044.
    draft = power_draft("P = 144 ÷ 330 ≈ 0.436 W. The 0.044 W option results from forgetting to "
                        "square: 12 ÷ 330 ≈ 0.036 W.").model_copy(update={"options": [
        DraftOption(label=l, text=t) for l, t in zip(
            "ABCD", ["Approximately 0.436 W", "Approximately 0.218 W", "Approximately 0.044 W",
                     "Approximately 0.872 W"])]})
    assert "C" in unshown_option_values(draft)


def test_stem_values_and_plain_mentions_are_not_flagged():
    draft = power_draft("The resistor sees the full 12 V. P = 144 ÷ 330 ≈ 0.436 W; the 0.872 W "
                        "option is twice that.")
    assert unshown_option_values(draft) == []                    # no derivation cue for 0.872


def test_explanation_repair_must_show_the_working(world, tmp_path):
    from mcq_agent.quality import REPAIR_INSTRUCTIONS
    assert "show that calculation" in REPAIR_INSTRUCTIONS[FailureCode.EXPLANATION_WORDING]


# ---------------------------------------------------------------------------
# Live-run false positives (review-fix RMA run): F010 ambiguity, F005 arithmetic
# ---------------------------------------------------------------------------

LIVE = REPO_ROOT / "benchmarks" / "applied_iot_v0_review_fixes_rma" / "run1" / "dataset.json"


def live_rejected(question_id: str, attempt: int) -> QuestionDraft:
    """A rejected draft (0-based attempt) from the live review-fix RMA run."""
    data = json.loads(LIVE.read_text(encoding="utf-8"))
    slots = data["failed_slots"] + data["questions"]
    slot = next(s for s in slots if s["question_id"] == question_id)
    return QuestionDraft.model_validate(slot["rejected_drafts"][attempt]["draft"])


def test_f010_settle_which_explanation_question_is_not_ambiguous():
    draft = live_rejected("BM_U1_F010_primary", 0)
    assert "single measurement would most directly settle which explanation" in draft.stem
    assert admits_alternatives(draft) is None
    assert FailureCode.AMBIGUOUS not in _check(as_checked(draft))


@pytest.mark.parametrize("ending", [
    "What single measurement would most directly settle which explanation is correct?",
    "Which reading would decide which explanation is correct?",
    "What check would identify which of the two causes is responsible?",
    "Which one measurement settles whether the supply is at fault?",
])
def test_distinguishing_phrasings_are_exempt(ending):
    draft = UNDERSPECIFIED.model_copy(update={"stem": UNDERSPECIFIED.stem.split(" Which")[0]
                                              + " " + ending})
    assert admits_alternatives(draft) is None


def test_genuinely_ambiguous_questions_are_still_rejected():
    assert admits_alternatives(UNDERSPECIFIED) is not None             # "best explains"
    assert admits_alternatives(reviewed(3)) is not None                # reviewed Q3
    malformed = live_rejected("BM_U1_F010_primary", 1)                 # live F010 attempt 2
    assert "best explains the discrepancy" in malformed.stem
    assert admits_alternatives(malformed) is not None


def test_f005_bullet_value_is_not_subtracted_from_the_previous_line():
    from mcq_agent.arithmetic import check_arithmetic, verify_arithmetic
    assert check_arithmetic("1200 ÷ 8 = 150\n- 30 hours") == []
    report = verify_arithmetic("- 1200 ÷ 8 = 150 hours\n- 30 hours: a factor-of-10 slip")
    assert report.wrong == [] and report.verified == ["1200 ÷ 8 = 150 hours"]
    live = live_rejected("BM_U1_F005_primary", 0)                      # the live working
    assert "÷ 8 = 150\n- " in live.solution        # "1 200 ÷ 8 = 150" then a bullet line
    assert check_arithmetic(live.solution) == []


def test_line_breaks_do_not_hide_wrong_arithmetic():
    from mcq_agent.arithmetic import check_arithmetic, verify_arithmetic
    assert check_arithmetic("- 1200 ÷ 8 = 160 hours\n- 30 hours") != []
    assert check_arithmetic("Step 1: 12 x 3 = 40\nStep 2: done") != []
    assert verify_arithmetic("-3 × 4 = -12").verified                  # unary minus kept
    wrapped = verify_arithmetic("I = 24 ÷\n12 = 2 A")                   # split across lines
    assert wrapped.wrong == []


# ---------------------------------------------------------------------------
# Explanation-number check: space-separated thousands (review-fix RMA run2, F005)
# ---------------------------------------------------------------------------

RUN2 = REPO_ROOT / "benchmarks" / "applied_iot_v0_review_fixes_rma" / "run2" / "dataset.json"


def run2_rejected(question_id: str, attempt: int) -> QuestionDraft:
    data = json.loads(RUN2.read_text(encoding="utf-8"))
    slot = next(s for s in data["questions"] + data["failed_slots"]
                if s["question_id"] == question_id)
    return QuestionDraft.model_validate(slot["rejected_drafts"][attempt]["draft"])


def runtime_draft(options: list[str], explanation: str) -> QuestionDraft:
    return good().model_copy(update={
        "stem": "A tag has a 3600 mAh battery and draws 4 mA on average. How long will it last?",
        "solution": "3600 ÷ 4 = 900 hours", "result": "900 hours",
        "options": [DraftOption(label=l, text=t) for l, t in zip("ABCD", options)],
        "correct_label": "B", "explanation": explanation})


def test_live_f005_space_separated_thousands_is_no_longer_flagged():
    draft = run2_rejected("BM_U1_F005_primary", 1)
    assert any(o.text.startswith("14 400 hours") for o in draft.options)
    assert "3600 × 4 = 14 400" in draft.explanation
    assert unshown_option_values(draft) == []


def test_live_f005_wrong_distractor_value_is_still_caught():
    draft = run2_rejected("BM_U1_F005_primary", 0)     # "≈ 1.5 days" from 1.25 days
    assert unshown_option_values(draft) == ["C"]


@pytest.mark.parametrize("sep", [" ", "\u202f", "\u00a0", "\u2009", ","])
def test_thousands_separators_are_read_as_one_number(sep):
    draft = runtime_draft(
        [f"90 hours", "900 hours", f"14{sep}400 hours", f"1{sep}800 hours"],
        f"3600 ÷ 4 = 900 hours. The 14{sep}400-hour option results from multiplying: "
        f"3600 × 4 = 14{sep}400 hours. The 1{sep}800-hour option comes from halving the "
        f"current: 3600 ÷ 2 = 1{sep}800 hours. The 90-hour option comes from using "
        f"40 mA: 3600 ÷ 40 = 90 hours.")
    assert unshown_option_values(draft) == []
    assert FailureCode.EXPLANATION_WORDING not in _check(draft)


def test_wrong_space_separated_values_are_still_caught():
    mismatch = runtime_draft(
        ["90 hours", "900 hours", "14 800 hours", "1 800 hours"],
        "3600 ÷ 4 = 900 hours. The 14 800-hour option results from multiplying: "
        "3600 × 4 = 14 400 hours.")                       # option value not produced
    assert unshown_option_values(mismatch) == ["C"]
    wrong_sum = runtime_draft(
        ["90 hours", "900 hours", "14 800 hours", "1 800 hours"],
        "3600 ÷ 4 = 900 hours. The 14 800-hour option results from multiplying: "
        "3600 × 4 = 14 800 hours.")                       # the calculation itself is wrong
    assert FailureCode.INCORRECT_CALCULATION in _check(wrong_sum)
    unshown = runtime_draft(
        ["90 hours", "900 hours", "14 400 hours", "1 800 hours"],
        "3600 ÷ 4 = 900 hours. The 14 400-hour option results from multiplying instead "
        "of dividing.")                                   # derivation named, not shown
    assert unshown_option_values(unshown) == ["C"]
