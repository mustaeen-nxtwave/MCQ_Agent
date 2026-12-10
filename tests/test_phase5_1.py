"""Phase 5.1: stricter difficulty eligibility and assessment-point duplicate policy (offline)."""

from __future__ import annotations

import re
from collections import Counter

import pytest

from mcq_agent import authoring
from mcq_agent.authoring import (
    AcceptedQuestion,
    AssessmentPointVerdict,
    AuthoringContext,
    AuthoringMetrics,
    DraftOption,
    QuestionDraft,
    same_instance,
)
from mcq_agent.blueprint import plan
from mcq_agent.objectives import (
    ChunkAnalysis,
    ChunkConcept,
    ChunkObjective,
    DifficultyClaim,
    analyze_sources,
    eligible_levels,
    required_bloom,
)
from mcq_agent.sources import load_bundle
from mcq_agent.spec import AssessmentSpec, load_spec

from tests.fakes import REPO_ROOT, FakeLLMClient
from tests.test_sources_scope import capacity, extras, section_points
from tests.source_builders import BIOLOGY, biology_spec_data, write_md
from tests.test_authoring import (
    BANK,
    Generator,
    bio_spec,
    make_draft,
    passing_critic,
    run,
    settings_for,
    world,  # noqa: F401 — fixture
)


def claim(level, evidence="the cited section gives the needed conditions"):
    return DifficultyClaim(level=level, evidence=evidence)


def objective(cognitive, *levels, evidence=None):
    return ChunkObjective(objective="Classify an example into the taught categories",
                          concept="c", section_ids=["rm:section-2"], cognitive_level=cognitive,
                          difficulty_support=[claim(lvl, evidence) if evidence is not None
                                              else claim(lvl) for lvl in levels],
                          capacity=capacity("an example"), **extras())


IOT = load_spec(REPO_ROOT / "specs" / "applied_iot.yaml")


# ---------------------------------------------------------------------------
# 1. Difficulty eligibility
# ---------------------------------------------------------------------------

def test_each_level_needs_its_distinguishing_bloom_level():
    assert required_bloom(IOT) == {"easy": "remember", "medium": "apply", "hard": "analyze"}
    assert required_bloom(bio_spec()) == {"easy": None, "hard": None}   # no Bloom levels given


@pytest.mark.parametrize("cognitive, kept", [
    ("understand", ["easy"]),
    ("apply", ["easy", "medium"]),           # classification: never hard
    ("analyze", ["easy", "medium", "hard"]),
])
def test_cognitive_level_caps_claimed_difficulty(cognitive, kept):
    levels, dropped = eligible_levels(objective(cognitive, "easy", "medium", "hard"), IOT)
    assert list(levels) == kept
    assert len(dropped) == 3 - len(kept)
    assert all("needs" in d for d in dropped)


def test_claims_without_evidence_are_dropped():
    levels, dropped = eligible_levels(objective("analyze", "hard", evidence="yes"), IOT)
    assert levels == {} and dropped == ["hard: no evidence"]


def test_ineligible_claims_are_warned_and_empty_objectives_discarded(tmp_path):
    spec = AssessmentSpec.model_validate(biology_spec_data() | {"difficulty_levels": [
        {"id": "easy", "description": "recall", "bloom_levels": ["remember", "understand"]},
        {"id": "hard", "description": "reasoning", "bloom_levels": ["apply", "analyze"]}]})
    bundle = load_bundle(write_md(BIOLOGY, tmp_path / "bio.md"))

    def analyst(prompt):
        ids = re.findall(r"^\[(rm:section-\d+)\]", prompt.split("<source_sections>")[1], re.M)
        return ChunkAnalysis(
            concepts=[ChunkConcept(name="c", summary="s", section_ids=ids[:1])],
            objectives=[
                ChunkObjective(objective=f"Classify examples from {ids[0]}", concept="c",
                               section_ids=ids[:1], cognitive_level="understand",
                               difficulty_support=[claim("easy"), claim("hard")],
                               capacity=capacity(*section_points(prompt.split("<source_sections>")[1], ids[0])),
                               **extras()),
                ChunkObjective(objective=f"Diagnose situations using {ids[0]}", concept="c",
                               section_ids=ids[:1], cognitive_level="analyze",
                               difficulty_support=[claim("easy"), claim("hard")],
                               capacity=capacity(*section_points(prompt.split("<source_sections>")[1], ids[0])),
                               **extras()),
                ChunkObjective(objective=f"Recall a list in {ids[0]}", concept="c",
                               section_ids=ids[:1], cognitive_level="remember",
                               difficulty_support=[claim("hard")],
                               capacity=capacity(*section_points(prompt.split("<source_sections>")[1], ids[0])),
                               **extras()),
            ])
    client = FakeLLMClient({"ChunkAnalysis": analyst})
    artifact = analyze_sources(bundle, spec, settings_for(tmp_path), client, tmp_path / "runs.db")

    by_text = {o.objective.split(" ")[0]: o for o in artifact.objectives}
    assert by_text["Classify"].difficulty_levels == ["easy"]
    assert by_text["Classify"].cognitive_level == "understand"
    assert by_text["Diagnose"].difficulty_levels == ["easy", "hard"]
    assert set(by_text["Diagnose"].difficulty_evidence) == {"easy", "hard"}
    assert "Recall" not in by_text                                  # nothing eligible
    assert any("hard: needs apply, objective reaches understand" in w for w in artifact.warnings)
    assert any("no eligible difficulty" in w for w in artifact.warnings)
    prompt = client.calls[0][1]
    assert "needs cognitive_level apply or higher" in prompt and "at most apply" in prompt


def test_blueprint_only_gives_hard_slots_to_hard_eligible_objectives(tmp_path):
    from mcq_agent.blueprint import Objective
    spec = bio_spec()
    objectives = [Objective(id="O1", unit="B1", text="classify", difficulty_levels=["easy"],
                            source_refs=["rm:section-2"]),
                  Objective(id="O2", unit="B1", text="diagnose", difficulty_levels=["easy", "hard"],
                            source_refs=["rm:section-3"]),
                  Objective(id="O3", unit="B2", text="x", difficulty_levels=["easy", "hard"],
                            source_refs=["rm:section-6"])]
    blueprint = plan(spec, objectives)
    hard = [f for f in blueprint.families if f.difficulty == "hard" and f.unit == "B1"]
    assert hard and {f.objective_id for f in hard} == {"O2"}


def test_version_1_artifacts_still_load():
    import json
    from mcq_agent.objectives import AnalysisArtifact
    path = REPO_ROOT / "benchmarks" / "applied_iot_v0_phase4" / "rmb_analysis.json"
    artifact = AnalysisArtifact.model_validate_json(path.read_text(encoding="utf-8"))
    assert artifact.objectives and artifact.objectives[0].cognitive_level is None
    assert json.loads(path.read_text(encoding="utf-8"))["objectives"]


# ---------------------------------------------------------------------------
# 2. Duplicate policy: same narrow assessment point, not same objective
# ---------------------------------------------------------------------------

def test_same_instance_rules():
    stem = "A 12 V supply drives a 4 kΩ resistor. The resistor is replaced by 2 kΩ. New current?"
    assert same_instance(stem, [], stem.replace("12", "9").replace("4", "8"), [])
    opts = ["3 mA", "6 mA", "12 mA", "1.5 mA"]
    assert same_instance(stem, opts, stem + " ", list(reversed(opts)))
    other = "A 12 V supply drives a 4 kΩ resistor. The supply is doubled to 24 V. New current?"
    assert same_instance(stem, opts, other, opts) is None          # different point → judge decides


SHARED = "A sample is chilled and then tested for how freely small uncharged molecules pass inward."


def _shared_objective_generator(second_stem: str):
    """Families that share an objective: the first gets BANK[0]; later ones get a look-alike."""
    seen: dict[str, int] = {}

    def mutate(n, draft, prompt):
        key = re.search(r"Learning objective \((.+?)\)", prompt).group(1) + \
            re.search(r"Target difficulty: (\w+)", prompt).group(1)
        index = seen.setdefault(key, len(seen))
        if index in (0, 2) and "REJECTED" not in prompt:            # both families of OBJ-B1-001
            stem = BANK[0][0] if index == 0 else second_stem
            return make_draft(0, prompt, stem=stem, concept_tested="membrane permeability")
        return make_draft(1 + index % 7, prompt)            # BANK[1..7]: never BANK[0]
    return Generator(mutate)


def test_same_objective_different_point_is_not_a_duplicate(world, tmp_path):
    judged = []

    def judge(prompt):
        judged.append(prompt)
        return AssessmentPointVerdict(same_assessment_point=False, reason="different point")
    gen = _shared_objective_generator(
        "A sample is warmed and then tested for how freely charged ions pass inward without "
        "channel proteins. Which result is most likely?")
    dataset, client, blueprint, _ = run(world, tmp_path, generator=gen, critic_concurrency=1,
                                        extra={"AssessmentPointVerdict": judge},
                                        duplicate_detection={"llm_judge": True})

    shared = [q for q in dataset.questions if q.objective_id == blueprint.families[0].objective_id]
    assert len(shared) >= 2 and not dataset.failed_slots
    assert judged and "Learning objective:" in judged[0]
    assert dataset.metrics["deterministic_failures_by_code"].get("duplicate_question", 0) == 0


def test_same_narrow_point_is_a_duplicate(world, tmp_path):
    def judge(prompt):
        return AssessmentPointVerdict(same_assessment_point=True, reason="same point")
    gen = _shared_objective_generator(
        "A sample is cooled and then checked for how easily small uncharged molecules move "
        "inward. Which result is most likely?")
    dataset, client, *_ = run(world, tmp_path, generator=gen, critic_concurrency=1,
                              extra={"AssessmentPointVerdict": judge},
                              duplicate_detection={"llm_judge": True})

    assert dataset.metrics["deterministic_failures_by_code"]["duplicate_question"] >= 1
    assert any("tests the same narrow point" in r for g in [gen.prompts] for r in g
               if "REJECTED" in r)


def test_same_instance_is_a_duplicate_without_any_judge_call(world, tmp_path):
    gen = _shared_objective_generator(SHARED.replace("chilled", "chilled for 12 hours")
                                      + " Which result is most likely?")
    dataset, client, *_ = run(world, tmp_path, generator=gen, critic_concurrency=1,
                              extra={"AssessmentPointVerdict": lambda p: pytest.fail("judged")},
                              duplicate_detection={"llm_judge": True})

    assert dataset.metrics["deterministic_failures_by_code"]["duplicate_question"] >= 1
    assert client.count("AssessmentPointVerdict") == 0          # decided without the judge


def test_without_a_judge_same_objective_look_alikes_are_allowed(world, tmp_path):
    gen = _shared_objective_generator(
        "A sample is warmed and then tested for how freely charged ions pass inward without "
        "channel proteins. Which result is most likely?")
    dataset, *_ = run(world, tmp_path, generator=gen, critic_concurrency=1)

    assert not dataset.failed_slots
    assert dataset.metrics["deterministic_failures_by_code"].get("duplicate_question", 0) == 0


def test_generator_is_told_to_test_a_different_point(world, tmp_path):
    gen = _shared_objective_generator("Which membrane property explains the result here?")
    run(world, tmp_path, generator=gen, critic_concurrency=1)

    later = [p for p in gen.prompts if "ALREADY ASSESSED for this objective" in p]
    assert later and "DIFFERENT specific point" in later[0]


def test_commit_judges_questions_accepted_concurrently(world, tmp_path):
    spec, bundle, artifact, blueprint = world()
    calls = Counter()

    def judge(a, b):
        calls["n"] += 1
        return True
    settings = settings_for(tmp_path, duplicate_detection={"llm_judge": True})
    ctx = AuthoringContext(spec=spec, settings=settings, client=FakeLLMClient({}), bundle=bundle,
                           scope=artifact.scope, metrics=AuthoringMetrics(), judge=judge)
    family = blueprint.families[0]
    sources = authoring._family_sources(ctx, family)
    other = AcceptedQuestion(
        question_id="QZ_B1_F009_primary", family_id="QZ_B1_F009", version="primary", pool="quiz",
        pool_code="QZ", unit="B1", segment=None, objective_id=family.objective_id or "",
        objective="", topic=None, difficulty="easy", stem=BANK[0][0],
        options=[{"label": l, "text": t, "is_correct": l == "A"} for l, t in zip("ABCD", BANK[0][1])],
        correct_label="A", explanation="", source_excerpt="", source_ref="", source_refs=[],
        scope_refs=[], concept_tested="membrane permeability", variant_angle="", tags={},
        attempts=1, repairs=0, path="first_pass", critic={}, checks_passed=[])
    ctx.accepted.append(other)                     # arrived after the evaluation snapshot
    draft = make_draft(0, stem="A sample is cooled and then checked for how easily small "
                               "uncharged molecules move inward. Which result is most likely?",
                       source_ref=next(iter(sources)), concept_tested="membrane permeability")

    assert authoring._commit(ctx, family, 0, draft, None, sources, 1, 0, None, checked=set()) is None
    assert calls["n"] == 1
    accepted = authoring._commit(ctx, family, 0, draft, None, sources, 1, 0, None,
                                 checked={"quiz:QZ_B1_F009_primary"})
    assert accepted is not None and calls["n"] == 1              # already checked: no new call
