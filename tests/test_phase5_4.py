"""Phase 5.4: rejected attempts are kept in full for diagnosis (offline).

The Phase 5.3 RMA failures could not be fully diagnosed because only a 140-character
stem summary of each rejected attempt was kept. Rejected drafts are now stored with
their codes and reasons; generation, routing and all gates are unchanged.
"""

from __future__ import annotations

from collections import Counter

from mcq_agent.authoring import author_blueprint, review_artifact

from tests.fakes import FakeLLMClient
from tests.test_authoring import (
    Generator,
    critique,
    passing_critic,
    settings_for,
    world,  # noqa: F401 — fixture
)

LONG_EXPLANATION = "V_par = 2 × 6 = 12 V, so the parallel combination has 12 V across it."
LONG_STEM = ("A 24 V battery powers a circuit where a 6 Ω resistor (R1) is connected in series with "
             "a parallel combination of a 12 Ω resistor (R2) and a 12 Ω resistor (R3). What is the "
             "voltage across the parallel combination?")


def _run(world, tmp_path, critic, mutate=None, **settings):
    spec, bundle, artifact, blueprint = world()
    gen = Generator(mutate)
    client = FakeLLMClient({"QuestionDraft": gen, "FamilyCritique": critic})
    dataset = author_blueprint(blueprint, spec, settings_for(tmp_path, critic_concurrency=1,
                                                             **settings),
                               client, bundle, artifact.scope)
    return dataset, gen


def _first_family_wrong_key(prompt):
    if LONG_STEM[:60] in prompt.split("<question_to_review>")[1]:
        return critique(correctness="incorrect", rationale="The keyed answer is wrong: 12 V.")
    return passing_critic(prompt)


def _long_stem_for_first_family(n, draft, prompt):
    if "(OBJ-B1-001)" in prompt and "Target difficulty: easy" in prompt:
        return draft.model_copy(update={"stem": LONG_STEM, "explanation": LONG_EXPLANATION})
    return draft


def test_failed_slot_keeps_every_rejected_draft_in_full(world, tmp_path):
    long_explanation = LONG_EXPLANATION
    dataset, gen = _run(world, tmp_path, _first_family_wrong_key, mutate=_long_stem_for_first_family,
                        generation_max_attempts=2, duplicate_detection={"enabled": False})

    failed = next(f for f in dataset.failed_slots if f.family_id == "QZ_B1_F001")
    assert len(failed.rejected_attempts) == len(failed.rejected_drafts) == 2
    record = failed.rejected_drafts[0]
    assert record["codes"] == ["wrong_key"] and "12 V" in record["reasons"][0]
    assert record["draft"]["stem"] == LONG_STEM                      # not truncated
    assert record["draft"]["explanation"] == long_explanation
    assert len(record["draft"]["options"]) == 4 and record["draft"]["correct_label"]
    # the Generator still receives the short summaries, not the full drafts
    retry = next(p for p in gen.prompts if "REJECTED" in p)
    assert long_explanation not in retry.split("<do_not_repeat>")[1]


def test_accepted_question_keeps_the_drafts_rejected_before_it(world, tmp_path):
    seen = Counter()

    def critic(prompt):
        seen["n"] += 1
        return critique(ambiguity="major", rationale="two readings") if seen["n"] == 1 \
            else passing_critic(prompt)
    dataset, _gen = _run(world, tmp_path, critic)

    regenerated = next(q for q in dataset.questions if q.path == "after_regeneration")
    assert len(regenerated.rejected_drafts) == 1
    assert regenerated.rejected_drafts[0]["codes"] == ["ambiguous"]
    assert regenerated.rejected_drafts[0]["draft"]["stem"] != regenerated.stem
    assert all(q.rejected_drafts == [] for q in dataset.questions if q.path == "first_pass")


def test_generation_errors_have_a_summary_but_no_draft(world, tmp_path):
    spec, bundle, artifact, blueprint = world()
    gen = Generator()
    calls = Counter()

    def flaky(prompt):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("malformed tool output")
        return gen(prompt)
    client = FakeLLMClient({"QuestionDraft": flaky, "FamilyCritique": passing_critic})
    dataset = author_blueprint(blueprint, spec, settings_for(tmp_path, critic_concurrency=1),
                               client, bundle, artifact.scope)
    first = next(q for q in dataset.questions if q.attempts == 2)
    assert first.rejected_attempts == ["(generation failed: ValueError)"]
    assert first.rejected_drafts == []


def test_review_sheet_carries_the_rejected_drafts(world, tmp_path):
    dataset, _gen = _run(world, tmp_path, _first_family_wrong_key,
                         mutate=_long_stem_for_first_family, generation_max_attempts=2,
                         duplicate_detection={"enabled": False})
    sheet = review_artifact(dataset)
    failed = sheet["failed_slots"][0]
    assert failed["rejected_drafts"] and failed["rejected_drafts"][0]["draft"]["stem"]
    assert all("rejected_drafts" not in item["review"] for item in sheet["items"])
