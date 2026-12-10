"""Phase 5.6: variant feasibility by distinct reasoning, durable section-based overrides,
and taught-vs-derived matching for prose and table rows (offline)."""

from __future__ import annotations

import re
from functools import lru_cache

import pytest

from mcq_agent.blueprint import Objective, plan
from mcq_agent.objectives import (
    AnalysisArtifact,
    ChunkAnalysis,
    ChunkConcept,
    ChunkObjective,
    DifficultyClaim,
    VariationCase,
    analyze_sources,
    classify_claim,
    grounded_cases,
    split_taught,
    variant_feasibility,
)
from mcq_agent.scope import ScopeArtifact, SectionScope
from mcq_agent.sources import load_bundle
from mcq_agent.spec import AssessmentSpec, load_spec

from tests.fakes import REPO_ROOT, FakeLLMClient
from tests.source_builders import biology_spec_data
from tests.test_authoring import settings_for
from tests.test_sources_scope import capacity


@lru_cache(maxsize=None)
def rmb(section_id: str) -> str:
    return load_bundle(REPO_ROOT / "examples" / "IoT_Foundations_RMB.md").section(section_id).render()


@lru_cache(maxsize=None)
def rma(section_id: str) -> str:
    return load_bundle(REPO_ROOT / "examples" / "IoT_Foundations_RMA.md").section(section_id).render()


# ---------------------------------------------------------------------------
# 1. Variant feasibility = distinct, source-grounded reasoning paths
# ---------------------------------------------------------------------------

PHYSICAL_AI = ("Physical AI refers to AI systems that can perceive the real world, reason about "
               "it and take physical action. Robots, autonomous vehicles, drones and smart "
               "factory machines are the standard examples. What separates Physical AI from an "
               "AI model running on a website is the loop. A chatbot's output is text on a "
               "screen. A Physical AI system's output changes the physical world, and the "
               "physical world's response becomes its next input.")
CLOSED_LOOP = "recognise the closed loop: the output changes the physical world and the response is the next input"


def dp_u1_f001_cases() -> list[VariationCase]:
    """The live DP_U1_F001 pattern: several examples, one recognition task, plus formats."""
    return [
        VariationCase(case="robots", reasoning=CLOSED_LOOP, levels=["easy"]),
        VariationCase(case="autonomous vehicles", reasoning="Recognise the closed loop: the "
                      "output changes the physical world; the response becomes the next input",
                      levels=["easy"]),
        VariationCase(case="drones and smart factory machines", reasoning=CLOSED_LOOP + " again",
                      levels=["easy"]),
        VariationCase(case="Physical AI from a list of options",
                      reasoning="recognise the defining feature", levels=["easy"]),
        VariationCase(case="a described system with a chatbot", reasoning="identify the type given "
                      "a described system", levels=["easy"]),
    ]


def test_several_examples_of_one_recognition_task_count_once():
    paths = grounded_cases(dp_u1_f001_cases(), PHYSICAL_AI, ["easy"])
    assert len(paths) == 1
    assert paths[0]["cases"] == ["robots", "autonomous vehicles", "drones and smart factory machines"]
    assert variant_feasibility(paths, ["easy"], ceiling=5) == {"easy": 1}


def test_question_formats_and_ungrounded_cases_are_not_variation():
    paths = grounded_cases([
        VariationCase(case="robots", reasoning="choose the correct option from a list of options",
                      levels=["easy"]),
        VariationCase(case="Physical AI which of the following", reasoning="x", levels=["easy"]),
        VariationCase(case="quantum annealing processors", reasoning="explain qubit coherence",
                      levels=["easy"]),                                   # not in the source
        VariationCase(case="robots", reasoning="", levels=["easy"]),         # no reasoning given
    ], PHYSICAL_AI, ["easy"])
    assert paths == []


def test_genuinely_different_reasoning_paths_count_separately():
    source = rmb("rm:section-34")
    paths = grounded_cases([
        VariationCase(case="a broken wire or loose connection", reasoning="infer near-zero current "
                      "from an infinite-resistance path", levels=["easy", "medium"]),
        VariationCase(case="an open switch", reasoning="infer near-zero current from an "
                      "infinite-resistance path", levels=["easy"]),          # same path
        VariationCase(case="the two terminals of a supply connected directly",
                      reasoning="predict overheating and fire risk from a near-zero resistance "
                      "path", levels=["medium"]),
    ], source, ["easy", "medium"])
    assert len(paths) == 2
    assert variant_feasibility(paths, ["easy", "medium"], ceiling=5) == {"easy": 1, "medium": 2}


def _variation_analysis(tmp_path, cases):
    md = tmp_path / "physical_ai.md"
    md.write_text("# Physical AI\n\n## The Loop\n\n" + PHYSICAL_AI + "\n", encoding="utf-8")
    data = biology_spec_data()
    data["units"] = [{"id": "P1", "title": "Physical AI", "headings": []}]
    data["sources"] = {}
    data["metadata_fields"]["version"]["labels"] = ["primary", "v2", "v3"]
    data["difficulty_levels"] = [{"id": "easy", "description": "recall"},
                                 {"id": "hard", "description": "reasoning"}]
    data["question_pools"] = [{"tag": "practice", "code": "DP", "families": 1, "variants": 3,
                               "scope": {"per": "unit"}, "difficulty": {"easy": 1}}]
    spec = AssessmentSpec.model_validate(data)

    def analyst(prompt):
        ref = re.findall(r"^\[(rm:section-\d+)\]", prompt.split("<source_sections>")[1], re.M)[-1]
        return ChunkAnalysis(
            concepts=[ChunkConcept(name="Physical AI", summary="s", section_ids=[ref])],
            objectives=[ChunkObjective(
                objective="Distinguish Physical AI by identifying the closed loop",
                concept="Physical AI", section_ids=[ref], cognitive_level="understand",
                difficulty_support=[DifficultyClaim(level="easy", evidence="the loop is defined")],
                capacity=capacity("closed loop separates Physical AI from website AI",
                                  "robots, autonomous vehicles, drones, smart factory machines",
                                  "chatbot output is text on a screen"),
                variation=cases, taught=["A chatbot's output is text on a screen."], derived=[])])
    artifact = analyze_sources(load_bundle(md), spec, settings_for(tmp_path),
                               FakeLLMClient({"ChunkAnalysis": analyst}), tmp_path / "runs.db")
    return spec, artifact


def test_narrow_objective_cannot_host_three_versions_and_is_reported(tmp_path):
    spec, artifact = _variation_analysis(tmp_path, dp_u1_f001_cases())
    objective = artifact.objectives[0]
    assert objective.variant_feasibility == {"easy": 1}
    assert objective.capacity.max_distinct_assessment_points == 3      # capacity is separate
    blueprint = plan(spec, artifact.to_blueprint_objectives(), artifact.scope)
    assert not blueprint.valid
    issue = next(i for i in blueprint.issues if i.code == "variant_infeasible")
    assert "3 versions" in issue.message and "variant feasibility" in issue.message
    assert all(len(f.variants) == 3 for f in blueprint.families)       # never reduced


def test_prompt_asks_for_source_terms_and_reasoning_not_formats():
    prompt = (REPO_ROOT / "prompts" / "objectives.txt").read_text(encoding="utf-8")
    assert "in the source's own words" in prompt and "Count reasoning, not examples" in prompt
    assert "Never list question formats" in prompt
    schema = VariationCase.model_json_schema()["properties"]
    assert {"case", "reasoning", "levels"} <= set(schema)


# ---------------------------------------------------------------------------
# 2. Durable, section-based difficulty override
# ---------------------------------------------------------------------------

def section_spec(**override) -> AssessmentSpec:
    data = biology_spec_data()
    data["objective_overrides"] = [{
        "source_section": "rm:section-2", "section_heading_contains": "Cell Membrane",
        "allowed_difficulty": ["easy"], "reason": "The section gives definitions only.",
        "provenance": "Phase 5.6 regression fixture", **override}]
    return AssessmentSpec.model_validate(data)


def scope(*titles) -> ScopeArtifact:
    sections = [SectionScope(section_id=f"rm:section-{i}", source_type="reading_material",
                             title=t, unit="B1" if i < 5 else "B2", unit_method="heading",
                             in_scope=True) for i, t in titles]
    return ScopeArtifact.model_construct(sections=sections, units=[], items=[], warnings=[],
                                         files={}, source_mode="rm_only", ppt_supplied=False)


def section_objs(first_id="OBJ-B1-001", extra_citing=False):
    objs = [Objective(id=first_id, unit="B1", text="Explain what the membrane does",
                      difficulty_levels=["easy", "hard"], source_refs=["rm:section-2"]),
            Objective(id="OBJ-B1-777", unit="B1", text="Diagnose transport problems",
                      difficulty_levels=["easy", "hard"],
                      source_refs=["rm:section-3"] + (["rm:section-2"] if extra_citing else [])),
            Objective(id="OBJ-B2-001", unit="B2", text="z", difficulty_levels=["easy", "hard"],
                      source_refs=["rm:section-6"])]
    return objs


SCOPE = scope((2, "The Cell Membrane"), (3, "The Nucleus"), (6, "Light Reactions"))


def _overrides(blueprint):
    return {i.code for i in blueprint.issues if i.code.startswith("objective_override")}


@pytest.mark.parametrize("objective_id", ["OBJ-B1-001", "OBJ-B1-042"])
def test_section_override_survives_regenerated_objective_ids(objective_id):
    blueprint = plan(section_spec(), section_objs(first_id=objective_id), SCOPE)
    record = blueprint.overrides[0]
    assert (record.objective_id, record.matched_by, record.source_section) == (
        objective_id, "source_section", "rm:section-2")
    assert record.after == ["easy"] and record.reason and record.provenance
    assert not any(f.objective_id == objective_id and f.difficulty == "hard"
                   for f in blueprint.families)


def test_mismatched_section_heading_is_reported_not_applied():
    blueprint = plan(section_spec(section_heading_contains="Photosynthesis"), section_objs(), SCOPE)
    assert not blueprint.overrides and "objective_override_section_mismatch" in _overrides(blueprint)


def test_missing_section_is_reported_not_applied():
    blueprint = plan(section_spec(source_section="rm:section-99"), section_objs(), SCOPE)
    assert not blueprint.overrides and "objective_override_section_missing" in _overrides(blueprint)


def test_ambiguous_section_match_is_reported_not_applied():
    blueprint = plan(section_spec(), section_objs(extra_citing=True), SCOPE)
    assert not blueprint.overrides
    issue = next(i for i in blueprint.issues if i.code == "objective_override_ambiguous")
    assert "OBJ-B1-001" in issue.message and "OBJ-B1-777" in issue.message
    narrowed = plan(section_spec(objective_contains="membrane"), section_objs(extra_citing=True),
                    SCOPE)
    assert [o.objective_id for o in narrowed.overrides] == ["OBJ-B1-001"]


def test_section_override_without_scope_is_not_applied():
    blueprint = plan(section_spec(), section_objs())
    assert not blueprint.overrides and "objective_override_unverifiable" in _overrides(blueprint)


@pytest.mark.parametrize("override, message", [
    ({"objective_id": "X", "objective_contains": "abc"}, "exactly one"),
    ({"section_heading_contains": None}, "section_heading_contains"),
])
def test_invalid_section_overrides_are_rejected(override, message):
    with pytest.raises(Exception, match=message):
        section_spec(**override)


@pytest.mark.parametrize("analysis, objective_id, before", [
    ("applied_iot_v0_phase4", "OBJ-U1-024", ["medium", "hard"]),
    ("applied_iot_v0_phase5_2_small", "OBJ-U1-024", ["easy", "medium", "hard"]),
    ("applied_iot_v0_phase5_5_small", "OBJ-U1-022", ["easy", "medium", "hard"]),
])
def test_applied_iot_override_follows_the_section_across_reanalyses(analysis, objective_id, before):
    spec = load_spec(REPO_ROOT / "specs" / "applied_iot.yaml")
    artifact = AnalysisArtifact.model_validate_json(
        (REPO_ROOT / "benchmarks" / analysis / "rmb_analysis.json").read_text(encoding="utf-8"))
    blueprint = plan(spec, artifact.to_blueprint_objectives(), artifact.scope)
    record = blueprint.overrides[0]
    assert (record.objective_id, record.before) == (objective_id, before)
    assert "hard" not in record.after and record.source_section == "rm:section-34"
    assert not any(f.objective_id == objective_id and f.difficulty == "hard"
                   for f in blueprint.families)


# ---------------------------------------------------------------------------
# 3. Taught vs derived: prose and table rows
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("section, claim", [               # the live Phase 5.5 false positives
    ("rm:section-3", "Traditional software: inputs are data (keystrokes, files, network "
                     "messages), outputs are data (text, pixels, files)."),
    ("rm:section-3", "If something goes wrong in traditional software, you get an error message."),
    ("rm:section-11", "Sense: converts a physical quantity into an electrical signal; input: "
                      "light, heat, sound, motion, pressure, distance; output: a voltage (or "
                      "another electrical signal)."),
    ("rm:section-34", "Short circuit. A path with almost no resistance connects two points that "
                      "should not be connected directly. With R close to zero, I = V / R becomes "
                      "very large."),
])
def test_supported_prose_and_table_rows_are_taught(section, claim):
    assert classify_claim(claim, rmb(section)) == "taught"


def test_table_cell_equations_are_taught_only_with_the_exact_values():
    section = next(s.id for s in load_bundle(REPO_ROOT / "examples" / "IoT_Foundations_RMB.md")
                   .sections if "LDR resistance" in s.render())
    text = rmb(section)
    assert classify_claim("Bright light: LDR = 1 kΩ, V_out = 3.3 × 10 / (1 + 10) = 3.0 V",
                          text) == "taught"
    assert classify_claim("Bright light: LDR = 1 kΩ, V_out = 3.3 × 10 / (1 + 10) = 2.0 V",
                          text) == "unsupported"


def test_parallel_resistance_formula_is_taught_only_where_the_source_states_it():
    formula = "R_total = (R1 × R2) ÷ (R1 + R2)"
    toolkit = rma("rm:section-19")                       # "R_total is less than the smallest"
    assert classify_claim(formula, toolkit) == "unsupported"
    assert classify_claim("Parallel: same voltage; currents add; R_total is less than the "
                          "smallest", toolkit) == "taught"
    stated = next(s.render() for s in load_bundle(REPO_ROOT / "examples" / "IoT_Foundations_RMB.md")
                  .sections if "R_total = (R1 × R2) ÷ (R1 + R2)" in s.render())
    assert classify_claim(formula, stated) == "taught"


@pytest.mark.parametrize("claim", [
    "Residual-current devices in many countries are designed to trip at around 30 mA.",
    "The total resistance of two parallel resistors equals their product divided by their sum.",
    "Parallel: same voltage; currents add; R_total is less than the smallest; voltage is 9 V.",
])
def test_loose_overlap_never_makes_outside_knowledge_taught(claim):
    assert classify_claim(claim, rma("rm:section-19")) != "taught"


def test_claim_categories_stay_distinct_and_derived_needs_a_grounded_basis():
    toolkit = rma("rm:section-19")
    out = split_taught(
        taught=["Series: same current; voltages add; R_total = R1 + R2 + …",
                "R_total = R1 × R2 ÷ (R1 + R2)",
                "Parallel branches always draw equal current"],
        derived=["Two equal parallel resistors halve the resistance — derived from: same "
                 "voltage; currents add; V = I × R",
                 "Parallel conductances add",
                 "Kirchhoff's flux theorem — derived from: magnetic induction in coils"],
        source_text=toolkit)
    assert out["taught"] == ["Series: same current; voltages add; R_total = R1 + R2 + …"]
    assert out["unsupported"] == ["R_total = R1 × R2 ÷ (R1 + R2)"]
    assert out["derived"] == ["Two equal parallel resistors halve the resistance — derived from: "
                              "same voltage; currents add; V = I × R"]
    assert "Parallel conductances add — derivation basis not given" in out["uncertain"]
    assert any(u.startswith("Kirchhoff's flux theorem") and "basis not found" in u
               for u in out["uncertain"])
    assert not any(c.startswith("Parallel branches always") for c in out["taught"])
