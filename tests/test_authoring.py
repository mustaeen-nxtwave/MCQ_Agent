"""Phase 5: blueprint-driven authoring, quality evaluation and repair (offline)."""

from __future__ import annotations

import copy
import itertools
import json
import re
from collections import Counter

import pytest
import yaml
from typer.testing import CliRunner

from mcq_agent import authoring
from mcq_agent.authoring import (
    DraftOption,
    QuestionDraft,
    author_blueprint,
    check_arithmetic,
    check_draft,
    check_variant,
    review_artifact,
    score_review,
    select_families,
)
from mcq_agent.blueprint import plan
from mcq_agent.objectives import analyze_sources
from mcq_agent.quality import (
    REGENERATE,
    REPAIRABLE,
    FailureCode,
    FamilyCritique,
    decide_critique,
    route,
)
from mcq_agent.sources import load_bundle
from mcq_agent.spec import AssessmentSpec

from tests.fakes import FakeLLMClient, make_settings
from tests.source_builders import BIOLOGY, BIOLOGY_SLIDES, biology_spec_data, write_md, write_pptx
from tests.test_sources_scope import fake_chunk_analyst

# Distinct, well-formed question contents; each generation takes the next one.
BANK = [
    ("A sample is chilled and then tested for how freely small uncharged molecules pass "
     "inward. Which result is most likely?",
     ["Small uncharged molecules still cross the bilayer readily",
      "Only charged ions cross, carried without any protein help",
      "Nothing crosses because chilling seals every membrane pore",
      "Large proteins diffuse inward faster than small molecules"]),
    ("A researcher blocks every channel protein in a membrane. Which substance is "
     "affected the most?",
     ["Ions that normally move through dedicated channel proteins",
      "Small uncharged gases that diffuse straight through lipids",
      "Water molecules held permanently inside the cytoplasm only",
      "Cholesterol molecules that are anchored inside the bilayer"]),
    ("A gene must be expressed as a protein. Which step happens before the message "
     "leaves the nucleus?",
     ["The gene is transcribed into a messenger RNA copy",
      "Ribosomes inside the nucleus assemble the final protein",
      "Chromatin is exported intact through a nuclear pore",
      "The membrane bilayer copies the gene into new lipid"]),
    ("A leaf is kept in the dark but supplied with carbon dioxide. Why does sugar "
     "production soon stop?",
     ["No ATP and NADPH arrive from the light reactions",
      "Carbon dioxide cannot enter leaves kept in darkness",
      "Rubisco is destroyed whenever the light is removed",
      "Oxygen builds up and splits the stored sugar again"]),
    ("A mutation disables the enzyme that fixes carbon dioxide in the stroma. Which "
     "process fails directly?",
     ["Carbon fixation during the Calvin cycle reactions",
      "Splitting of water during the light reactions",
      "Capture of light by pigments in the thylakoids",
      "Release of oxygen gas from the thylakoid membrane"]),
    ("Water molecules in a chloroplast are split while light is absorbed. Which "
     "product leaves the cell as a gas?",
     ["Oxygen released by the splitting of water",
      "Carbon dioxide made by the Calvin cycle",
      "NADPH released by the thylakoid membrane",
      "Glucose vapour released by the stroma"]),
    ("A cell receives a signal that requires new proteins. Where does the messenger "
     "RNA go after transcription?",
     ["Out through a nuclear pore into the cytoplasm",
      "Into the bilayer where it becomes a channel",
      "Back into chromatin to be stored as a gene",
      "Into the thylakoid where light splits it"]),
    ("Membrane fluidity is measured in a cold environment. Which component keeps "
     "the bilayer from becoming rigid?",
     ["Cholesterol held within the phospholipid bilayer",
      "Messenger RNA attached to the outer membrane",
      "Rubisco enzymes embedded in the cell membrane",
      "Chromatin fibres stretched across the membrane"]),
]


def _sections(prompt: str) -> list[tuple[str, str]]:
    body = prompt.split("<source_material>")[1].split("</source_material>")[0]
    found = re.findall(r"^\[((?:rm:section|ppt:slide)-\d+)\] .+\n([^\[`].+)$", body, re.MULTILINE)
    return found


def make_draft(index: int, prompt: str | None = None, correct_label: str = "A", **overrides
               ) -> QuestionDraft:
    stem, texts = BANK[index % len(BANK)]
    ref, text = _sections(prompt)[0] if prompt else ("rm:section-2", "")
    values = dict(
        stem=stem,
        solution=f"From the source: {texts[0].lower()}.", result=texts[0],
        options=[DraftOption(label=l, text=t, misconception="correct" if i == 0 else "m")
                 for i, (l, t) in enumerate(zip("ABCD", texts))],
        correct_label=correct_label, explanation=f"The source states that {texts[0].lower()}.",
        source_excerpt=text[:80], source_ref=ref, concept_tested=f"concept {index}",
        variant_angle="primary")
    values.update(overrides)
    return QuestionDraft(**values)


class Generator:
    """Fake Generator: the next BANK entry per call, grounded in the prompt's first section."""

    def __init__(self, mutate=None) -> None:
        self.counter = itertools.count()
        self.mutate = mutate
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> QuestionDraft:
        self.prompts.append(prompt)
        n = next(self.counter)
        draft = make_draft(n, prompt)
        return self.mutate(n, draft, prompt) if self.mutate else draft


def critique(**fields) -> FamilyCritique:
    values = dict(independent_answer="", correctness="correct", source_supported=True,
                  answer_fully_supported=True, defensible_answer_count=1, ambiguity="none",
                  distractor_quality="good", assessed_difficulty="easy", difficulty_valid=True,
                  explanation_valid=True, variant_valid=None, course_memory=False,
                  numerical_or_code_valid="not_applicable", objective_assessed=True,
                  key_uniquely_determined=True, failure_codes=[], rationale="ok", passes=True)
    values.update(fields)
    return FamilyCritique(**values)


def passing_critic(prompt: str) -> FamilyCritique:
    variant = "<earlier_versions>" in prompt
    question = prompt.split("<question_to_review>")[1]
    key = re.search(r"^Key: ([A-H])$", question, re.MULTILINE).group(1)
    return critique(independent_answer=key, variant_valid=True if variant else None)


def bio_spec(variants: int = 1, **pool) -> AssessmentSpec:
    data = biology_spec_data()
    if variants > 1:
        data["metadata_fields"]["version"]["labels"] = ["primary", "v2", "v3"][:variants]
        data["question_pools"][0].update(variants=variants, questions=2 * variants,
                                         difficulty={"easy": 1, "hard": 1})
    data["question_pools"][0].update(pool)
    return AssessmentSpec.model_validate(data)


def two_pool_spec(**dedup) -> AssessmentSpec:
    data = biology_spec_data()
    second = copy.deepcopy(data["question_pools"][0]) | {"tag": "practice", "code": "PR"}
    if dedup:
        second["dedup"] = dedup
        data["question_pools"][0]["dedup"] = dedup
    data["question_pools"].append(second)
    return AssessmentSpec.model_validate(data)


@pytest.fixture
def world(tmp_path):
    """Biology (non-IoT) sources analysed and planned — the inputs Phase 5 consumes."""

    def build(spec: AssessmentSpec | None = None, ppt: bool = False):
        spec = spec or bio_spec()
        md = write_md(BIOLOGY, tmp_path / "bio.md")
        deck = write_pptx(BIOLOGY_SLIDES, tmp_path / "bio.pptx") if ppt else None
        bundle = load_bundle(md, deck)
        settings = settings_for(tmp_path)
        artifact = analyze_sources(bundle, spec, settings,
                                   FakeLLMClient({"ChunkAnalysis": fake_chunk_analyst}),
                                   tmp_path / "runs.db")
        blueprint = plan(spec, artifact.to_blueprint_objectives(), artifact.scope)
        assert blueprint.valid, blueprint.issues
        return spec, bundle, artifact, blueprint

    return build


def settings_for(tmp_path, **overrides):
    values = dict(duplicate_detection={"llm_judge": False}, generation_max_attempts=3,
                  generation_max_repairs=1, critic_max_retries=1)
    values.update(overrides)
    return make_settings(tmp_path, **values)


def run(world, tmp_path, generator=None, critic=passing_critic, spec=None, ppt=False,
        families=None, extra=None, **settings):
    spec, bundle, artifact, blueprint = world(spec, ppt)
    generator = generator or Generator()
    client = FakeLLMClient({"QuestionDraft": generator, "FamilyCritique": critic, **(extra or {})})
    dataset = author_blueprint(blueprint, spec, settings_for(tmp_path, **settings), client,
                               bundle, artifact.scope,
                               families=families(blueprint) if families else None)
    return dataset, client, blueprint, generator


# ---------------------------------------------------------------------------
# Contract, scope and provenance
# ---------------------------------------------------------------------------

def test_non_iot_subject_is_authored_end_to_end(world, tmp_path):
    dataset, client, blueprint, gen = run(world, tmp_path)

    assert dataset.metrics["slots_requested"] == len(blueprint.families) == 8
    assert len(dataset.questions) == 8 and not dataset.failed_slots
    assert dataset.subject == "Biology_101" and dataset.source_mode == "rm_only"
    assert not any(re.search(r"\biot\b|sensor|arduino", p, re.I) for p in gen.prompts)


def test_blueprint_fields_are_authoritative(world, tmp_path):
    dataset, _client, blueprint, _gen = run(world, tmp_path)

    assert not {"difficulty", "pool", "unit", "objective"} & set(QuestionDraft.model_fields)
    for q in dataset.questions:
        family = blueprint.family(q.family_id)
        assert (q.difficulty, q.pool, q.unit, q.objective_id, q.source_refs) == (
            family.difficulty, family.pool, family.unit, family.objective_id, family.source_refs)
        assert q.question_id == family.variants[0].question_id
        assert q.tags["difficulty"] == family.difficulty and q.tags["version"] == "primary"


def test_contract_is_rendered_into_the_generator_prompt(world, tmp_path):
    _dataset, _client, blueprint, gen = run(world, tmp_path, critic_concurrency=1)
    family = blueprint.families[0]
    prompt = gen.prompts[0]

    assert f"Learning objective ({family.objective_id}): {family.objective}" in prompt
    assert f"Target difficulty: {family.difficulty} — " in prompt
    assert "{" not in prompt.split("<writing_rules>")[1]          # no unfilled placeholder


def test_only_the_familys_in_scope_sections_are_sent(world, tmp_path):
    dataset, client, blueprint, gen = run(world, tmp_path, critic_concurrency=1)
    excluded = next(s.id for s in world()[1].sections if s.heading_path[-1] == "References")

    for prompt in gen.prompts:
        ids = [i for i, _t in _sections(prompt)]
        assert excluded not in ids
        family = next(f for f in blueprint.families if f"({f.objective_id})" in prompt)
        assert set(ids) <= set(family.source_refs + family.scope_refs)
    for q in dataset.questions:
        assert q.source_ref in q.source_refs and q.source_excerpt


def test_ppt_scope_refs_are_available_with_rm_depth(world, tmp_path):
    dataset, _client, _bp, gen = run(world, tmp_path, ppt=True)

    assert dataset.source_mode == "rm_with_ppt" and len(dataset.source_files) == 2
    assert any("[ppt:slide-" in p for p in gen.prompts)
    assert all(q.scope_refs for q in dataset.questions)


def test_source_files_are_verified_before_authoring(world, tmp_path):
    _spec, bundle, artifact, _bp = world()
    assert authoring.load_bundle_for(artifact.files).reading_material.sha256 == \
        bundle.reading_material.sha256
    (tmp_path / "bio.md").write_text("# Changed\n\nNew text.", encoding="utf-8")
    with pytest.raises(ValueError, match="changed since it was analysed"):
        authoring.load_bundle_for(artifact.files)


def test_family_without_objective_fails_its_slots_only(world, tmp_path):
    def families(bp):
        broken = bp.families[0].model_copy(update={"objective_id": None})
        return [broken] + bp.families[1:]
    dataset, *_ = run(world, tmp_path, families=families)

    assert len(dataset.failed_slots) == 1 and "no learning objective" in dataset.failed_slots[0].reason
    assert len(dataset.questions) == 7


# ---------------------------------------------------------------------------
# Deterministic checks
# ---------------------------------------------------------------------------

SECTION_TEXT = "The cell membrane is a phospholipid bilayer that controls what enters and leaves."


def _check(draft, **kw):
    from mcq_agent.sources import SourceSection
    section = SourceSection(id="rm:section-2", source_type="reading_material", file="x.md",
                            heading_path=["Cell", "Membrane"], level=2, title="Membrane",
                            order=2, text=SECTION_TEXT, locator="l")
    return {code for code, _m in check_draft(
        draft, num_options=4, sources={"rm:section-2": section}, grounding_threshold=0.65,
        memory_patterns=[re.compile(p, re.I) for p in authoring.COURSE_MEMORY_PATTERNS]
        + kw.get("extra", []))}


def good(**overrides):
    return make_draft(0, source_excerpt=SECTION_TEXT[:60], source_ref="rm:section-2", **overrides)


def test_a_good_draft_passes_every_deterministic_check():
    assert _check(good()) == set()


@pytest.mark.parametrize("mutation, code", [
    (lambda d: d.options.pop(), FailureCode.STRUCTURE),
    (lambda d: setattr(d, "correct_label", "E"), FailureCode.STRUCTURE),
    (lambda d: setattr(d.options[2], "text", d.options[0].text), FailureCode.DUPLICATE_OPTION),
    (lambda d: setattr(d.options[3], "text", "Both A and B describe what happens here"),
     FailureCode.BANNED_PATTERN),
    (lambda d: setattr(d.options[3], "text", "All of the above"), FailureCode.BANNED_PATTERN),
    (lambda d: setattr(d, "stem", "In class we did a membrane activity. Which result is "
                                  "most likely?"), FailureCode.COURSE_MEMORY),
    (lambda d: setattr(d, "stem", "As shown on slide 4, which result is most likely here?"),
     FailureCode.COURSE_MEMORY),
    (lambda d: setattr(d, "stem", "Membranes"), FailureCode.FLAWED_STEM),
    (lambda d: setattr(d, "source_ref", "rm:section-9"), FailureCode.SOURCE_EXCERPT),
    (lambda d: setattr(d, "source_excerpt", "Mitochondria produce most of the cell's ATP."),
     FailureCode.SOURCE_EXCERPT),
    (lambda d: setattr(d, "explanation", "Power is 12 x 3 = 40 watts, so A is right."),
     FailureCode.INCORRECT_CALCULATION),
    (lambda d: setattr(d.options[1], "text", "Ions"), FailureCode.WEAK_DISTRACTOR),
])
def test_deterministic_checks_catch_defects(mutation, code):
    draft = good()
    mutation(draft)
    assert code in _check(draft)


def test_spec_course_memory_patterns_are_applied():
    draft = good(stem="Using the Tinkercad circuit, which result is most likely here?")
    assert FailureCode.COURSE_MEMORY not in _check(draft)
    assert FailureCode.COURSE_MEMORY in _check(draft, extra=[re.compile(r"tinkercad", re.I)])


def test_invalid_course_memory_pattern_is_rejected():
    data = biology_spec_data() | {"course_memory_patterns": ["(unclosed"]}
    with pytest.raises(Exception):
        AssessmentSpec.model_validate(data)


@pytest.mark.parametrize("text, wrong", [
    ("5 V x 2 A = 10 W", False), ("12 x 3 = 40", True), ("1000 / 4 = 250", False),
    ("3.3 / 1000 = 3.3 mA", False), ("2.5 * 4 = 10.0", False), ("7 + 5 = 13", True),
    ("100 ÷ 3 ≈ 33.3", False), ("no numbers here", False),
])
def test_arithmetic_check(text, wrong):
    assert bool(check_arithmetic(text)) is wrong


# ---------------------------------------------------------------------------
# Variants
# ---------------------------------------------------------------------------

def test_variant_checks():
    base = make_draft(0)
    reordered = make_draft(0, options=list(reversed(base.options)), correct_label="D")
    reworded = make_draft(0, stem=base.stem.replace("most likely", "most probable"))
    different = make_draft(3)

    assert check_variant(base.model_copy(update={"stem": "A sample is chilled for 5 hours and "
                                                         "then tested. Which result?"}),
                         [base.model_copy(update={"stem": "A sample is chilled for 9 hours and "
                                                          "then tested. Which result?"})])
    assert check_variant(reordered, [base]) and check_variant(reworded, [base])
    assert not check_variant(different, [base])


def test_versions_are_sequential_and_anchor_on_earlier_ones(world, tmp_path):
    dataset, client, blueprint, gen = run(world, tmp_path, spec=bio_spec(variants=2),
                                          critic_concurrency=1)

    assert len(dataset.questions) == 8 and not dataset.failed_slots
    v2_prompts = [p for p in gen.prompts if "Version: v2" in p]
    assert v2_prompts and all("<earlier_versions>" in p for p in v2_prompts)
    for q in dataset.questions:
        assert q.version in ("primary", "v2") and q.tags["version"] == q.version
    by_family = Counter(q.family_id for q in dataset.questions)
    assert set(by_family.values()) == {2}


def test_variant_that_only_changes_numbers_is_regenerated(world, tmp_path):
    def mutate(n, draft, prompt):
        if "Version: v2" in prompt and "<do_not_repeat>" not in prompt:
            earlier = prompt.split("<earlier_versions>")[1]
            stem = re.search(r"Stem: (.+)", earlier).group(1)
            return draft.model_copy(update={"stem": stem, "options": [
                DraftOption(label=o.label, text=o.text) for o in make_draft(
                    BANK.index(next(b for b in BANK if b[0] == stem)), prompt).options]})
        return draft
    dataset, client, _bp, _gen = run(world, tmp_path, generator=Generator(mutate),
                                     spec=bio_spec(variants=2), critic_concurrency=1)

    assert dataset.metrics["deterministic_failures_by_code"].get("variant_too_similar", 0) >= 1
    assert dataset.metrics["regenerations"] >= 1 and not dataset.failed_slots


def test_critic_rejects_an_invalid_variant(world, tmp_path):
    def critic(prompt):
        result = passing_critic(prompt)
        return result.model_copy(update={"variant_valid": False}) if "<earlier_versions>" in prompt \
            else result
    dataset, *_ = run(world, tmp_path, critic=critic, spec=bio_spec(variants=2),
                      generation_max_attempts=2, duplicate_detection={"enabled": False})

    assert all(q.version == "primary" for q in dataset.questions)
    assert {f.version for f in dataset.failed_slots} == {"v2"}
    assert all("variant_too_similar" in f.last_failure_codes for f in dataset.failed_slots)


# ---------------------------------------------------------------------------
# Critic contract and routing
# ---------------------------------------------------------------------------

def test_failure_routing_table():
    assert route(set()) == "accept"
    assert route({FailureCode.WEAK_DISTRACTOR}) == "repair"
    assert route({FailureCode.WEAK_DISTRACTOR, FailureCode.WRONG_KEY}) == "regenerate"
    for code in (FailureCode.WRONG_KEY, FailureCode.MULTIPLE_DEFENSIBLE, FailureCode.AMBIGUOUS,
                 FailureCode.UNSUPPORTED_ANSWER, FailureCode.OUT_OF_SCOPE,
                 FailureCode.INCORRECT_CALCULATION, FailureCode.WRONG_DIFFICULTY,
                 FailureCode.COURSE_MEMORY, FailureCode.VARIANT_TOO_SIMILAR,
                 FailureCode.DUPLICATE_QUESTION):
        assert code in REGENERATE and route({code}) == "regenerate"
    assert REPAIRABLE.isdisjoint(REGENERATE) and REPAIRABLE | REGENERATE == set(FailureCode)


@pytest.mark.parametrize("fields, code", [
    ({"correctness": "incorrect"}, FailureCode.WRONG_KEY),
    ({"independent_answer": "C"}, FailureCode.WRONG_KEY),
    ({"defensible_answer_count": 2}, FailureCode.MULTIPLE_DEFENSIBLE),
    ({"distractor_quality": "broken"}, FailureCode.MULTIPLE_DEFENSIBLE),
    ({"answer_fully_supported": False}, FailureCode.UNSUPPORTED_ANSWER),
    ({"source_supported": False}, FailureCode.OUT_OF_SCOPE),
    ({"ambiguity": "major"}, FailureCode.AMBIGUOUS),
    ({"ambiguity": "minor"}, FailureCode.MINOR_PHRASING),
    ({"distractor_quality": "weak"}, FailureCode.WEAK_DISTRACTOR),
    ({"difficulty_valid": False}, FailureCode.WRONG_DIFFICULTY),
    ({"course_memory": True}, FailureCode.COURSE_MEMORY),
    ({"numerical_or_code_valid": "invalid"}, FailureCode.INCORRECT_CALCULATION),
    ({"objective_assessed": False}, FailureCode.WRONG_OBJECTIVE),
    ({"explanation_valid": False}, FailureCode.EXPLANATION_WORDING),
])
def test_every_critic_field_is_enforced_even_when_pass_is_true(fields, code):
    assert code in decide_critique(critique(passes=True, **fields), "A", is_variant=False)


def test_critic_fail_without_reasons_is_not_patched():
    assert decide_critique(critique(passes=False), "A", False) == {FailureCode.FLAWED_STEM}
    assert decide_critique(critique(passes=True), "A", False) == set()
    assert FailureCode.VARIANT_TOO_SIMILAR in decide_critique(critique(), "A", is_variant=True)


def test_critic_json_alias_pass_is_accepted():
    data = critique().model_dump(by_alias=True)
    assert "pass" in data and FamilyCritique.model_validate(data).passes is True


def test_regenerate_failures_never_call_repair(world, tmp_path):
    seen = Counter()

    def critic(prompt):
        seen["n"] += 1
        return critique(correctness="incorrect") if seen["n"] == 1 else passing_critic(prompt)
    dataset, client, *_ = run(world, tmp_path, critic=critic, critic_concurrency=1)

    assert client.count("QuestionDraft") == 9          # 8 slots + 1 regeneration, no repair
    assert dataset.metrics["regenerations"] == 1 and dataset.metrics["repairs"] == 0
    assert dataset.metrics["accepted_after_regeneration"] == 1


def test_repairable_failure_is_repaired_and_fully_rechecked(world, tmp_path):
    calls = Counter()

    def critic(prompt):
        calls["critic"] += 1
        if calls["critic"] == 1:
            return critique(distractor_quality="weak", independent_answer="")
        return passing_critic(prompt)

    gen = Generator()

    def draft_or_repair(prompt):
        if "targeted repair" in prompt:
            calls["repair"] += 1
            original = QuestionDraft.model_validate_json(
                prompt.split("<question>")[1].split("</question>")[0])
            options = [o if o.label == original.correct_label else
                       DraftOption(label=o.label, text=o.text + " overall") for o in original.options]
            return original.model_copy(update={"options": options})
        return gen(prompt)
    dataset, client, *_ = run(world, tmp_path, generator=draft_or_repair, critic=critic,
                              critic_concurrency=1)

    assert calls["repair"] == 1 and dataset.metrics["repairs"] == 1
    assert dataset.metrics["accepted_after_repair"] == 1 and not dataset.failed_slots
    assert calls["critic"] == 9                         # repaired question re-judged
    repaired = next(q for q in dataset.questions if q.path == "after_repair")
    assert repaired.repairs == 1 and any(o["text"].endswith("overall") for o in repaired.options)


def test_repair_that_changes_the_stem_is_discarded(world, tmp_path):
    calls = Counter()

    def critic(prompt):
        calls["critic"] += 1
        return critique(distractor_quality="weak") if calls["critic"] == 1 else passing_critic(prompt)
    gen = Generator()

    def draft_or_repair(prompt):
        if "targeted repair" in prompt:
            original = QuestionDraft.model_validate_json(
                prompt.split("<question>")[1].split("</question>")[0])
            return original.model_copy(update={"stem": "Which entirely new question is this?"})
        return gen(prompt)
    dataset, *_ = run(world, tmp_path, generator=draft_or_repair, critic=critic,
                      critic_concurrency=1)

    assert dataset.metrics["repairs"] == 1 and dataset.metrics["regenerations"] == 1
    assert not any(q.stem == "Which entirely new question is this?" for q in dataset.questions)


def test_rejected_attempts_are_fed_to_the_next_generation(world, tmp_path):
    seen = Counter()

    def critic(prompt):
        seen["n"] += 1
        return critique(defensible_answer_count=2, rationale="B is also defensible.") \
            if seen["n"] == 1 else passing_critic(prompt)
    dataset, client, _bp, gen = run(world, tmp_path, critic=critic, critic_concurrency=1)
    retry = next(p for p in gen.prompts if "<do_not_repeat>" in p and "REJECTED" in p)

    assert BANK[0][0][:60] in retry and "B is also defensible" in retry


# ---------------------------------------------------------------------------
# Budgets and failure isolation
# ---------------------------------------------------------------------------

def test_exhausted_budget_reports_failed_slot_without_substitution(world, tmp_path):
    def critic(prompt):
        if "Which step happens before" in prompt or "dark but supplied" in prompt:
            return critique(answer_fully_supported=False)
        return passing_critic(prompt)

    def mutate(n, draft, prompt):                     # family 1 always gets the same bad content
        return make_draft(2, prompt) if "Version: primary" in prompt and \
            prompt.count("REJECTED") >= 0 and _family_index(prompt) == 1 else draft
    dataset, client, blueprint, gen = run(world, tmp_path, generator=Generator(mutate),
                                          critic=critic, generation_max_attempts=2,
                                          critic_concurrency=1)

    failed = [f for f in dataset.failed_slots if f.family_id == blueprint.families[1].family_id]
    assert len(failed) == 1 and "budget exhausted" in failed[0].reason
    assert failed[0].last_failure_codes == ["unsupported_answer"] and failed[0].attempts == 2
    assert len(failed[0].rejected_attempts) == 2
    assert "Which step happens before" in failed[0].rejected_attempts[0]
    assert blueprint.families[1].family_id not in {q.family_id for q in dataset.questions}
    assert dataset.metrics["failed_slots"] == len(dataset.failed_slots)
    assert dataset.metrics["accepted"] + len(dataset.failed_slots) == 8


_FAMILY_OBJECTIVES: dict[str, int] = {}


def _family_index(prompt: str) -> int:
    objective = re.search(r"Learning objective \((.+?)\)", prompt).group(1)
    return _FAMILY_OBJECTIVES.setdefault(objective, len(_FAMILY_OBJECTIVES))


def test_critic_outage_fails_only_that_slot(world, tmp_path):
    calls = Counter()

    def critic(prompt):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise TimeoutError("critic timed out")
        return passing_critic(prompt)
    dataset, client, *_ = run(world, tmp_path, critic=critic, critic_concurrency=1,
                              critic_max_retries=1)

    assert len(dataset.failed_slots) == 1
    assert "critic unavailable after 2 attempt(s)" in dataset.failed_slots[0].reason
    assert len(dataset.questions) == 7 and dataset.metrics["api_errors"] == 2
    assert dataset.metrics["failed_slots"] == len(dataset.failed_slots) == 1   # counted too


def test_generation_errors_are_retried_within_budget(world, tmp_path):
    gen = Generator()
    calls = Counter()

    def flaky(prompt):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("malformed tool output")
        return gen(prompt)
    dataset, *_ = run(world, tmp_path, generator=flaky, critic_concurrency=1)

    assert not dataset.failed_slots and dataset.metrics["api_errors"] == 1


def test_unexpected_exception_is_isolated_to_its_family(world, tmp_path, monkeypatch):
    original = authoring.author_version

    def boom(ctx, family, index, sources, earlier):
        if family.index == 1 and family.pool == "quiz" and family.unit == "B1":
            raise KeyError("bug")
        return original(ctx, family, index, sources, earlier)
    monkeypatch.setattr(authoring, "author_version", boom)
    dataset, *_ = run(world, tmp_path)

    assert len(dataset.failed_slots) == 1 and "unexpected error: KeyError" in \
        dataset.failed_slots[0].reason
    assert len(dataset.questions) == 7


# ---------------------------------------------------------------------------
# Duplicates and dedup policy
# ---------------------------------------------------------------------------

def _same_content(n, draft, prompt):
    """Every family first offers BANK[0]; a retry offers that family's own entry."""
    index = _family_index_in_pool(prompt)
    return make_draft(index if "REJECTED" in prompt else 0, prompt)


def test_duplicate_across_families_is_regenerated(world, tmp_path):
    _POOL_SEEN.clear()
    dataset, client, *_ = run(world, tmp_path, generator=Generator(_same_content),
                              critic_concurrency=1)

    stems = [q.stem for q in dataset.questions]
    assert len(stems) == len(set(stems)) == 8
    assert dataset.metrics["deterministic_failures_by_code"]["duplicate_question"] >= 1


def test_dedup_policy_allows_repeats_across_pools_when_configured(world, tmp_path):
    _POOL_SEEN.clear()
    spec = two_pool_spec(within_pool=True, against_pools="none")
    gen = Generator(lambda n, d, p: make_draft(_family_index_in_pool(p), p))
    dataset, *_ = run(world, tmp_path, generator=gen, spec=spec, critic_concurrency=1)

    by_pool = {pool: {q.stem for q in dataset.questions if q.pool == pool}
               for pool in ("quiz", "practice")}
    assert by_pool["quiz"] & by_pool["practice"]          # same item allowed in both pools
    assert len(dataset.questions) == 16


_POOL_SEEN: dict[tuple[str, str], int] = {}


def _family_index_in_pool(prompt: str) -> int:
    """0, 1, 2 … per family (pool × objective × difficulty) in order of first sight."""
    pool = re.search(r"Pool: (\w+)", prompt).group(1)
    objective = re.search(r"Learning objective \((.+?)\)", prompt).group(1)
    difficulty = re.search(r"Target difficulty: (\w+)", prompt).group(1)
    key = (pool, objective, difficulty)
    if key not in _POOL_SEEN:
        _POOL_SEEN[key] = sum(1 for k in _POOL_SEEN if k[0] == pool)
    return _POOL_SEEN[key]


def test_dedup_against_all_pools_blocks_cross_pool_repeats(world, tmp_path):
    _POOL_SEEN.clear()
    spec = two_pool_spec()
    gen = Generator(lambda n, d, p: make_draft(_family_index_in_pool(p), p)
                    if "REJECTED" not in p else d)
    dataset, *_ = run(world, tmp_path, generator=gen, spec=spec, critic_concurrency=1)

    stems = [q.stem for q in dataset.questions]
    assert len(stems) == len(set(stems))
    assert dataset.metrics["deterministic_failures_by_code"].get("duplicate_question", 0) >= 1


def test_llm_judge_is_used_only_for_look_alike_pairs(world, tmp_path):
    from mcq_agent.authoring import AssessmentPointVerdict
    verdicts = []

    def judge(prompt):
        verdicts.append(prompt)
        return AssessmentPointVerdict(same_assessment_point=False, reason="different")
    dataset, client, *_ = run(world, tmp_path, extra={"AssessmentPointVerdict": judge},
                              duplicate_detection={"llm_judge": True})

    assert len(dataset.questions) == 8
    assert client.count("AssessmentPointVerdict") <= 2 * 8
    if verdicts:
        assert dataset.metrics["api"]["dedup"]["calls"] == len(verdicts)


# ---------------------------------------------------------------------------
# Answer positions, caching, metrics
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("concurrency", [1, 4])
def test_answer_positions_are_balanced_per_pool(world, tmp_path, concurrency):
    """Balanced on accepted + in-progress positions, so parallel families don't collide."""
    dataset, *_ = run(world, tmp_path, critic_concurrency=concurrency)

    positions = dataset.answer_positions["quiz"]
    assert sum(positions.values()) == 8 and set(positions.values()) == {2}   # A-D twice each
    for q in dataset.questions:
        key = next(o for o in q.options if o["is_correct"])
        assert key["label"] == q.correct_label
        assert key["text"] in [b[1][0] for b in BANK]           # the correct text moved intact


def test_cache_prefix_is_the_shared_source_block(world, tmp_path):
    dataset, client, *_ = run(world, tmp_path, spec=bio_spec(variants=2), critic_concurrency=1)
    pairs = [(name, prompt, prefix) for (name, prompt), prefix in
             zip(client.calls, client.cache_prefixes) if name in ("QuestionDraft", "FamilyCritique")]

    for _name, prompt, prefix in pairs:
        assert prefix and prefix.endswith("</source_material>") and prompt.startswith(prefix)
        assert "Learning objective" not in prefix                # contract after the boundary
    gen_prefixes = [p for n, _q, p in pairs if n == "QuestionDraft"]
    assert len(set(gen_prefixes)) < len(gen_prefixes)           # reused across versions


def test_metrics_report_rates_tokens_and_cost(world, tmp_path):
    seen = Counter()

    def critic(prompt):
        seen["n"] += 1
        return critique(ambiguity="major") if seen["n"] == 2 else passing_critic(prompt)
    dataset, client, *_ = run(world, tmp_path, critic=critic, critic_concurrency=1,
                              duplicate_detection={"enabled": False})
    m = dataset.metrics

    assert m["slots_requested"] == 8 and m["accepted"] == 8 and m["generated"] == 9
    assert m["critic_calls"] == 9 and m["critic_passes"] == 8
    assert m["rates"]["acceptance"] == 1.0 and m["rates"]["first_pass_acceptance"] == 0.875
    assert m["rates"]["ambiguity"] == round(1 / 9, 3)
    assert m["critic_failures_by_code"] == {"ambiguous": 1}
    assert m["api"]["generate"]["calls"] == 9 and m["api"]["critic"]["calls"] == 9
    assert m["api_calls"] == len(client.calls)
    assert m["cost_usd"] > 0 and m["cost_per_accepted_usd"] == round(m["cost_usd"] / 8, 4)
    assert m["generations_per_accepted"] == round(9 / 8, 3) and m["runtime_seconds"] >= 0


def test_failed_critic_calls_are_counted_in_usage(world, tmp_path):
    calls = Counter()

    def critic(prompt):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("x")
        return passing_critic(prompt)
    dataset, *_ = run(world, tmp_path, critic=critic, critic_concurrency=1)

    assert dataset.metrics["api_errors"] == 1 and not dataset.failed_slots
    assert dataset.metrics["critic_calls"] == 8


# ---------------------------------------------------------------------------
# Sampling, review artifact, CLI
# ---------------------------------------------------------------------------

def test_select_families_is_deterministic_and_covers_pools_and_difficulties(world):
    _spec, _b, _a, blueprint = world(two_pool_spec())
    first, second = select_families(blueprint, 6), select_families(blueprint, 6)

    assert [f.family_id for f in first] == [f.family_id for f in second]
    assert {f.pool for f in first} == {"quiz", "practice"}
    assert {f.difficulty for f in first} == {"easy", "hard"}
    assert len(select_families(blueprint, 99)) == len(blueprint.families)


def test_review_artifact_and_scoring(world, tmp_path):
    dataset, *_ = run(world, tmp_path)
    review = review_artifact(dataset, world()[1])

    assert len(review["items"]) == 8
    item = review["items"][0]
    assert all(v is None for k, v in item["review"].items() if k not in ("defects", "notes"))
    assert item["source"]["locator"] and item["key"] in item["options"]
    for i, entry in enumerate(review["items"]):
        entry["review"]["overall_pass"] = i != 0
        if i == 0:
            entry["review"]["correct"] = False
            entry["review"]["defects"] = ["wrong_key"]
    score = score_review(review)
    assert score == {"items": 8, "reviewed": 8, "passed": 7, "quality_rate": 0.875,
                     "failed_fields": {"correct": 1}, "defect_categories": {"wrong_key": 1}}


def test_author_cli_writes_dataset_and_review(world, tmp_path, monkeypatch):
    from mcq_agent import cli

    spec, _bundle, artifact, _bp = world()
    spec_path = tmp_path / "spec.yaml"
    spec_path.write_text(yaml.safe_dump(biology_spec_data()), encoding="utf-8")
    analysis = tmp_path / "analysis.json"
    analysis.write_text(artifact.to_json(), encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({
        "prompts_dir": str(authoring.Path(__file__).parent.parent / "prompts"),
        "log_db_path": str(tmp_path / "runs.db"), "critic_concurrency": 1,
        "duplicate_detection": {"llm_judge": False}}), encoding="utf-8")
    monkeypatch.setattr(cli, "_build_client", lambda settings: FakeLLMClient(
        {"QuestionDraft": Generator(), "FamilyCritique": passing_critic}))
    out, review = tmp_path / "out" / "dataset.json", tmp_path / "out" / "review.json"

    result = CliRunner().invoke(cli.app, ["author", "--analysis", str(analysis), "--spec",
                                          str(spec_path), "--config", str(config), "-n", "3",
                                          "-o", str(out), "--review", str(review)])
    assert result.exit_code == 0, result.output
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["metrics"]["slots_requested"] == 3 and len(data["questions"]) == 3
    assert len(json.loads(review.read_text(encoding="utf-8"))["items"]) == 3

    score = CliRunner().invoke(cli.app, ["review-score", str(review)])
    assert score.exit_code == 0 and json.loads(score.output)["reviewed"] == 0


def test_author_cli_rejects_stale_blueprint(world, tmp_path, monkeypatch):
    from mcq_agent import cli

    _spec, _bundle, artifact, blueprint = world()
    spec_path = tmp_path / "spec.yaml"
    spec_path.write_text(yaml.safe_dump(biology_spec_data()), encoding="utf-8")
    analysis = tmp_path / "analysis.json"
    analysis.write_text(artifact.to_json(), encoding="utf-8")
    stale = tmp_path / "bp.json"
    stale.write_text(blueprint.model_copy(update={"fingerprint": "0" * 16}).model_dump_json(),
                     encoding="utf-8")
    monkeypatch.setattr(cli, "_build_client", lambda s: pytest.fail("no client expected"))

    result = CliRunner().invoke(cli.app, ["author", "--analysis", str(analysis), "--spec",
                                          str(spec_path), "--blueprint", str(stale)])
    assert result.exit_code == 1 and "stale" in result.output


def test_compact_artifacts_round_trip(world):
    """`analyze -o` and `plan -o` omit None fields; both must load back for `author`."""
    from mcq_agent.blueprint import Blueprint
    from mcq_agent.objectives import AnalysisArtifact

    _spec, _bundle, artifact, blueprint = world()
    assert AnalysisArtifact.model_validate_json(artifact.to_json()) == artifact
    compact = blueprint.model_dump_json(exclude_none=True)
    assert Blueprint.model_validate_json(compact).fingerprint == blueprint.fingerprint
    assert any(f.segment is None for f in blueprint.families)


@pytest.mark.parametrize("a, b, duplicate", [
    ("Break the loop and insert the meter in series with the LED",
     "Break the loop and insert the meter across with the LED", False),   # live false positive
    ("Sensor noise crosses the single threshold", "Sensor noise crosses the single threshold.", True),
    ("The meter reads the supply voltage", "The meter reads a supply voltage", True),
])
def test_parallel_options_differing_in_a_key_word_are_not_duplicates(a, b, duplicate):
    from mcq_agent.validators import _near_identical_options
    assert _near_identical_options(a, b) is duplicate


@pytest.mark.parametrize("text", ["3600 x 6 = 21 600 seconds", "3600 x 6 = 21,600 s",
                                  "3600 × 6 = 21 600 s"])
def test_arithmetic_check_handles_thousands_separators(text):
    assert check_arithmetic(text) == []


def test_balancing_remaps_bare_key_claims_in_the_explanation():
    """'The answer is A' must follow the key when options are reordered (live mismatch bug)."""
    from mcq_agent.validators import remap_option_references
    mapping = {"A": "C", "B": "A", "C": "D", "D": "B"}
    assert remap_option_references("The answer is A because…", mapping) == "The answer is C because…"
    assert remap_option_references("A is correct; option B is not.", mapping) == \
        "C is correct; option A is not."
    assert remap_option_references("A sensor reads 5 V.", mapping) == "A sensor reads 5 V."
    assert remap_option_references("Option (B) is correct.", mapping) == "Option (A) is correct."


def test_multiple_cited_sections_are_accepted_when_all_are_allowed():
    draft = good()
    assert FailureCode.SOURCE_EXCERPT not in _check(
        draft.model_copy(update={"source_ref": "rm:section-2, rm:section-2"}))
    assert FailureCode.SOURCE_EXCERPT in _check(
        draft.model_copy(update={"source_ref": "rm:section-2, rm:section-9"}))
