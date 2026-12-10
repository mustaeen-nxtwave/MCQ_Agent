"""
Phase 4: deterministic blueprint — families, objectives, difficulty, units,
segments, versions, reuse, provenance and validation. No LLM calls anywhere.
"""

import copy
import json
import re
from collections import Counter

import pytest
from pydantic import ValidationError

from mcq_agent.blueprint import Objective, plan, validate_blueprint
from mcq_agent.objectives import AnalysisArtifact, analyze_sources
from mcq_agent.scope import resolve_scope
from mcq_agent.sources import load_bundle
from mcq_agent.spec import AssessmentSpec, load_spec

from tests.fakes import REPO_ROOT
from tests.source_builders import BIOLOGY, BIOLOGY_SLIDES, biology_spec_data, write_md, write_pptx
from tests.test_sources_scope import _client, _settings

LEVELS = ["easy", "medium", "hard"]
BENCHMARK = REPO_ROOT / "benchmarks" / "applied_iot_v0_phase4"


# ---------------------------------------------------------------------------
# A generic multi-unit course (no subject at all)
# ---------------------------------------------------------------------------

def course_spec(units=4, **pool_overrides) -> dict:
    unit_ids = [f"U{i}" for i in range(1, units + 1)]
    return {
        "subject": "Course", "module": "Course",
        "units": [{"id": u, "title": f"Unit {u}",
                   "segments": [{"id": "S1"}, {"id": "S2"}]} for u in unit_ids],
        "difficulty_levels": [{"id": lvl, "description": lvl} for lvl in LEVELS],
        "metadata_fields": {
            "pool": {"source": "pool"}, "unit": {"source": "blueprint"},
            "topic": {"source": "analysis"},
            "family": {"source": "blueprint", "id_template": "{pool_code}_{unit}_F{n:03}"},
            "version": {"source": "blueprint", "labels": ["primary", "v2", "v3", "v4"]},
            "difficulty": {"source": "blueprint"}},
        "question_pools": [
            {"tag": "practice", "code": "PR", "families": 6, "variants": 3,
             "scope": {"per": "unit"}, "difficulty": {"easy": 2, "medium": 2, "hard": 2},
             **pool_overrides.get("practice", {})},
            {"tag": "exam", "code": "EX", "families": 30, "variants": 2,
             "scope": {"per": "module"}, "difficulty": {"easy": 9, "medium": 12, "hard": 9},
             "unit_distribution": dict(zip(unit_ids, [8, 8, 7, 7][:units]))
             if units == 4 else None, **pool_overrides.get("exam", {})},
            {"tag": "warmup", "code": "WU", "questions": 2,
             "scope": {"per": "segment", "segment": 1}, "difficulty": {"easy": 2},
             **pool_overrides.get("warmup", {})},
        ],
    }


def course_objectives(units=4, per_unit=10) -> list[Objective]:
    out = []
    for u in range(1, units + 1):
        for i in range(1, per_unit + 1):
            out.append(Objective(
                id=f"OBJ-U{u}-{i:03d}", unit=f"U{u}", text=f"objective {i} of unit {u}",
                topic=f"topic {(i - 1) // 3}", segment="S1" if i <= per_unit // 2 else "S2",
                source_refs=[f"rm:section-{u * 100 + i}"], scope_refs=[f"rm:section-{u * 100 + i}"],
                difficulty_levels=[LEVELS[(i - 1) % 3], LEVELS[i % 3]]))   # two levels each
    return out


def _spec(data):
    return AssessmentSpec.model_validate(data)


def _by_pool(blueprint, pool):
    return [f for f in blueprint.families if f.pool == pool]


# ---------------------------------------------------------------------------
# 1-3  Units: single, multi, uneven distribution
# ---------------------------------------------------------------------------

def test_single_unit_assessment():
    blueprint = plan(_spec(course_spec(units=1)), course_objectives(units=1))
    assert blueprint.valid, blueprint.issues
    assert {f.unit for f in blueprint.families} == {"U1"}
    assert len(_by_pool(blueprint, "practice")) == 6
    assert len(_by_pool(blueprint, "exam")) == 30


def test_multi_unit_assessment():
    blueprint = plan(_spec(course_spec()), course_objectives())
    assert blueprint.valid, blueprint.issues
    practice = _by_pool(blueprint, "practice")
    assert Counter(f.unit for f in practice) == {"U1": 6, "U2": 6, "U3": 6, "U4": 6}
    assert all(f.objective_id.startswith(f"OBJ-{f.unit}-") for f in practice)


def test_uneven_unit_distribution_keeps_both_totals_exact():
    blueprint = plan(_spec(course_spec()), course_objectives())
    exam = _by_pool(blueprint, "exam")
    assert Counter(f.unit for f in exam) == {"U1": 8, "U2": 8, "U3": 7, "U4": 7}
    assert Counter(f.difficulty for f in exam) == {"easy": 9, "medium": 12, "hard": 9}
    assert all(f.objective_id.startswith(f"OBJ-{f.unit}-") for f in exam)
    assert len({f.family_id for f in exam}) == 30
    assert next(p for p in blueprint.pools if p.tag == "exam").units == {
        "U1": 8, "U2": 8, "U3": 7, "U4": 7}


def test_module_without_unit_distribution_follows_objectives():
    blueprint = plan(_spec(course_spec(units=2)), course_objectives(units=2))
    exam = _by_pool(blueprint, "exam")
    assert {f.instance for f in exam} == {"MOD"}
    assert {f.unit for f in exam} == {"U1", "U2"}             # each family takes its objective's unit
    assert all(f.family_id.startswith("EX_MOD_F") for f in exam)


# ---------------------------------------------------------------------------
# 4-6  Difficulty and objectives
# ---------------------------------------------------------------------------

def test_difficulty_distribution_is_exact_per_instance():
    blueprint = plan(_spec(course_spec()), course_objectives())
    for unit in ("U1", "U2", "U3", "U4"):
        practice = [f for f in _by_pool(blueprint, "practice") if f.unit == unit]
        assert Counter(f.difficulty for f in practice) == {"easy": 2, "medium": 2, "hard": 2}


def test_inexact_ratios_are_rejected_not_rounded():
    data = course_spec()
    data["question_pools"][0]["difficulty"] = {"easy": 1 / 3, "medium": 1 / 3, "hard": 1 / 3}
    data["question_pools"][0]["families"] = 7
    with pytest.raises(ValidationError, match="do not give whole counts"):
        _spec(data)


def test_objectives_are_spread_not_repeated():
    blueprint = plan(_spec(course_spec(units=1)), course_objectives(units=1, per_unit=10))
    exam = Counter(f.objective_id for f in _by_pool(blueprint, "exam"))
    assert len(exam) == 10                                   # every objective used
    assert max(exam.values()) - min(exam.values()) <= 1       # 30 families over 10 → 3 each
    practice = Counter(f.objective_id for f in _by_pool(blueprint, "practice"))
    assert max(practice.values()) == 1                        # 6 families, 10 objectives
    assert any(i.code == "objective_repeated" and i.pool == "exam" for i in blueprint.issues)


def test_weighted_objective_distribution():
    data = course_spec(units=1)
    data["question_pools"][1]["objective_distribution"] = "weighted"
    objectives = [o.model_copy(update={"difficulty_levels": [], "weight": 3 if o.id.endswith("001") else 1})
                  for o in course_objectives(units=1, per_unit=4)]
    exam = Counter(f.objective_id for f in _by_pool(plan(_spec(data), objectives), "exam"))
    assert exam == {"OBJ-U1-001": 15, "OBJ-U1-002": 5, "OBJ-U1-003": 5, "OBJ-U1-004": 5}


def test_objective_difficulty_compatibility_is_enforced():
    blueprint = plan(_spec(course_spec()), course_objectives())
    levels = {o.id: o.difficulty_levels for o in course_objectives()}
    assert all(f.difficulty in levels[f.objective_id] for f in blueprint.families)


def test_impossible_difficulty_is_reported_not_violated():
    objectives = [o.model_copy(update={"difficulty_levels": ["easy", "medium"]})
                  for o in course_objectives(units=1)]
    blueprint = plan(_spec(course_spec(units=1)), objectives)
    hard = [f for f in blueprint.families if f.difficulty == "hard"]
    assert hard and all(f.objective_id is None for f in hard)
    assert not blueprint.valid
    assert any(i.code == "difficulty_unsupported" and "no eligible objective supports it"
               in i.message for i in blueprint.issues)


def test_objective_cap_is_respected_and_reported():
    data = course_spec(units=1, exam={"max_families_per_objective": 2})
    blueprint = plan(_spec(data), course_objectives(units=1, per_unit=10))
    exam = Counter(f.objective_id for f in _by_pool(blueprint, "exam") if f.objective_id)
    assert max(exam.values()) <= 2
    assert any(i.code == "difficulty_unsupported" and "max_families_per_objective" in i.message
               for i in blueprint.issues)


def test_missing_objectives_are_reported():
    blueprint = plan(_spec(course_spec(units=1)), [])
    assert not blueprint.valid
    assert {i.code for i in blueprint.issues} >= {"no_eligible_objectives", "family_count"}


# ---------------------------------------------------------------------------
# 7-8  Segments
# ---------------------------------------------------------------------------

def test_segment_pools_use_only_their_segment():
    blueprint = plan(_spec(course_spec()), course_objectives())
    segment_of = {o.id: o.segment for o in course_objectives()}
    warmup = _by_pool(blueprint, "warmup")
    assert len(warmup) == 8 and {f.segment for f in warmup} == {"S1"}
    assert all(segment_of[f.objective_id] == "S1" for f in warmup)


def test_unresolved_segment_is_reported_not_assigned(tmp_path):
    data = biology_spec_data(segment_headings=False)                 # segment_fallback: none
    data["question_pools"].append({"tag": "starter", "code": "ST", "questions": 2,
                                   "scope": {"per": "segment", "segment": 1, "units": ["B1"]},
                                   "difficulty": {"easy": 2}})
    spec = _spec(data)
    artifact = analyze_sources(load_bundle(write_md(BIOLOGY, tmp_path / "b.md")), spec,
                               _settings(tmp_path), _client(), tmp_path / "runs.db")
    blueprint = plan(spec, artifact.to_blueprint_objectives(), artifact.scope)

    assert _by_pool(blueprint, "starter") == []
    assert any(i.code == "segment_unresolved" and i.pool == "starter" for i in blueprint.issues)
    assert not blueprint.valid


# ---------------------------------------------------------------------------
# 9-12  Ids, versions, reuse
# ---------------------------------------------------------------------------

def test_family_ids_are_globally_unique_and_follow_the_template():
    blueprint = plan(_spec(course_spec()), course_objectives())
    ids = [f.family_id for f in blueprint.families]
    assert len(ids) == len(set(ids))
    assert all(re.fullmatch(r"(PR|EX|WU)_(U\d|MOD)_F\d{3}", i) for i in ids)
    template = course_spec()
    template["metadata_fields"]["family"]["id_template"] = "{pool}-{n}"   # no unit in the id
    with_collisions = plan(_spec(template), course_objectives())
    assert any(i.code == "question_id_duplicate" for i in with_collisions.issues)


def test_versions_are_structural_and_unique():
    blueprint = plan(_spec(course_spec()), course_objectives())
    practice = _by_pool(blueprint, "practice")[0]
    assert practice.versions == ["primary", "v2", "v3"]
    assert [v.question_id for v in practice.variants] == [
        f"{practice.family_id}_{v}" for v in ("primary", "v2", "v3")]
    assert _by_pool(blueprint, "exam")[0].versions == ["primary", "v2"]
    assert _by_pool(blueprint, "warmup")[0].versions == ["primary"]


def test_family_reuse_is_off_by_default():
    blueprint = plan(_spec(course_spec()), course_objectives())
    owners = {}
    for family in blueprint.families:
        owners.setdefault(family.family_id, set()).add(family.pool)
        assert family.reused_from_pool is None
    assert all(len(p) == 1 for p in owners.values())


def test_explicit_family_reuse_preserves_source_identity():
    data = course_spec(units=1, exam={"family_reuse": {"allowed": True,
                                                       "source_pools": ["practice"]}})
    blueprint = plan(_spec(data), course_objectives(units=1))
    practice = {f.family_id: f for f in _by_pool(blueprint, "practice")}
    reused = [f for f in _by_pool(blueprint, "exam") if f.reused_from_pool]

    assert len(reused) == 6 and all(f.reused_from_pool == "practice" for f in reused)
    for family in reused:
        source = practice[family.family_id]
        assert (family.objective_id, family.difficulty) == (source.objective_id, source.difficulty)
        assert [v.question_id for v in family.variants] == \
            [v.question_id for v in source.variants][:2]
    assert blueprint.valid, blueprint.issues


# ---------------------------------------------------------------------------
# 13-14  Provenance and scope
# ---------------------------------------------------------------------------

def _biology_blueprint(tmp_path, ppt=False):
    spec = _spec(biology_spec_data())
    md = write_md(BIOLOGY, tmp_path / "bio.md")
    deck = write_pptx(BIOLOGY_SLIDES, tmp_path / "bio.pptx") if ppt else None
    bundle = load_bundle(md, deck)
    artifact = analyze_sources(bundle, spec, _settings(tmp_path), _client(), tmp_path / "runs.db")
    return spec, bundle, artifact, plan(spec, artifact.to_blueprint_objectives(), artifact.scope)


def test_provenance_traces_question_to_source(tmp_path):
    spec, bundle, artifact, blueprint = _biology_blueprint(tmp_path, ppt=True)
    objectives = {o.objective_id: o for o in artifact.objectives}
    assert blueprint.valid, blueprint.issues and blueprint.source_mode == "rm_with_ppt"

    for record in blueprint.generator_records(spec):
        question_id = record["versions"][0]["question_id"]                 # question
        family = blueprint.family(record["family_id"], record["pool"])     # → family
        objective = objectives[family.objective_id]                        # → objective
        assert question_id.startswith(family.family_id)
        assert family.source_refs == objective.source_refs and family.scope_refs
        for ref in family.source_refs:                                     # → scope → section
            assert artifact.scope.section(ref).in_scope
            section = bundle.section(ref)                                  # RM section or slide
            assert section.file.endswith("bio.md" if ref.startswith("rm:") else "bio.pptx")
            assert section.locator
        assert all(r.startswith("ppt:slide-") for r in family.scope_refs)  # PPT sets scope


def test_out_of_scope_objectives_are_rejected(tmp_path):
    spec, bundle, artifact, _ = _biology_blueprint(tmp_path)
    excluded = next(s.section_id for s in artifact.scope.sections
                    if s.reason and s.reason.startswith("excluded"))
    rogue = Objective(id="OBJ-B2-999", unit="B2", text="cite the references",
                      source_refs=[excluded], difficulty_levels=["easy", "hard"])
    blueprint = plan(spec, artifact.to_blueprint_objectives() + [rogue], artifact.scope)

    assert "OBJ-B2-999" not in {f.objective_id for f in blueprint.families}
    assert any(i.code == "objective_out_of_scope" and "OBJ-B2-999" in i.message
               for i in blueprint.issues)


# ---------------------------------------------------------------------------
# 15  Invalid configuration
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mutate, message", [
    (lambda d: d["question_pools"][1].update(unit_distribution={"U9": 30}), "unknown unit 'U9'"),
    (lambda d: d["question_pools"][0].update(unit_distribution={"U1": 6}), "needs scope per: module"),
    (lambda d: d["question_pools"][1].update(unit_distribution={"U1": 10, "U2": 10}),
     "expected 30"),
    (lambda d: d["question_pools"][1].update(questions=31, families=None), "not divisible by 2"),
    (lambda d: d["question_pools"][0].update(variants=5), "labels"),
])
def test_invalid_configuration_is_rejected(mutate, message):
    data = copy.deepcopy(course_spec())
    mutate(data)
    with pytest.raises(ValidationError, match=message):
        _spec(data)


def test_questions_resolve_to_families_through_variants():
    data = course_spec()
    data["question_pools"][1].update(questions=60, families=None)       # 60 questions / 2 versions
    exam = _by_pool(plan(_spec(data), course_objectives()), "exam")
    assert len(exam) == 30 and sum(len(f.variants) for f in exam) == 60


def test_validator_flags_tampered_blueprints():
    spec, objectives = _spec(course_spec()), course_objectives()
    blueprint = plan(spec, objectives)
    tampered = blueprint.model_copy(deep=True)
    tampered.families[0].difficulty = "hard" if tampered.families[0].difficulty != "hard" else "easy"
    tampered.families[1].objective_id = "OBJ-U4-001"
    tampered.families.append(tampered.families[2].model_copy(update={"pool": "warmup"}))
    codes = {i.code for i in validate_blueprint(tampered, spec, objectives)}
    assert {"difficulty_totals", "objective_wrong_unit", "family_id_collision"} <= codes


# ---------------------------------------------------------------------------
# 16  Determinism
# ---------------------------------------------------------------------------

def test_blueprint_is_deterministic(tmp_path):
    spec, _bundle, artifact, first = _biology_blueprint(tmp_path)
    second = plan(spec, artifact.to_blueprint_objectives(), artifact.scope)
    assert first.model_dump() == second.model_dump()
    shuffled = list(reversed(artifact.to_blueprint_objectives()))
    assert plan(spec, shuffled, artifact.scope).model_dump() == first.model_dump()


# ---------------------------------------------------------------------------
# 17-18  Applied IoT benchmark and a non-IoT subject
# ---------------------------------------------------------------------------

def test_applied_iot_benchmark_blueprint():
    # The frozen Phase 4 blueprint predates objective_overrides (Phase 5.5/5.6), so it is
    # compared with a plan of the same spec without them; the durable open/short override
    # does apply to this analysis — see tests/test_phase5_6.py.
    spec = load_spec(REPO_ROOT / "specs" / "applied_iot.yaml").model_copy(
        update={"objective_overrides": []})
    artifact = AnalysisArtifact.model_validate_json(
        (BENCHMARK / "rmb_analysis.json").read_text(encoding="utf-8"))
    blueprint = plan(spec, artifact.to_blueprint_objectives(), artifact.scope)

    assert blueprint.valid, blueprint.issues
    pools = {p.tag: p for p in blueprint.pools}
    assert {t: (p.families, p.questions) for t, p in pools.items()} == {
        "classroom_a": (5, 5), "classroom_b": (5, 5),
        "daily_practice": (20, 60), "module_quiz": (30, 90)}
    assert pools["daily_practice"].difficulty == {"easy": 6, "medium": 8, "hard": 6}
    assert pools["module_quiz"].difficulty == {"easy": 9, "medium": 12, "hard": 9}
    assert {f.segment for f in _by_pool(blueprint, "classroom_a")} == {"S1"}
    assert {f.segment for f in _by_pool(blueprint, "classroom_b")} == {"S2"}
    assert all(f.topic and f.source_refs for f in blueprint.families)
    frozen = json.loads((BENCHMARK / "blueprint.json").read_text(encoding="utf-8"))
    assert frozen["fingerprint"] == blueprint.fingerprint                 # same inputs
    assert frozen["families"] == json.loads(
        blueprint.model_dump_json(exclude_none=True))["families"]        # same allocation


def test_biology_blueprint_and_no_subject_logic_in_the_engine(tmp_path):
    spec, _bundle, artifact, blueprint = _biology_blueprint(tmp_path)
    assert blueprint.valid, blueprint.issues
    assert blueprint.subject == "Biology_101"
    assert Counter(f.unit for f in blueprint.families) == {"B1": 4, "B2": 4}
    assert all(f.family_id.startswith("QZ_B") for f in blueprint.families)

    engine = (REPO_ROOT / "mcq_agent" / "blueprint.py").read_text(encoding="utf-8").lower()
    terms = ["iot", "esp32", "mqtt", "ros 2", "rclpy", "robot", "sensor", "gpio",
             "daily_practice", "module_quiz", "classroom", "first half", "second half"]
    assert not [t for t in terms if re.search(rf"\b{re.escape(t)}\b", engine)]


# ---------------------------------------------------------------------------
# 19-20  Variant counts and custom pools without code changes
# ---------------------------------------------------------------------------

def test_different_variant_counts():
    data = course_spec()
    data["question_pools"][0]["variants"] = 4
    blueprint = plan(_spec(data), course_objectives())
    practice = _by_pool(blueprint, "practice")
    assert all(f.versions == ["primary", "v2", "v3", "v4"] for f in practice)
    plan_entry = next(p for p in blueprint.pools if p.tag == "practice")
    assert plan_entry.questions == 96 and plan_entry.variant_requirements.versions == [
        "primary", "v2", "v3", "v4"]
    assert next(p for p in blueprint.pools if p.tag == "warmup").variant_requirements is None


def test_custom_pool_needs_only_configuration():
    data = course_spec()
    data["question_pools"].append({
        "tag": "revision", "code": "RV", "families": 12, "variants": 2,
        "scope": {"per": "module", "units": ["U1", "U2"]},
        "difficulty": {"easy": 0.25, "medium": 0.5, "hard": 0.25},
        "unit_distribution": {"U1": 0.5, "U2": 0.5}})
    blueprint = plan(_spec(data), course_objectives())
    revision = _by_pool(blueprint, "revision")
    assert blueprint.valid, blueprint.issues
    assert Counter(f.unit for f in revision) == {"U1": 6, "U2": 6}
    assert Counter(f.difficulty for f in revision) == {"easy": 3, "medium": 6, "hard": 3}


def test_structural_blueprint_without_objectives_still_works():
    blueprint = plan(load_spec(REPO_ROOT / "specs" / "applied_iot.yaml"))
    assert blueprint.valid and len(blueprint.slots) == 60                # .slots compatibility
    assert all(f.objective_id is None for f in blueprint.families)


# ---------------------------------------------------------------------------
# CLI: build, inspect, validate, save — no API calls
# ---------------------------------------------------------------------------

def test_plan_cli_with_analysis(tmp_path):
    from typer.testing import CliRunner

    from mcq_agent.cli import app

    out = tmp_path / "blueprint.json"
    args = ["plan", "--spec", str(REPO_ROOT / "specs" / "applied_iot.yaml"),
            "--analysis", str(BENCHMARK / "rmb_analysis.json")]
    result = CliRunner().invoke(app, args + ["-o", str(out)])
    assert result.exit_code == 0, result.output
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["source_mode"] == "rm_only" and len(saved["families"]) == 60
    assert saved["blueprint_version"] == 2 and saved["spec_version"] == 1

    shown = CliRunner().invoke(app, args + ["--show", "DP_U1_F001"])
    record = json.loads(shown.output)
    assert record["family_id"] == "DP_U1_F001" and record["variant_requirements"]["preserve"]

    bad = tmp_path / "bad.yaml"
    spec = load_spec(REPO_ROOT / "specs" / "applied_iot.yaml").model_dump(mode="json")
    spec["question_pools"][2]["difficulty"] = {"hard": 20}               # 20 hard families,
    spec["question_pools"][2]["max_families_per_objective"] = 1          # ≈10 hard objectives
    import yaml
    bad.write_text(yaml.safe_dump(spec), encoding="utf-8")
    failing = CliRunner().invoke(app, ["plan", "--spec", str(bad), "--analysis",
                                       str(BENCHMARK / "rmb_analysis.json")])
    assert failing.exit_code == 1 and "difficulty_unsupported" in failing.output
