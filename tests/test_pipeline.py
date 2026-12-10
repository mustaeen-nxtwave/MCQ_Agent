"""End-to-end pipeline tests against a scripted (offline) LLM client."""

import json

from mcq_agent.pipeline import run_pipeline
from mcq_agent.schemas import Difficulty, MCQConfig, QuestionType

from tests.fakes import (
    FIXTURE_LESSON,
    FakeLLMClient,
    critic_failing,
    make_concept_map,
    make_critique,
    make_mcq,
    make_settings,
    mcq_list,
)

# Distinct questions: different stems, answers and distractors.
Q_PUDDLE = make_mcq(
    "A puddle on a sunny pavement shrinks over one afternoon. Which process removes the water?",
    correct="Liquid water gains heat and leaves as vapour",
    distractors=("Vapour cools and settles back as dew",
                 "Rain from passing clouds refills it slowly",
                 "Ice crystals form and sink into cracks"),
)
Q_MIRROR = make_mcq(
    "A bathroom mirror fogs during a hot shower. Why do droplets appear on the glass?",
)
Q_CITY = make_mcq(
    "After a heavy storm, a paved car park floods while a nearby lawn does not. What explains this?",
    correct="Paving blocks infiltration so more water becomes runoff",
    distractors=("Lawns evaporate rain faster than any pavement",
                 "Paving attracts extra precipitation from storm clouds",
                 "Grass roots store all the rain inside leaves"),
)
Q_SNOW = make_mcq(
    "Precipitation falls as snow in one town and rain in the next. Which factor decides this?",
    correct="Whether air stays below freezing down to the ground",
    distractors=("How many dust particles the cloud contains",
                 "How quickly the ocean below is evaporating",
                 "Whether the wind is blowing toward the coast"),
)
# Same question as Q_MIRROR, lightly reworded — must be caught before the critic.
Q_MIRROR_DUP = make_mcq(
    "During a hot shower a bathroom mirror fogs up. Why do droplets appear on the glass?",
)


def _config(n: int) -> MCQConfig:
    return MCQConfig(num_questions=n, difficulty=Difficulty.MEDIUM,
                     question_type=QuestionType.SINGLE_CORRECT, max_regeneration_attempts=0)


def _run(tmp_path, client, n, **settings_overrides):
    return run_pipeline(
        input_file=FIXTURE_LESSON,
        config=_config(n),
        settings=make_settings(tmp_path, **settings_overrides),
        llm_client=client,
        output_dir=tmp_path / "out",
    )


def test_duplicate_dropped_before_critic_and_metrics_written(tmp_path):
    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(Q_PUDDLE, Q_MIRROR, Q_MIRROR_DUP, Q_CITY)],
        "CritiqueResult": lambda prompt: make_critique(True),
    })

    run = _run(tmp_path, client, n=3)

    stems = [m.question for m in run.final_mcqs]
    assert stems == [Q_PUDDLE.question, Q_MIRROR.question, Q_CITY.question]
    assert client.count("CritiqueResult") == 3  # the duplicate never reached the critic
    assert any("duplicate" in " ".join(c.issues) for _m, c in run.rejected_mcqs)

    metrics = json.loads(next((tmp_path / "out").glob("*_metrics.json")).read_text())
    assert metrics["requested"] == 3
    assert metrics["generated"] == 4
    assert metrics["accepted"] == 3
    assert metrics["duplicates"] == 1
    assert metrics["api"]["critic"]["calls"] == 3
    assert metrics["api"]["analyze"]["calls"] == 1


def test_end_of_run_reframer_skipped_once_target_reached(tmp_path):
    q_bad = make_mcq("FAILME: Which stage of the cycle releases latent heat into the air?",
                     correct="Vapour condensing into cloud droplets releases it",
                     distractors=("Snow melting on mountain slopes releases it",
                                  "Runoff flowing into rivers releases it slowly",
                                  "Aquifers storing groundwater release it deep"))
    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(Q_PUDDLE, q_bad, Q_CITY)],
        "CritiqueResult": critic_failing("FAILME"),
        "MCQ": [],  # reframer must not be called
    })

    run = _run(tmp_path, client, n=2, inline_repair=False)

    assert run.passed_count == 2
    assert run.salvaged_count == 0
    assert client.count("MCQ") == 0


BAD_1 = make_mcq("FAILME one: Why does wind speed up evaporation from a lake surface?",
                 correct="Moving air carries moist air away from the water",
                 distractors=("Moving air adds heat energy to the water",
                              "Moving air pushes droplets back into the lake",
                              "Moving air lowers the dew point of clouds"))
BAD_2 = make_mcq("FAILME two: What happens to water that infiltrates into an aquifer?",
                 correct="It can stay underground for thousands of years",
                 distractors=("It returns to the surface within a single day",
                              "It evaporates directly from the deep rock layers",
                              "It freezes because aquifers stay below zero"))


def test_critic_failure_is_repaired_inline_without_overshoot(tmp_path):
    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(Q_PUDDLE, BAD_1, BAD_2)],
        "CritiqueResult": critic_failing("FAILME"),
        "MCQ": [Q_SNOW],  # targeted distractor fix (class C) for BAD_1
    })

    run = _run(tmp_path, client, n=2)

    assert [m.question for m in run.final_mcqs] == [Q_PUDDLE.question, Q_SNOW.question]
    assert run.salvaged_count == 1
    assert client.count("MCQ") == 1
    # Wave size = shortfall (2): BAD_2 is never critiqued or repaired.
    assert client.count("CritiqueResult") == 3
    assert not any("FAILME two" in prompt for name, prompt in client.calls)
    assert run.rejected_mcqs == []


def test_end_of_run_reframer_used_when_inline_repair_disabled(tmp_path):
    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(Q_PUDDLE, BAD_1, BAD_2)],
        "CritiqueResult": critic_failing("FAILME"),
        "MCQ": [Q_SNOW],
    })

    run = _run(tmp_path, client, n=2, inline_repair=False)

    assert run.passed_count == 2
    assert run.salvaged_count == 1
    assert client.count("MCQ") == 1  # end-of-run reframer stops at the shortfall


def test_validator_failure_is_repaired_before_reaching_critic(tmp_path):
    too_long = make_mcq(
        "Why does a cold glass of water collect droplets on its outside surface?",
        correct=("Moist room air touching the cold glass cools below its dew point, so "
                 "vapour condenses into droplets on the outer surface"),
        distractors=("Water seeps through tiny pores in the glass",
                     "The glass releases its own stored moisture",
                     "Cold air holds more vapour than warm air"),
    )
    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(too_long)],
        "CritiqueResult": lambda prompt: make_critique(True),
        "MCQ": [Q_MIRROR],  # class A length-parity fix
    })

    run = _run(tmp_path, client, n=1)

    assert [m.question for m in run.final_mcqs] == [Q_MIRROR.question]
    critic_prompts = [p for name, p in client.calls if name == "CritiqueResult"]
    assert len(critic_prompts) == 1
    assert "cold glass" not in critic_prompts[0]  # the invalid version never reached it


def test_waves_never_critique_more_than_the_shortfall(tmp_path):
    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(Q_PUDDLE, Q_MIRROR, Q_CITY, Q_SNOW)],
        "CritiqueResult": lambda prompt: make_critique(True),
    })

    run = _run(tmp_path, client, n=2)

    assert run.passed_count == 2
    assert client.count("CritiqueResult") == 2


def test_generator_prompt_caches_source_and_concept_map_prefix(tmp_path):
    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(Q_PUDDLE)],
        "CritiqueResult": lambda prompt: make_critique(True),
    })

    _run(tmp_path, client, n=1)

    (gen_index,) = [i for i, (name, _p) in enumerate(client.calls) if name == "MCQList"]
    prefix, prompt = client.cache_prefixes[gen_index], client.calls[gen_index][1]
    assert prefix and prefix.endswith("</concept_map>")
    assert prompt.startswith(prefix) and "<configuration>" not in prefix


def test_retry_prompt_lists_already_accepted_questions(tmp_path):
    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(Q_PUDDLE), mcq_list(Q_CITY)],
        "CritiqueResult": lambda prompt: make_critique(True),
    })

    run = _run(tmp_path, client, n=2, guarantee_n_retries=1)

    assert run.passed_count == 2
    gen_prompts = [prompt for name, prompt in client.calls if name == "MCQList"]
    assert "<already_accepted_questions>" not in gen_prompts[0]
    assert "<already_accepted_questions>" in gen_prompts[1]
    assert Q_PUDDLE.question in gen_prompts[1]


def test_retry_prompt_lists_rejected_questions_compactly(tmp_path):
    three_options = Q_CITY.model_copy(update={"options": Q_CITY.options[:3]})  # not repairable
    client = FakeLLMClient({
        "ConceptMap": [make_concept_map()],
        "MCQList": [mcq_list(three_options), mcq_list(Q_PUDDLE)],
        "CritiqueResult": lambda prompt: make_critique(True),
    })

    run = _run(tmp_path, client, n=1, guarantee_n_retries=1)

    assert run.passed_count == 1
    assert client.count("MCQ") == 0  # option-count failures are not repaired
    retry_prompt = [p for name, p in client.calls if name == "MCQList"][1]
    block = retry_prompt.split("<previously_rejected_questions>")[1]
    assert "paved car park" in block and "wrong number of options" in block
