"""Phase 5.5: answer-first generation, objective difficulty overrides, variant feasibility,
and taught-vs-derived analysis claims (offline)."""

from __future__ import annotations

import json
import random
import re
from collections import Counter
from pathlib import Path

import pytest

from mcq_agent.authoring import (
    DraftOption,
    QuestionDraft,
    author_blueprint,
    result_key_problem,
    review_artifact,
)
from mcq_agent.blueprint import Objective, plan, validate_blueprint
from mcq_agent.objectives import (
    AnalysisArtifact,
    ChunkAnalysis,
    ChunkConcept,
    ChunkObjective,
    DifficultyClaim,
    VariationCase,
    analyze_sources,
    grounded_cases,
    stated_in_source,
    variant_feasibility,
)
from mcq_agent.quality import FailureCode
from mcq_agent.sources import load_bundle
from mcq_agent.spec import AssessmentSpec, load_spec

from tests.fakes import REPO_ROOT, FakeLLMClient
from tests.source_builders import biology_spec_data
from tests.test_authoring import (
    Generator,
    _check,
    bio_spec,
    critique,
    good,
    make_draft,
    passing_critic,
    settings_for,
    world,  # noqa: F401 — fixture
)
from tests.test_sources_scope import capacity


# ---------------------------------------------------------------------------
# 1. Calculate before authoring options
# ---------------------------------------------------------------------------

def calc_draft(result: str, key: str = "A", texts=("2.0 A", "1.0 A", "4.0 A", "1.33 A"),
               solution: str = "R_par = 6 Ω (two equal 12 Ω branches share the current), "
                               "R_total = 6 + 6 = 12 Ω, I = 24 / 12 = 2.0 A",
               explanation: str = "The total resistance is 12 Ω, so the current is 2.0 A.") -> QuestionDraft:
    return good().model_copy(update={
        "stem": "A 24 V source drives R1 = 6 Ω in series with two 12 Ω resistors in parallel. "
                "What current does the source supply?",
        "solution": solution, "result": result, "correct_label": key, "explanation": explanation,
        "options": [DraftOption(label=l, text=t) for l, t in zip("ABCD", texts)]})


def test_answer_is_worked_out_before_the_options():
    order = list(QuestionDraft.model_json_schema()["properties"])
    assert order.index("solution") < order.index("result") < order.index("options") \
        < order.index("correct_label") < order.index("explanation")
    prompt = (REPO_ROOT / "prompts" / "family_generator.txt").read_text(encoding="utf-8")
    assert "establish the answer BEFORE you write any option" in prompt
    assert "CANNOT ESTABLISH" in prompt and "set only now" in prompt


def test_consistent_worked_result_passes():
    assert result_key_problem(calc_draft("2.0 A")) is None
    assert result_key_problem(calc_draft("I = 2 A")) is None
    assert result_key_problem(calc_draft("0.002 kA")) is None          # unit prefix
    assert FailureCode.WRONG_KEY not in _check(calc_draft("2.0 A"))


def test_incorrect_key_is_rejected():
    problem = result_key_problem(calc_draft("2.0 A", key="B"))
    assert "stated by option A, but the key is B" in problem
    assert FailureCode.WRONG_KEY in _check(calc_draft("2.0 A", key="B"))


def test_missing_correct_option_is_rejected():
    draft = calc_draft("0.8 A")
    assert "correct option is missing" in result_key_problem(draft)
    assert FailureCode.WRONG_KEY in _check(draft)


def test_inconsistent_calculation_in_the_working_is_rejected():
    draft = calc_draft("2.0 A", solution="V_par = 2 × 6 = 8 V, so I = 24 / 12 = 2.0 A")
    assert FailureCode.INCORRECT_CALCULATION in _check(draft)


def test_explanation_key_disagreement_is_still_rejected():
    draft = calc_draft("2.0 A", explanation="The answer is C because the current is 2.0 A.")
    assert FailureCode.EXPLANATION_KEY_MISMATCH in _check(draft)


def test_non_numeric_results_are_left_to_the_critic():
    assert result_key_problem(calc_draft("an open circuit")) is None
    assert result_key_problem(calc_draft("Test 1: 20 mA; Test 2: 100 mA")) is None


def test_missing_working_is_a_structural_failure():
    assert FailureCode.STRUCTURE in _check(good().model_copy(update={"solution": " "}))


def test_unestablished_answer_regenerates_then_fails_transparently(world, tmp_path):
    spec, bundle, artifact, blueprint = world()
    never = Generator(lambda n, d, p: d.model_copy(update={"result": "CANNOT ESTABLISH"})
                      if "(OBJ-B1-001)" in p and "Target difficulty: easy" in p else d)
    client = FakeLLMClient({"QuestionDraft": never, "FamilyCritique": passing_critic})
    dataset = author_blueprint(blueprint, spec, settings_for(tmp_path, critic_concurrency=1,
                                                             generation_max_attempts=2),
                               client, bundle, artifact.scope)
    failed = next(f for f in dataset.failed_slots if f.family_id == "QZ_B1_F001")
    assert failed.last_failure_codes == ["unsupported_answer"]
    assert "could not establish" in failed.rejected_drafts[0]["reasons"][0]
    assert client.count("FamilyCritique") == 7                   # never sent to the Critic


def test_working_is_audited_but_never_shown(world, tmp_path):
    spec, bundle, artifact, blueprint = world()
    client = FakeLLMClient({"QuestionDraft": Generator(), "FamilyCritique": passing_critic})
    dataset = author_blueprint(blueprint, spec, settings_for(tmp_path, critic_concurrency=1),
                               client, bundle, artifact.scope)
    q = dataset.questions[0]
    assert q.solution.startswith("From the source") and q.result
    assert q.solution not in q.stem and all(q.solution not in o["text"] for o in q.options)
    assert review_artifact(dataset)["items"][0]["worked_solution"]["solution"] == q.solution
    critic_prompts = [p for name, p in client.calls if name == "FamilyCritique"]
    assert not any("From the source:" in p.split("<question_to_review>")[1]
                   for p in critic_prompts)                      # the Critic stays independent


# ---------------------------------------------------------------------------
# 2. Objective difficulty overrides
# ---------------------------------------------------------------------------

def override_spec(**override) -> AssessmentSpec:
    data = biology_spec_data()
    data["objective_overrides"] = [{
        "objective_id": "O1", "objective_contains": "open and short", "allowed_difficulty": ["easy"],
        "reason": "The source gives two definitions only; no interacting conditions.",
        "provenance": "Phase 5.4 review, approved in 5.5", **override}]
    return AssessmentSpec.model_validate(data)


def objs():
    return [Objective(id="O1", unit="B1", text="Predict open and short circuit current",
                      difficulty_levels=["easy", "hard"], source_refs=["rm:section-2"]),
            Objective(id="O2", unit="B1", text="Diagnose faults", difficulty_levels=["easy", "hard"],
                      source_refs=["rm:section-3"]),
            Objective(id="Z", unit="B2", text="z", difficulty_levels=["easy", "hard"],
                      source_refs=["rm:section-6"])]


def test_override_is_applied_recorded_and_respected_by_planning():
    original = objs()
    blueprint = plan(override_spec(), original)

    assert blueprint.valid, blueprint.issues
    record = blueprint.overrides[0]
    assert (record.objective_id, record.before, record.after) == ("O1", ["easy", "hard"], ["easy"])
    assert "two definitions" in record.reason and "approved" in record.provenance
    assert any(i.code == "objective_override_applied" for i in blueprint.issues)
    assert all(f.difficulty != "hard" for f in blueprint.families if f.objective_id == "O1")
    hard_b1 = [f for f in blueprint.families if f.unit == "B1" and f.difficulty == "hard"]
    assert hard_b1 and all(f.objective_id == "O2" for f in hard_b1)   # reallocated
    assert original[0].difficulty_levels == ["easy", "hard"]           # inputs not edited


def test_override_guard_and_unknown_ids_are_reported_not_applied():
    mismatch = plan(override_spec(objective_contains="something else"), objs())
    assert not mismatch.overrides
    assert any(i.code == "objective_override_mismatch" for i in mismatch.issues)
    assert any(f.objective_id == "O1" and f.difficulty == "hard" for f in mismatch.families)
    unknown = plan(override_spec(objective_id="NOPE"), objs())
    assert any(i.code == "objective_override_unmatched" for i in unknown.issues)


def test_override_without_a_valid_allocation_is_reported():
    only = [o for o in objs() if o.id != "O2"]                        # O1 was the only B1 option
    blueprint = plan(override_spec(), only)
    assert not blueprint.valid
    assert any(i.code == "difficulty_unsupported" and "hard" in i.message for i in blueprint.issues)


@pytest.mark.parametrize("override, message", [
    ({"allowed_difficulty": ["expert"]}, "unknown difficulty"),
    ({"reason": "short"}, "reason"),
])
def test_invalid_overrides_are_rejected(override, message):
    with pytest.raises(Exception, match=message):
        override_spec(**override)


def test_applied_iot_override_targets_the_open_short_objective():
    spec = load_spec(REPO_ROOT / "specs" / "applied_iot.yaml")
    current = AnalysisArtifact.model_validate_json((
        REPO_ROOT / "benchmarks" / "applied_iot_v0_phase5_2_small" / "rmb_analysis.json"
    ).read_text(encoding="utf-8"))
    blueprint = plan(spec, current.to_blueprint_objectives(), current.scope)
    assert blueprint.valid and [o.objective_id for o in blueprint.overrides] == ["OBJ-U1-024"]
    assert blueprint.overrides[0].after == ["easy", "medium"]
    assert not any(f.objective_id == "OBJ-U1-024" and f.difficulty == "hard"
                   for f in blueprint.families)


def test_generation_respects_the_override(world, tmp_path):
    spec, bundle, artifact, _ = world()
    oid = artifact.objectives[0].objective_id
    data = biology_spec_data() | {"objective_overrides": [{
        "objective_id": oid, "objective_contains": artifact.objectives[0].objective[:20],
        "allowed_difficulty": ["easy"], "reason": "Definitions only in this section.",
        "provenance": "unit test fixture"}]}
    spec = AssessmentSpec.model_validate(data)
    blueprint = plan(spec, artifact.to_blueprint_objectives(), artifact.scope)
    gen = Generator()
    client = FakeLLMClient({"QuestionDraft": gen, "FamilyCritique": passing_critic})
    author_blueprint(blueprint, spec, settings_for(tmp_path, critic_concurrency=1), client,
                     bundle, artifact.scope, objectives=artifact.objectives)
    assert not any(f"({oid})" in p and "Target difficulty: hard" in p for p in gen.prompts)


# ---------------------------------------------------------------------------
# 3. Variant feasibility
# ---------------------------------------------------------------------------

def variant_spec(variants: int = 3) -> AssessmentSpec:
    data = biology_spec_data()
    data["metadata_fields"]["version"]["labels"] = ["primary", "v2", "v3"]
    data["question_pools"] = [{"tag": "practice", "code": "PR", "families": 2,
                               "variants": variants, "scope": {"per": "unit"},
                               "difficulty": {"easy": 1, "hard": 1}}]
    return AssessmentSpec.model_validate(data)


def feas_objs(**feasibility):
    return [Objective(id=oid, unit="B1", text=f"objective {oid}", difficulty_levels=["easy", "hard"],
                      source_refs=["rm:section-2"], variant_feasibility=f)
            for oid, f in feasibility.items()] + [
        Objective(id="Z", unit="B2", text="z", difficulty_levels=["easy", "hard"],
                  source_refs=["rm:section-6"])]


def test_sufficient_feasibility_is_used():
    blueprint = plan(variant_spec(), feas_objs(O1={"easy": 3, "hard": 3}))
    assert blueprint.valid
    assert {f.objective_id for f in blueprint.families if f.unit == "B1"} == {"O1"}


def test_insufficient_feasibility_redistributes():
    blueprint = plan(variant_spec(), feas_objs(Narrow={"easy": 1, "hard": 1},
                                               Rich={"easy": 3, "hard": 4}))
    assert blueprint.valid
    assert all(f.objective_id == "Rich" for f in blueprint.families if f.unit == "B1")
    assert all(len(f.variants) == 3 for f in blueprint.families)      # versions never reduced


def test_no_feasible_objective_is_reported_clearly():
    blueprint = plan(variant_spec(), feas_objs(Narrow={"easy": 2, "hard": 3}))
    errors = [i for i in blueprint.issues if i.code == "variant_infeasible"]
    assert not blueprint.valid and len(errors) == 1
    assert "3 versions" in errors[0].message and "easy" in errors[0].message
    assert all(len(f.variants) == 3 for f in blueprint.families)


def test_single_version_pools_and_unknown_feasibility_are_unaffected():
    assert plan(variant_spec(variants=1), feas_objs(Narrow={"easy": 1, "hard": 1})).valid
    assert plan(variant_spec(), feas_objs(Unknown=None)).valid


def test_feasibility_allocation_is_deterministic_and_separate_from_capacity():
    objs_ = feas_objs(A={"easy": 3, "hard": 1}, B={"easy": 1, "hard": 3}, C={"easy": 3, "hard": 3})
    first = plan(variant_spec(), objs_)
    shuffled = list(objs_)
    random.Random(3).shuffle(shuffled)
    key = lambda b: [(f.family_id, f.objective_id) for f in b.families]  # noqa: E731
    assert key(first) == key(plan(variant_spec(), shuffled)) and first.valid
    assert first.capacity == []                                        # no capacity involved
    capped = [o.model_copy(update={"capacity": 1}) if o.unit == "B1" else o for o in objs_]
    both = plan(variant_spec(), capped)
    assert both.valid and all(u.allocated_families <= 1 for u in both.capacity)


def test_validation_flags_an_infeasible_family():
    objs_ = feas_objs(O1={"easy": 3, "hard": 3})
    blueprint = plan(variant_spec(), objs_)
    narrowed = [o.model_copy(update={"variant_feasibility": {"easy": 1, "hard": 1}})
                if o.id == "O1" else o for o in objs_]
    codes = {i.code for i in validate_blueprint(blueprint, variant_spec(), narrowed)}
    assert "variant_infeasible" in codes


def test_feasibility_is_estimated_from_grounded_cases():
    source = ("A broken wire, a loose connection or an open switch all produce an open circuit. "
              "A short circuit connects the two terminals of a supply directly.")
    cases = grounded_cases([
        VariationCase(case="broken wire open circuit", reasoning="trace why a broken wire stops "
                      "all current", levels=["easy"]),
        VariationCase(case="loose connection open circuit", reasoning="explain an intermittent "
                      "loose connection fault", levels=["easy", "medium"]),
        VariationCase(case="open switch open circuit", reasoning="predict the current with the "
                      "switch open", levels=[]),
        VariationCase(case="short circuit across supply terminals", reasoning="predict the danger "
                      "of a near-zero resistance path", levels=["medium"]),
        VariationCase(case="lightning strike on a transmission tower", reasoning="assess surge "
                      "damage", levels=["easy"]),                                    # not in source
        VariationCase(case="Broken wire, open circuit.", reasoning="trace why a broken wire stops "
                      "all current", levels=["easy"]),                               # same path
    ], source, ["easy", "medium"])
    assert len(cases) == 4
    assert variant_feasibility(cases, ["easy", "medium"], ceiling=5) == {"easy": 3, "medium": 3}
    assert variant_feasibility(cases, ["easy", "medium"], ceiling=2) == {"easy": 2, "medium": 2}


# ---------------------------------------------------------------------------
# 4. Taught vs derived analysis claims
# ---------------------------------------------------------------------------

PARALLEL_SOURCE = """# Electrical Toolkit

## Series and Parallel

| Idea | Relationship |
|---|---|
| Series | Same current; voltages add; R_total = R1 + R2 + … |
| Parallel | Same voltage; currents add; R_total is less than the smallest |
| Ohm's Law | V = I × R |
"""


def test_formulas_must_be_written_in_the_source():
    assert stated_in_source("R_total = R1 + R2 + …", PARALLEL_SOURCE)
    assert stated_in_source("V = I * R", PARALLEL_SOURCE)                # symbol differences
    assert not stated_in_source("R_total = R1 × R2 ÷ (R1 + R2)", PARALLEL_SOURCE)
    assert not stated_in_source("1/R_total = 1/R1 + 1/R2", PARALLEL_SOURCE)


def _parallel_analysis(tmp_path):
    md = tmp_path / "toolkit.md"
    md.write_text(PARALLEL_SOURCE, encoding="utf-8")
    data = biology_spec_data()
    data["units"] = [{"id": "E1", "title": "Electrical Toolkit", "headings": []}]
    data["sources"] = {}
    spec = AssessmentSpec.model_validate(data)

    def analyst(prompt):
        ids = re.findall(r"^\[(rm:section-\d+)\]", prompt.split("<source_sections>")[1], re.M)
        ref = ids[-1]
        return ChunkAnalysis(
            concepts=[ChunkConcept(name="Series and parallel", summary="s", section_ids=[ref])],
            objectives=[ChunkObjective(
                objective="Apply series and parallel rules to predict total resistance",
                concept="Series and parallel", section_ids=[ref], cognitive_level="apply",
                difficulty_support=[DifficultyClaim(level="easy", evidence="rules stated directly")],
                capacity=capacity("Series: same current; voltages add",
                                  "Parallel: same voltage; currents add"),
                variation=[VariationCase(case="series resistors same current",
                                         reasoning="series resistors same current", levels=[])],
                taught=["R_total = R1 + R2 + …", "R_total = R1 × R2 ÷ (R1 + R2)",
                        "R_total is less than the smallest"],
                derived=["Two equal parallel resistors give half of one — derived from: same "
                         "voltage; currents add; V = I × R",
                         "Parallel conductances add"])])
    artifact = analyze_sources(load_bundle(md), spec, settings_for(tmp_path),
                               FakeLLMClient({"ChunkAnalysis": analyst}), tmp_path / "runs.db")
    return spec, artifact


def test_unstated_formula_is_unsupported_not_taught(tmp_path):
    _spec, artifact = _parallel_analysis(tmp_path)
    objective = artifact.objectives[0]
    assert objective.taught == ["R_total = R1 + R2 + …", "R_total is less than the smallest"]
    assert objective.unsupported == ["R_total = R1 × R2 ÷ (R1 + R2)"]
    assert any(d.startswith("Two equal parallel resistors") and "derived from:" in d
               for d in objective.derived)
    assert "Parallel conductances add — derivation basis not given" in objective.uncertain
    assert any("claimed-as-taught" in w and "R1 × R2" in w for w in artifact.warnings)


def test_generator_contract_separates_taught_from_derived(tmp_path):
    spec, artifact = _parallel_analysis(tmp_path)
    blueprint = plan(spec, artifact.to_blueprint_objectives(), artifact.scope)
    bundle = load_bundle(tmp_path / "toolkit.md")
    gen = Generator()
    client = FakeLLMClient({"QuestionDraft": gen, "FamilyCritique": passing_critic})
    author_blueprint(blueprint, spec, settings_for(tmp_path, critic_concurrency=1,
                                                   duplicate_detection={"enabled": False}),
                     client, bundle, artifact.scope, objectives=artifact.objectives)
    contract = gen.prompts[0].rsplit("<assessment_contract>", 1)[1]
    taught, rest = contract.split("NOT stated in the source but derivable", 1)
    assert "R_total = R1 + R2 + …" in taught and "R1 × R2" not in taught
    derived, rest = rest.split("Only partly supported by the source", 1)
    assert "Two equal parallel resistors" in derived and "R1 × R2" not in derived
    uncertain, unsupported = rest.split("NOT supported by the source — do not use:", 1)
    assert "Parallel conductances add" in uncertain
    assert "R1 × R2 ÷ (R1 + R2)" in unsupported and "outside knowledge" in unsupported


def test_legacy_objectives_get_a_conservative_note(world, tmp_path):
    spec, bundle, artifact, blueprint = world()
    gen = Generator()
    client = FakeLLMClient({"QuestionDraft": gen, "FamilyCritique": passing_critic})
    author_blueprint(blueprint, spec, settings_for(tmp_path, critic_concurrency=1), client,
                     bundle, artifact.scope)
    assert all("Taught vs derived: not recorded" in p for p in gen.prompts)


def test_shortening_may_not_change_the_worked_result():
    from mcq_agent.authoring import shortening_problem
    from tests.test_phase5_2 import long_draft, shortened
    draft = long_draft()
    assert shortening_problem(draft, shortened(draft)) is None
    assert "result" in shortening_problem(draft, shortened(draft, result="something else"))


def test_analysis_output_budget_fits_the_v4_schema():
    """Live regression (Phase 5.5 validation): 12K-char chunks truncated at 4000 tokens."""
    from mcq_agent.config import Settings
    assert Settings().analysis_max_tokens >= 8000


def test_partial_variant_infeasibility_is_named_not_misattributed():
    """Live regression (Phase 5.5 validation): the planner blamed
    'max_families_per_objective=None' when variant feasibility was the binding cause."""
    objs_ = [o.model_copy(update={"capacity": 1}) if o.id == "Rich" else o
             for o in feas_objs(Narrow={"easy": 1, "hard": 1}, Rich={"easy": 3, "hard": 3})]
    blueprint = plan(variant_spec(), objs_)
    errors = [i for i in blueprint.issues if i.code == "variant_infeasible"]
    assert errors and "variant feasibility" in errors[0].message
    assert "reached their objective capacity" in errors[0].message
    assert "max_families_per_objective=None" not in " ".join(i.message for i in blueprint.issues)
