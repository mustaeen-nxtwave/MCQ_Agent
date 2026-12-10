"""Phase 5.2: objective capacity, correct-option length repair, difficulty evidence (offline)."""

from __future__ import annotations

import random
import re
from collections import Counter

import pytest

from mcq_agent.authoring import (
    DraftOption,
    QuestionDraft,
    author_blueprint,
    shortening_problem,
)
from mcq_agent.blueprint import Objective, plan, validate_blueprint
from mcq_agent.objectives import (
    analyze_sources,
    estimate_capacity,
    grounded_points,
)
from mcq_agent.sources import load_bundle
from mcq_agent.spec import AssessmentSpec

from tests.fakes import FakeLLMClient
from tests.source_builders import BIOLOGY, biology_spec_data, write_md
from tests.test_authoring import (
    BANK,
    Generator,
    critique,
    make_draft,
    passing_critic,
    settings_for,
    world,  # noqa: F401 — fixture
)
from tests.test_sources_scope import fake_chunk_analyst


# ---------------------------------------------------------------------------
# 1. Objective capacity — analysis
# ---------------------------------------------------------------------------

SOURCE = ("The cell membrane is a phospholipid bilayer that controls what enters and leaves. "
          "Membrane proteins act as channels for ions. Cholesterol keeps the bilayer fluid.")


def test_capacity_points_must_be_grounded_in_the_cited_source():
    kept, dropped = grounded_points(
        ["phospholipid bilayer controls what enters", "channel proteins carry ions",
         "mitochondria produce cellular energy", "quantum tunnelling of electrons"], SOURCE)
    assert kept == ["phospholipid bilayer controls what enters", "channel proteins carry ions"]
    assert len(dropped) == 2


def test_capacity_is_conservative():
    kept, _ = grounded_points(["cholesterol keeps the bilayer fluid",
                               "the bilayer is kept fluid by cholesterol",     # rewording
                               "Cholesterol keeps the bilayer fluid."], SOURCE)
    assert len(kept) == 1                                     # rewordings are one point
    assert estimate_capacity(["a", "b", "c", "d"], "high", ceiling=5) == 4
    assert estimate_capacity(["a", "b", "c", "d"], "low", ceiling=5) == 2      # halved
    assert estimate_capacity(["a", "b", "c", "d", "e", "f", "g"], "high", ceiling=5) == 5
    assert estimate_capacity([], "high", ceiling=5) == 1


def test_analysis_records_grounded_capacity(tmp_path):
    spec = AssessmentSpec.model_validate(biology_spec_data())
    bundle = load_bundle(write_md(BIOLOGY, tmp_path / "bio.md"))
    artifact = analyze_sources(bundle, spec, settings_for(tmp_path),
                               FakeLLMClient({"ChunkAnalysis": fake_chunk_analyst}),
                               tmp_path / "runs.db")
    text = {s.id: s.render().lower() for s in bundle.sections}
    for objective in artifact.objectives:
        cap = objective.capacity
        assert cap is not None and 1 <= cap.max_distinct_assessment_points <= 5
        assert cap.max_distinct_assessment_points <= max(1, len(cap.evidence))
        cited = " ".join(text[r] for r in objective.source_refs)
        for point in cap.evidence:
            assert any(w.lower() in cited for w in point.split())
    assert all(o.capacity is not None for o in artifact.to_blueprint_objectives())


# ---------------------------------------------------------------------------
# 1. Objective capacity — planning
# ---------------------------------------------------------------------------

def capacity_spec(practice_variants: int = 3) -> AssessmentSpec:
    data = biology_spec_data()
    data["metadata_fields"]["version"]["labels"] = ["primary", "v2", "v3"]
    data["question_pools"] = [
        {"tag": "quiz", "code": "QZ", "families": 2, "scope": {"per": "unit"},
         "difficulty": {"easy": 1, "hard": 1}},
        {"tag": "practice", "code": "PR", "families": 2, "variants": practice_variants,
         "scope": {"per": "unit"}, "difficulty": {"easy": 1, "hard": 1}},
    ]
    return AssessmentSpec.model_validate(data)


def objectives(**capacities) -> list[Objective]:
    """Unit B1 objectives O1..On (all levels) + one unbounded B2 objective."""
    out = [Objective(id=oid, unit="B1", text=f"objective {oid}", capacity=cap,
                     difficulty_levels=["easy", "hard"], source_refs=["rm:section-2"])
           for oid, cap in capacities.items()]
    return out + [Objective(id="Z1", unit="B2", text="z", difficulty_levels=["easy", "hard"],
                            source_refs=["rm:section-6"])]


def carried(blueprint, oid: str) -> set[str]:
    return {f.family_id for f in blueprint.families if f.objective_id == oid}


def test_objective_never_exceeds_its_family_capacity():
    blueprint = plan(capacity_spec(), objectives(O1=1, O2=1, O3=2, O4=5))
    assert blueprint.valid, blueprint.issues
    for use in blueprint.capacity:
        assert use.allocated_families <= use.capacity
        assert len(carried(blueprint, use.objective_id)) == use.allocated_families


def test_versions_do_not_consume_family_capacity():
    blueprint = plan(capacity_spec(practice_variants=3), objectives(O1=1, O2=1, O3=1, O4=1))
    assert blueprint.valid, blueprint.issues
    practice = [f for f in blueprint.families if f.pool == "practice" and f.unit == "B1"]
    assert all(len(f.variants) == 3 for f in practice)        # 3 versions on one point
    assert all(len(carried(blueprint, o)) == 1 for o in ("O1", "O2", "O3", "O4"))


def test_capacity_is_enforced_across_pools_and_redistributes():
    unbounded = plan(capacity_spec(), objectives(O1=None, O2=None))
    assert any(len(carried(unbounded, o)) > 1 for o in ("O1", "O2"))   # 4 families, 2 objectives

    bounded = plan(capacity_spec(), objectives(O1=1, O2=None))
    assert len(carried(bounded, "O1")) == 1                    # quiz + practice together
    assert len(carried(bounded, "O2")) == 3                    # took the redistributed slots
    use = next(u for u in bounded.capacity if u.objective_id == "O1")
    assert use.requested_families == len(carried(unbounded, "O1")) and use.allocated_families == 1
    assert bounded.valid


def test_impossible_allocation_is_reported_not_filled():
    blueprint = plan(capacity_spec(), objectives(O1=1, O2=1))  # 4 B1 families, capacity 2
    assert not blueprint.valid
    errors = [i for i in blueprint.issues if i.code == "difficulty_unsupported"]
    assert errors and "objective capacity" in errors[0].message
    assert all(len(carried(blueprint, o)) <= 1 for o in ("O1", "O2"))
    assert sum(f.objective_id is None for f in blueprint.families if f.unit == "B1") == 2


def test_capacity_allocation_is_deterministic_and_order_independent():
    objs = objectives(O1=1, O2=2, O3=1, O4=3)
    first = plan(capacity_spec(), objs)
    shuffled = list(objs)
    random.Random(7).shuffle(shuffled)
    second = plan(capacity_spec(), shuffled)
    key = lambda b: [(f.family_id, f.objective_id) for f in b.families]  # noqa: E731
    assert key(first) == key(second) == key(plan(capacity_spec(), objs))
    assert first.fingerprint == second.fingerprint and first.capacity == second.capacity


def test_capacity_does_not_change_plans_without_capacity():
    objs = objectives(O1=None, O2=None, O3=None)
    assert plan(capacity_spec(), objs).capacity == []


def test_validation_flags_exceeded_capacity():
    objs = objectives(O1=1, O2=None, O3=None)
    blueprint = plan(capacity_spec(), objs)
    forced = blueprint.model_copy(update={"families": [
        f.model_copy(update={"objective_id": "O1"}) if f.unit == "B1" else f
        for f in blueprint.families]})
    codes = {i.code for i in validate_blueprint(forced, capacity_spec(), objs)}
    assert "objective_capacity_exceeded" in codes


# ---------------------------------------------------------------------------
# 2. Correct-option length repair
# ---------------------------------------------------------------------------

LONG = ("Small uncharged molecules still cross the phospholipid bilayer readily, because "
        "chilling the sample does not stop simple diffusion through the membrane lipids at all")
SHORT = "Small uncharged molecules still cross the phospholipid bilayer readily"


def long_draft(prompt: str | None = None, n: int = 0) -> QuestionDraft:
    draft = make_draft(n, prompt)
    options = [DraftOption(label=o.label, text=LONG if o.label == draft.correct_label else o.text,
                           misconception=o.misconception) for o in draft.options]
    return draft.model_copy(update={"options": options})


def shortened(draft: QuestionDraft, text: str = SHORT, **changes) -> QuestionDraft:
    options = [DraftOption(label=o.label, text=text if o.label == draft.correct_label else o.text,
                           misconception=o.misconception) for o in draft.options]
    return draft.model_copy(update={"options": options, **changes})


def test_length_check_flags_the_long_key():
    from tests.test_authoring import _check, SECTION_TEXT
    draft = long_draft().model_copy(update={"source_excerpt": SECTION_TEXT[:60],
                                            "source_ref": "rm:section-2"})
    from mcq_agent.quality import FailureCode
    assert FailureCode.LENGTH_IMBALANCE in _check(draft)


def test_safe_shortening_passes_the_contract():
    draft = long_draft()
    assert shortening_problem(draft, shortened(draft)) is None


@pytest.mark.parametrize("make, reason", [
    (lambda d: shortened(d, LONG), "not shortened"),
    (lambda d: shortened(d, "Small uncharged molecules do not cross the bilayer"), "negation"),
    (lambda d: shortened(d, "About 5 uncharged molecules cross the bilayer"), "value"),
    (lambda d: shortened(d, "Proteins pump glucose molecules across the bilayer"), "new content"),
    (lambda d: shortened(d, stem="Which result is expected?"), "stem"),
    (lambda d: shortened(d, correct_label="B"), "key"),
    (lambda d: shortened(d).model_copy(update={"options": [
        o if o.label == d.correct_label else DraftOption(label=o.label, text=o.text + " overall")
        for o in shortened(d).options]}), "distractor"),
    (lambda d: shortened(d, explanation="Something else."), "explanation"),
])
def test_unsafe_shortening_is_detected(make, reason):
    draft = long_draft()
    assert reason in (shortening_problem(draft, make(draft)) or "")


class LengthWorld:
    """Generator whose first question has a long key; repair responses are scripted."""

    def __init__(self, repair):
        self.gen = Generator(lambda n, d, p: long_draft(p, n) if n == 0 else d)
        self.repair = repair
        self.repair_prompts: list[str] = []

    def __call__(self, prompt: str) -> QuestionDraft:
        if "Shorten the correct option only" in prompt:
            self.repair_prompts.append(prompt)
            original = QuestionDraft.model_validate_json(
                prompt.split("<question>")[1].split("</question>")[0])
            return self.repair(original)
        return self.gen(prompt)


def run_length(world, tmp_path, repair, critic=passing_critic, **settings):
    spec, bundle, artifact, blueprint = world()
    fake = LengthWorld(repair)
    client = FakeLLMClient({"QuestionDraft": fake, "FamilyCritique": critic})
    dataset = author_blueprint(blueprint, spec, settings_for(tmp_path, critic_concurrency=1,
                                                             **settings),
                               client, bundle, artifact.scope, objectives=artifact.objectives)
    return dataset, client, fake


def test_long_key_is_shortened_and_fully_revalidated(world, tmp_path):
    dataset, client, fake = run_length(world, tmp_path, lambda d: shortened(d))
    m = dataset.metrics["length"]

    assert len(fake.repair_prompts) == 1
    prompt = fake.repair_prompts[0]
    assert "Do not change the stem or any distractor" in prompt and "median distractor" in prompt
    assert m["correct_option_repairs"] == 1 and m["correct_option_repairs_successful"] == 1
    assert m["correct_option_repairs_unsafe"] == 0
    first = dataset.questions[0]
    key = next(o["text"] for o in first.options if o["is_correct"])
    assert key == SHORT and first.path == "after_repair" and first.stem == BANK[0][0]
    assert {o["text"] for o in first.options if not o["is_correct"]} == set(BANK[0][1][1:])
    assert client.count("FamilyCritique") == 8                 # the repaired draft was judged


def test_shortening_that_creates_ambiguity_is_rejected_by_the_critic(world, tmp_path):
    def critic(prompt):
        if SHORT in prompt.split("<question_to_review>")[1]:
            return critique(ambiguity="major", rationale="now ambiguous")
        return passing_critic(prompt)
    dataset, client, _ = run_length(world, tmp_path, lambda d: shortened(d), critic=critic)

    assert all(SHORT not in [o["text"] for o in q.options] for q in dataset.questions)
    assert dataset.metrics["length"]["correct_option_repairs_successful"] == 0
    assert dataset.metrics["regenerations"] >= 1 and not dataset.failed_slots


def test_unsafe_shortening_causes_regeneration(world, tmp_path):
    changed = lambda d: shortened(d, "Small uncharged molecules do not cross the bilayer")  # noqa: E731
    dataset, client, fake = run_length(world, tmp_path, changed)
    m = dataset.metrics["length"]

    assert m["correct_option_repairs"] == 1 and m["correct_option_repairs_unsafe"] == 1
    assert m["regenerations_due_to_length"] == 1 and dataset.metrics["regenerations"] == 1
    assert not dataset.failed_slots
    assert all(LONG not in [o["text"] for o in q.options] for q in dataset.questions)


def test_shortening_that_stays_too_long_is_regenerated(world, tmp_path):
    barely = LONG.rsplit(" ", 1)[0]                           # one word shorter: still long
    dataset, *_ = run_length(world, tmp_path, lambda d: shortened(d, barely))
    assert dataset.metrics["length"]["correct_option_repairs"] == 1
    assert dataset.metrics["length"]["regenerations_due_to_length"] == 1
    assert dataset.metrics["deterministic_failures_by_code"]["length_imbalance"] == 2


def test_general_repair_never_pads_distractors_for_length(world, tmp_path):
    prompts = []
    gen = Generator(lambda n, d, p: long_draft(p, n) if n == 0 else d)

    def drafts(prompt):
        if "targeted repair" in prompt:
            prompts.append(prompt)
            return QuestionDraft.model_validate_json(
                prompt.split("<question>")[1].split("</question>")[0])
        return gen(prompt)
    seen = Counter()

    def critic(prompt):
        seen["n"] += 1
        return critique(distractor_quality="weak") if seen["n"] == 1 else passing_critic(prompt)
    spec, bundle, artifact, blueprint = world()
    # weak distractor + long key together → general repair, without any length instruction
    client = FakeLLMClient({"QuestionDraft": drafts, "FamilyCritique": critic})
    author_blueprint(blueprint, spec, settings_for(tmp_path, critic_concurrency=1), client,
                     bundle, artifact.scope)
    for prompt in prompts:
        repairs = prompt.split("<repairs>")[1].split("</repairs>")[0]
        assert "distractors' wording" not in repairs and "median distractor" not in repairs


# ---------------------------------------------------------------------------
# 3. Difficulty evidence in the Generator contract
# ---------------------------------------------------------------------------

def with_unique_evidence(artifact):
    return [o.model_copy(update={"difficulty_evidence": {
        lvl: f"EVIDENCE-{o.objective_id}-{lvl}: combine two taught conditions"
        for lvl in o.difficulty_levels}}) for o in artifact.objectives]


def run_evidence(world, tmp_path, critic=passing_critic, generator=None, objectives="unique",
                 **settings):
    spec, bundle, artifact, blueprint = world()
    objs = with_unique_evidence(artifact) if objectives == "unique" else objectives
    gen = generator or Generator()
    client = FakeLLMClient({"QuestionDraft": gen, "FamilyCritique": critic})
    dataset = author_blueprint(blueprint, spec, settings_for(tmp_path, critic_concurrency=1,
                                                             **settings),
                               client, bundle, artifact.scope, objectives=objs)
    return dataset, gen, blueprint


def _contract(prompt: str) -> str:
    return prompt.rsplit("<assessment_contract>", 1)[1].split("</assessment_contract>")[0]


def test_generator_contract_carries_only_the_relevant_evidence(world, tmp_path):
    dataset, gen, blueprint = run_evidence(world, tmp_path)

    for prompt in gen.prompts:
        contract = _contract(prompt)
        oid = re.search(r"Learning objective \((.+?)\)", contract).group(1)
        level = re.search(r"Target difficulty: (\w+)", contract).group(1)
        assert f"EVIDENCE-{oid}-{level}:" in contract
        assert len(re.findall(r"EVIDENCE-", prompt)) == 1        # nothing else is passed
        assert "guidance, not a question template" in contract
        assert "Do not artificially increase difficulty" in contract
        assert "always" not in contract.lower()
    assert dataset.metrics["difficulty"]["families_with_difficulty_evidence"] == 8
    assert all(q.difficulty_evidence and q.difficulty_evidence.startswith("EVIDENCE-")
               for q in dataset.questions)


def test_difficulty_must_come_from_reasoning(world, tmp_path):
    _dataset, gen, _ = run_evidence(world, tmp_path)
    rules = gen.prompts[0].split("<difficulty_levels>")[1].split("</difficulty_levels>")[0]
    assert "must come from the reasoning" in rules and "obscurity" in rules


def test_without_evidence_the_contract_says_so(world, tmp_path):
    _dataset, gen, _ = run_evidence(world, tmp_path, objectives=None)
    assert all("none recorded" in _contract(p) for p in gen.prompts)


def test_critic_still_rejects_an_easy_hard_question_and_regeneration_keeps_evidence(world, tmp_path):
    seen = Counter()

    def critic(prompt):
        hard = "Target difficulty: hard" in prompt
        if hard and seen["hard"] < 2:
            seen["hard"] += 1
            return critique(difficulty_valid=False, assessed_difficulty="easy",
                            independent_answer=re.search(
                                r"^Key: ([A-H])$", prompt.split("<question_to_review>")[1],
                                re.M).group(1))
        return passing_critic(prompt)
    dataset, gen, blueprint = run_evidence(world, tmp_path, critic=critic)

    d = dataset.metrics["difficulty"]
    assert d["difficulty_mismatches"] == 2 and d["regenerations_due_to_difficulty"] == 2
    retries = [p for p in gen.prompts if "REJECTED" in p and "Target difficulty: hard" in p]
    assert retries and all("EVIDENCE-" in _contract(p) for p in retries)
    hard_families = {f.family_id for f in blueprint.families if f.difficulty == "hard"}
    assert all(q.difficulty == "hard" for q in dataset.questions if q.family_id in hard_families)
    assert d["accepted_by_difficulty"] == {"easy": 4, "hard": 4}


def test_non_iot_generation_still_works_end_to_end(world, tmp_path):
    dataset, gen, _ = run_evidence(world, tmp_path)
    assert len(dataset.questions) == 8 and not dataset.failed_slots
    assert not any(re.search(r"\biot\b|sensor|arduino", p, re.I) for p in gen.prompts)


def test_review_sheet_keeps_evidence_validation_and_failures(world, tmp_path):
    from mcq_agent.authoring import review_artifact
    dataset, _gen, _ = run_evidence(world, tmp_path)
    sheet = review_artifact(dataset)
    item = sheet["items"][0]
    assert item["difficulty_evidence"].startswith("EVIDENCE-") and item["validation"]
    assert "critic" in item and "rejected_attempts" in item and "failed_slots" in sheet
    assert all(v is None for k, v in item["review"].items() if k not in ("defects", "notes"))
