"""Phase 5.3: chained-arithmetic verification and third-version (variant) diversity (offline)."""

from __future__ import annotations

import inspect
import re

import pytest

from mcq_agent import arithmetic
from mcq_agent.arithmetic import check_arithmetic, verify_arithmetic
from mcq_agent.authoring import DraftOption, QuestionDraft, author_blueprint, check_variant
from mcq_agent.quality import FailureCode

from tests.fakes import FakeLLMClient
from tests.test_authoring import (
    BANK,
    SECTION_TEXT,
    Generator,
    _check,
    bio_spec,
    good,
    make_draft,
    passing_critic,
    settings_for,
    world,  # noqa: F401 — fixture
)


def ok(text: str) -> bool:
    report = verify_arithmetic(text)
    return not report.wrong and bool(report.verified)


def wrong(text: str) -> bool:
    return bool(verify_arithmetic(text).wrong)


def unverified(text: str) -> bool:
    report = verify_arithmetic(text)
    return not report.wrong and bool(report.unverified)


# ---------------------------------------------------------------------------
# 1. Arithmetic
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "V2 = 24 × 16 / 24 = 16 V",                    # the live false positives (Phase 5.2)
    "V = 5 × 15 / 25 = 3 V",
    "V = 5.5 × 15 / 25 = 3.3 V",
    "R = 10 × 20 / 30 = 6.67 Ω",
    "I = 0.2 + 12 / 60 = 0.4 A",
])
def test_valid_multiplication_then_division(text):
    assert ok(text)


@pytest.mark.parametrize("text", [
    "V = I × R = 0.02 × 220 = 4.4 V",
    "R_total = 10 + 4 = 14 Ω, and I = 30/14 ≈ 2.14 A",
    "Runtime ≈ 1200 mAh ÷ 4 mA = 300 hours, which is 300 hours ÷ 24 = 12.5 days",
    "I = 5 V / 500 Ω = 0.01 A = 10 mA",
])
def test_valid_multi_step_arithmetic(text):
    assert ok(text)


@pytest.mark.parametrize("text", [
    "V2 = 24 × 16 / 24 = 18 V",
    "I = 0.2 + 12 / 60 = 0.6 A",
    "V = I × R = 0.02 × 220 = 5.4 V",
    "100 ÷ 3 ≈ 33.3 and 5 × 2 = 11",              # second statement is wrong
])
def test_incorrect_chained_calculations_are_still_caught(text):
    assert wrong(text)


@pytest.mark.parametrize("text, valid", [
    ("2 × (3 + 4) = 14", True),
    ("2 × 3 + 4 = 10", True),
    ("2 × 3 + 4 = 14", False),                     # precedence: × before +
    ("(10 × 20) / (10 + 20) = 6.67 Ω", True),
    ("(10 × 20) / 10 + 20 = 6.67", False),
    ("12 - 4 - 2 = 6", True),                      # left-associative
    ("-3 × 4 = -12", True),
])
def test_parentheses_and_operator_precedence(text, valid):
    assert ok(text) if valid else wrong(text)


@pytest.mark.parametrize("text", [
    "3.3 V / 1000 Ω = 3.3 mA",                     # unit prefix
    "12 V ÷ 4 kΩ = 3 mA",
    "0.25 W × 4 = 1.0 W",
    "100 ÷ 3 ≈ 33.3",                              # rounding to the stated decimals
    "(5.4 / 9.0) × 100 = 60%",                     # percentages either way
    "Share = 5.4 / 9.0 = 60%",
    "5 V x 2 A = 10 W",                            # 'x' as multiplication, A as a unit
    "3600 x 6 = 21 600 seconds",                   # thousands separator
])
def test_decimals_units_and_percentages(text):
    assert ok(text)


@pytest.mark.parametrize("text", [
    "12² = 144",                                    # power
    "2^10 = 1000",
    "sqrt(16) = 4",                                 # function
    "x = 5 / 0 = 3",                                # division by zero
    "P = 12² ÷ 330 = 144 ÷ 330",
])
def test_unparsable_expressions_are_unverified_never_wrong(text):
    assert unverified(text)
    assert check_arithmetic(text) == []


def test_non_calculations_are_ignored():
    for text in ("R1 = 10 Ω, R2 = 20 Ω", "1 kΩ = 1000 Ω", "no numbers here",
                 "Runtime (hours) ≈ Battery capacity (mAh) ÷ Average current (mA)"):
        report = verify_arithmetic(text)
        assert not report.wrong and not report.unverified


def test_no_eval_or_code_execution():
    source = inspect.getsource(arithmetic)
    assert not re.search(r"\beval\(|\bexec\(|(?<!re\.)compile\(|__import__", source)


def test_valid_chained_calculation_passes_the_deterministic_checks():
    draft = good(explanation="Using the divider rule, V2 = 24 × 16 / 24 = 16 V, as the "
                             "source states.")
    assert FailureCode.INCORRECT_CALCULATION not in _check(draft)
    bad = good(explanation="Using the divider rule, V2 = 24 × 16 / 24 = 18 V.")
    assert FailureCode.INCORRECT_CALCULATION in _check(bad)


def test_arithmetic_outcomes_are_recorded(world, tmp_path):
    gen = Generator(lambda n, d, p: d.model_copy(update={
        "explanation": d.explanation + " Check: 24 × 16 / 24 = 16, and 12² = 144."}))
    spec, bundle, artifact, blueprint = world()
    client = FakeLLMClient({"QuestionDraft": gen, "FamilyCritique": passing_critic})
    dataset = author_blueprint(blueprint, spec, settings_for(tmp_path, critic_concurrency=1),
                               client, bundle, artifact.scope)
    m = dataset.metrics["arithmetic"]
    assert m["statements_verified"] >= 8 and m["statements_unverified"] >= 8
    assert m["statements_wrong"] == 0 and len(dataset.questions) == 8
    record = dataset.questions[0].arithmetic
    assert record["verified"] == 1 and record["unverified"] == ["12² = 144."] or \
        record["unverified"] and "12²" in record["unverified"][0]


# ---------------------------------------------------------------------------
# 2. Variant diversity
# ---------------------------------------------------------------------------

def test_variant_checks_reject_number_order_and_wording_only_changes():
    base = make_draft(0, stem="A 12 V supply drives a 4 kΩ load for 3 hours. Which outcome "
                               "is most likely?")
    numbers = base.model_copy(update={"stem": base.stem.replace("12", "9").replace("3", "5")})
    reordered = base.model_copy(update={"options": [
        DraftOption(label=l, text=o.text) for l, o in zip("ABCD", reversed(base.options))],
        "correct_label": "D"})
    reworded = base.model_copy(update={"stem": base.stem.replace("most likely", "most probable")})
    assert check_variant(numbers, [base])[0][1] == "same stem with only numbers changed"
    assert check_variant(reordered, [base])                   # same stem, options reordered
    lightly = reordered.model_copy(update={"stem": base.stem.replace("Which", "So which")})
    assert check_variant(lightly, [base])[0][1] == "same question with options reordered"
    assert check_variant(reworded, [base])                    # same options, reworded stem
    new_distractors = reworded.model_copy(update={"options": [
        o if o.label == base.correct_label else DraftOption(label=o.label, text=t)
        for o, t in zip(reworded.options, ["-", "Nothing changes in the load at all",
                                           "The supply output doubles instantly",
                                           "The load current reverses direction"])]})
    assert "reworded" in check_variant(new_distractors, [base])[0][1]
    assert check_variant(make_draft(3), [base]) == []          # genuinely different


def run_variants(world, tmp_path, mutate=None, variants=3, critic=passing_critic, **settings):
    spec, bundle, artifact, blueprint = world(bio_spec(variants=variants))
    gen = Generator(mutate)
    client = FakeLLMClient({"QuestionDraft": gen, "FamilyCritique": critic})
    dataset = author_blueprint(blueprint, spec, settings_for(
        tmp_path, critic_concurrency=1, duplicate_detection={"enabled": False}, **settings),
        client, bundle, artifact.scope, objectives=artifact.objectives)
    return dataset, gen, blueprint


def _version(prompt: str) -> str:
    return re.search(r"Version: (\w+)", prompt).group(1)


def test_distinct_variants_are_accepted_with_the_family_invariant(world, tmp_path):
    dataset, gen, blueprint = run_variants(world, tmp_path)

    assert len(dataset.questions) == 12 and not dataset.failed_slots
    later = [p for p in gen.prompts if _version(p) != "primary"]
    for prompt in later:
        block = prompt.split("<family_invariant>")[1].split("</family_invariant>")[0]
        objective = re.search(r"Learning objective \((.+?)\)", block).group(1)
        family = next(f for f in blueprint.families if f.objective_id == objective
                      and f"Difficulty: {f.difficulty}" in block)
        assert all(ref in block for ref in family.source_refs)
        assert "<variant_requirements>" in prompt and "only the order of the options" in prompt
        assert "angle:" in prompt.split("<earlier_versions>")[1]
    assert not any("<family_invariant>" in p for p in gen.prompts if _version(p) == "primary")


def test_versions_keep_difficulty_objective_and_provenance(world, tmp_path):
    dataset, _gen, blueprint = run_variants(world, tmp_path)
    for q in dataset.questions:
        family = blueprint.family(q.family_id)
        assert (q.objective_id, q.difficulty, q.source_refs, q.scope_refs) == (
            family.objective_id, family.difficulty, family.source_refs, family.scope_refs)
        assert q.tags["version"] == q.version
    assert {q.version for q in dataset.questions} == {"primary", "v2", "v3"}


def _copy_primary(n, draft, prompt):
    """v2 attempts copy the accepted primary verbatim (a number-only/no-change variant)."""
    if _version(prompt) == "v2":
        earlier = prompt.split("<earlier_versions>")[1]
        stem = re.search(r"Stem: (.+)", earlier).group(1)
        index = next(i for i, b in enumerate(BANK) if b[0] == stem)
        return make_draft(index, prompt)
    return draft


def test_rejected_variant_informs_the_next_attempt(world, tmp_path):
    first = {"done": False}

    def mutate(n, draft, prompt):
        if _version(prompt) == "v2" and not first["done"]:
            first["done"] = True
            return _copy_primary(n, draft, prompt)
        return draft
    dataset, gen, _ = run_variants(world, tmp_path, mutate=mutate, variants=2)

    retry = next(p for p in gen.prompts if _version(p) == "v2" and "REJECTED" in p)
    rejected = retry.split("<do_not_repeat>")[1]
    assert "[variant_too_similar]" in rejected and "answer:" in rejected
    assert "<family_invariant>" in retry
    assert not dataset.failed_slots


def test_rejections_of_one_version_reach_the_next_version(world, tmp_path):
    dataset, gen, _ = run_variants(world, tmp_path, mutate=_copy_primary, variants=3,
                                   generation_max_attempts=2)
    v3 = [p for p in gen.prompts if _version(p) == "v3"]
    assert v3 and all("<rejected_for_this_family>" in p for p in v3)
    block = v3[0].split("<rejected_for_this_family>")[1].split("</rejected_for_this_family>")[0]
    assert "[v2]" in block and "variant_too_similar" in block


def test_retry_exhaustion_is_a_transparent_failure(world, tmp_path):
    dataset, gen, blueprint = run_variants(world, tmp_path, mutate=_copy_primary, variants=3,
                                           generation_max_attempts=2)
    v2_failures = [f for f in dataset.failed_slots if f.version == "v2"]
    assert len(v2_failures) == 4                               # one per family, none replaced
    for failure in v2_failures:
        assert failure.last_failure_codes == ["variant_too_similar"]
        assert "no genuinely different version" in failure.reason
        assert len(failure.rejected_attempts) == 2
    assert not any(q.version == "v2" for q in dataset.questions)
    assert dataset.metrics["variants"]["slots_failed_on_variant"] == 4
    assert {q.version for q in dataset.questions} == {"primary", "v3"}   # v3 still attempted


def test_capacity_is_not_increased_by_versions():
    from mcq_agent.blueprint import Objective, plan
    spec = bio_spec(variants=3)
    objectives = [Objective(id=f"O{i}", unit=u, text="t", capacity=1,
                            difficulty_levels=["easy", "hard"], source_refs=["rm:section-2"])
                  for i, u in enumerate(["B1", "B1", "B2", "B2"])]
    blueprint = plan(spec, objectives)
    assert blueprint.valid
    for objective in objectives:
        families = [f for f in blueprint.families if f.objective_id == objective.id]
        assert len(families) == 1 and len(families[0].variants) == 3
