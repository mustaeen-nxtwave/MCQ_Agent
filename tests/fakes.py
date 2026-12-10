"""Offline test doubles: a scripted LLM client and MCQ / critique builders."""

from __future__ import annotations

import threading
from collections import deque
from pathlib import Path
from typing import Callable

from mcq_agent.config import Settings
from mcq_agent.generator import MCQList
from mcq_agent.llm_client import TokenUsage
from mcq_agent.schemas import (
    BloomLevel,
    Concept,
    ConceptMap,
    CritiqueResult,
    Difficulty,
    MCQ,
    Option,
    QuestionType,
    StemPattern,
    TechnicalFact,
)

REPO_ROOT = Path(__file__).parent.parent
FIXTURE_LESSON = Path(__file__).parent / "fixtures" / "sample_lesson.md"

# Verbatim from fixtures/sample_lesson.md so the source-grounding validator passes.
EXCERPT = ("When the air cools to its **dew point**, the vapour condenses around "
           "small particles of dust or salt, and the droplets gather into clouds.")


class FakeLLMClient:
    """
    Stands in for LLMClient. Responses are chosen by the response_model's
    class name: a queue (popped per call) or a callable(prompt) -> response.
    Every call is recorded in ``calls`` as (response_model_name, prompt) and
    its cache_prefix in ``cache_prefixes``. Safe to call from worker threads.
    """

    def __init__(self, responses: dict[str, object]) -> None:
        self._responses = {
            name: deque(value) if isinstance(value, list) else value
            for name, value in responses.items()
        }
        self._lock = threading.Lock()
        self.calls: list[tuple[str, str]] = []
        self.cache_prefixes: list[str | None] = []

    def call(self, prompt, response_model, temperature, model=None,
             max_tokens=8000, system_prompt=None, cache_prefix=None):
        name = response_model.__name__
        with self._lock:
            self.calls.append((name, prompt))
            self.cache_prefixes.append(cache_prefix)
            source = self._responses[name]
            if isinstance(source, deque):
                result = source.popleft()
        if not isinstance(source, deque):
            result = source(prompt)
        return result, TokenUsage(input_tokens=len(prompt) // 4, output_tokens=50, model="fake")

    def count(self, name: str) -> int:
        return sum(1 for called, _prompt in self.calls if called == name)


def make_mcq(
    stem: str,
    correct: str = "Cooling to the dew point turns vapour into droplets",
    distractors: tuple[str, str, str] = (
        "Heating the air turns droplets into rising vapour",
        "Wind removes moisture so no droplets can form",
        "Dust particles absorb vapour and become heavier",
    ),
    correct_index: int = 1,
    explanation: str = "Clouds form when rising air cools to its dew point.",
) -> MCQ:
    texts = list(distractors)
    texts.insert(correct_index, correct)
    options = [
        Option(label="ABCD"[i], text=text, is_correct=(i == correct_index),
               distractor_rationale=None if i == correct_index else f"Tempting because {text.lower()}")
        for i, text in enumerate(texts)
    ]
    return MCQ(
        question=stem,
        options=options,
        explanation=explanation,
        source_excerpt=EXCERPT,
        source_heading="Condensation",
        bloom_level=BloomLevel.APPLY,
        difficulty=Difficulty.MEDIUM,
        question_type=QuestionType.SINGLE_CORRECT,
        stem_pattern=StemPattern.SCENARIO,
    )


def make_critique(passes: bool, issues: list[str] | None = None, **fields) -> CritiqueResult:
    """A critique; by default a failure is a distractor problem (→ targeted repair)."""
    values = dict(
        independent_answer="B", independent_reasoning="checked against source",
        matches_marked_answer=True, source_grounded=True, source_grounding_quote=EXCERPT,
        uniquely_correct=True, defensible_answer_count=1, answer_fully_supported=True,
        distractors_plausible=passes,
        matches_difficulty=True, on_topic=True, clear_wording=True, self_contained=True,
        stem_quality=True, stem_economy=True, length_parity=True,
        source_phrase_independence=True, passes=passes, issues=issues or [], suggested_fix=None,
    )
    values.update(fields)
    return CritiqueResult(**values)


def critic_failing(marker: str) -> Callable[[str], CritiqueResult]:
    """Critic that rejects (distractor issue → reframe class C) MCQs whose JSON contains *marker*."""
    def judge(prompt: str) -> CritiqueResult:
        mcq_part = prompt.split("<mcq_to_evaluate>")[-1]
        if marker in mcq_part:
            return make_critique(False, ["Distractor C is implausible"])
        return make_critique(True)
    return judge


def make_concept_map() -> ConceptMap:
    concepts = [
        Concept(name=name, definition=f"{name} in the water cycle", source_heading=heading,
                is_foundational=True, supported_bloom_levels=[BloomLevel.APPLY])
        for name, heading in [("Evaporation", "Evaporation"), ("Condensation", "Condensation"),
                              ("Precipitation", "Precipitation"), ("Runoff", "Collection and Runoff")]
    ]
    facts = [TechnicalFact(fact=f, source_heading="Condensation")
             for f in ("Dew point triggers condensation", "Condensation releases heat",
                       "Clouds are droplets")]
    return ConceptMap(concepts=concepts, relationships=[], procedures=[], technical_facts=facts)


def make_settings(tmp_path: Path, **overrides) -> Settings:
    values = dict(
        provider="groq",   # offline tests: a concrete provider, no .env lookup
        prompts_dir=str(REPO_ROOT / "prompts"),
        few_shot_examples_file=None,
        log_db_path=str(tmp_path / "runs.db"),
        source_grounding_threshold=0.65,
        guarantee_n_retries=0,
        max_regeneration_attempts=0,
        critic_concurrency=4,
    )
    values.update(overrides)
    return Settings(**values)


def mcq_list(*mcqs: MCQ) -> MCQList:
    return MCQList(mcqs=list(mcqs))
