"""Answer-position balancing, option-reference remapping and duplicate rules."""

from collections import Counter

from mcq_agent.config import DuplicateDetection
from mcq_agent.similarity import find_near_duplicate
from mcq_agent.validators import AnswerPositionBalancer, remap_option_references

from tests.fakes import make_mcq


def test_balancer_spreads_correct_answer_evenly():
    balancer = AnswerPositionBalancer(seed="run-1")
    mcqs = [make_mcq(f"Question {i}?", correct_index=1) for i in range(8)]

    balanced = [balancer.apply(m) for m in mcqs]

    positions = Counter(next(o.label for o in m.options if o.is_correct) for m in balanced)
    assert positions == {"A": 2, "B": 2, "C": 2, "D": 2}
    for m in balanced:
        assert [o.label for o in m.options] == ["A", "B", "C", "D"]
        assert sum(o.is_correct for o in m.options) == 1


def test_balancer_keeps_correct_text_and_remaps_explanation():
    mcq = make_mcq("Why do clouds form?", correct_index=1,
                   explanation="Option B is correct. Options A and C ignore cooling; see [D].")
    correct_text = mcq.options[1].text
    balancer = AnswerPositionBalancer(seed=7)

    out = balancer.apply(mcq)

    new_label = next(o.label for o in out.options if o.is_correct)
    assert next(o.text for o in out.options if o.is_correct) == correct_text
    assert out.explanation.startswith(f"Option {new_label} is correct.")


def test_remap_option_references_is_single_pass():
    mapping = {"A": "B", "B": "A", "C": "C", "D": "D"}
    text = "Option A is right, option B is wrong, options A and B differ, (A) vs [B], f(A) stays."
    assert remap_option_references(text, mapping) == (
        "Option B is right, option A is wrong, options B and A differ, (B) vs [A], f(A) stays."
    )


def _q(stem, correct, distractors):
    options = [{"text": correct, "is_correct": True}] + [
        {"text": d, "is_correct": False} for d in distractors]
    return {"question": stem, "options": options}


def test_near_duplicate_catches_reworded_question_with_same_answer():
    original = _q("A USB adapter is rated 5 V, 2 A. A 1 kΩ resistor is connected. What current flows?",
                  "5 mA, set by the load resistance",
                  ["2 A, the rated current", "10 mA, from the wattage", "2 mA, scaled by resistance"])
    reworded = _q("A student connects a 1 kΩ resistor to a 5 V, 2 A USB supply. How much current flows?",
                  "5 mA, because the load sets the current",
                  ["2 A, because of the rating", "10 mA, from 10 W", "0.5 mA, limited by the rating"])

    match, _scores = find_near_duplicate(reworded, [original], DuplicateDetection())

    assert match is original


def test_near_duplicate_ignores_different_question_on_same_setup():
    divider = _q("A 3.3 V divider has R_top = 22 kΩ and R_bottom = 11 kΩ. What is V_out?",
                 "1.1 V", ["2.2 V", "1.65 V", "3.3 V"])
    other = _q("In a 3.3 V divider, R_top changes from 10 kΩ to 30 kΩ with R_bottom 10 kΩ. New V_out?",
               "0.825 V", ["1.65 V", "2.475 V", "1.1 V"])

    match, _scores = find_near_duplicate(other, [divider], DuplicateDetection())

    assert match is None


def test_pipeline_duplicate_finder_respects_enabled_flag(tmp_path):
    from mcq_agent.pipeline import _make_duplicate_finder
    from tests.fakes import make_settings

    accepted = [make_mcq("Why do clouds form over a warm lake?")]
    same = make_mcq("Why do clouds form over a warm lake?")

    on = _make_duplicate_finder(make_settings(tmp_path), accepted)
    off = _make_duplicate_finder(
        make_settings(tmp_path, duplicate_detection=DuplicateDetection(enabled=False)), accepted)

    assert on(same) is accepted[0]
    assert off(same) is None
