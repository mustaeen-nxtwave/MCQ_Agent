"""
Module: authoring.py
Blueprint-driven question authoring: Phase 4 family slots → accepted questions.

    Blueprint family ─▶ contract + in-scope source excerpts
        └─ per version (primary, v2, …), in order:
             generate ─▶ balance answer position ─▶ deterministic checks ─▶ variant checks
             ─▶ duplicate checks ─▶ Critic ─▶ decide ─▶ accept | targeted repair | regenerate
             (every repair is followed by the FULL check sequence again)

The blueprint is authoritative. The Generator only authors content: the
objective, difficulty, pool, unit, segment, scope and version come from the
family record and are copied onto the accepted question, never taken from the
model's output (QuestionDraft has no such fields). The Generator never
certifies its own question — deterministic checks, the duplicate/variant checks
and the Critic decide (quality.decide_critique; the Critic's pass flag alone
never accepts).

Budgets (settings): generation_max_attempts fresh generations per slot,
generation_max_repairs targeted repairs per generation, critic_max_retries
extra Critic calls when one fails. A slot that exhausts its budget — or whose
calls keep failing — is recorded in failed_slots with the reason; other slots
continue. Rejected attempts are fed back to the next generation so it does not
repeat them.

Duplicate checks respect each pool's dedup policy (which pools are compared)
and decide on the NARROW ASSESSMENT POINT, not the objective: two questions on
the same learning objective are fine when they test different specific points.
  * definite duplicate — the same question instance: identical stem apart from
    numbers, or the same options reordered;
  * otherwise, pairs that look alike (wording layer or concept-word overlap) go
    to an LLM judge asking whether they test the same narrow point (at most
    max_judge_calls_per_question per check, cached per pair);
  * without a judge, only different-objective look-alikes count, as before.
Versions of the same family are compared by the variant checks instead.
Questions accepted concurrently are checked the same way before commit.

No subject-specific logic: subject content comes from the source bundle and the
assessment spec.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import structlog
from pydantic import BaseModel, Field
from rapidfuzz import fuzz

from .arithmetic import check_arithmetic, verify_arithmetic  # noqa: F401 — re-exported
from .blueprint import Blueprint, FamilySlot
from .config import Settings
from .llm_client import (
    CACHE_WRITE_MULTIPLIER,
    LLMClient,
    TokenUsage,
    add_costs,
    round_cost,
    sum_usage,
    usage_from_error,
)
from .quality import (
    REPAIR_INSTRUCTIONS,
    FailureCode,
    FamilyCritique,
    decide_critique,
    route,
)
from .schemas import BloomLevel, Difficulty, MCQ, Option, QuestionType, StemPattern
from .scope import ScopeArtifact, generation_sections
from .similarity import concept_overlap, find_near_duplicate
from .sources import SourceBundle, SourceSection
from .spec import AssessmentSpec
from .validators import (
    AnswerPositionBalancer,
    validate_distinct_answer_values,
    validate_explanation_key_agreement,
    validate_length_parity,
    validate_no_all_none_of_above,
    validate_no_giveaway,
    validate_no_rationale_leakage,
    validate_not_true_false,
    validate_source_phrase_overlap,
    validate_unique_options,
)

log = structlog.get_logger(__name__)

DATASET_VERSION = 1
LABELS = "ABCDEFGH"

# Generic course-memory framing (spec.course_memory_patterns adds more).
COURSE_MEMORY_PATTERNS = [
    r"\b(?:in|from|during) (?:this|the|our) (?:course|lesson|lecture|class|module|session|workshop|lab)\b",
    r"\bin class\b", r"\bthe instructor\b", r"\byour (?:teacher|instructor|trainer)\b",
    r"\b(?:as|was) (?:shown|demonstrated|discussed|mentioned) (?:on|in) (?:the )?(?:slide|lesson|class|lecture|video)\b",
    r"\bon slide \d+\b", r"\bthe slides?\b", r"\bstarter (?:code|template|project)\b",
    r"\bwe (?:did|built|used|saw|learned|discussed|covered)\b",
    r"\b(?:the|this) (?:reading material|course material|textbook chapter)\b",
]
_BANNED_OPTION = re.compile(
    r"\b(?:both|either|neither) (?:\(?[A-F]\)?|options?) (?:and|or|nor) \(?[A-F]\)?\b"
    r"|\b(?:options?|choices?|answers?) \(?[A-F]\)?\b"
    r"|\bselect all\b|\ball of these\b|\bnone of these\b",
    re.IGNORECASE)
_SELECT_ALL_STEM = re.compile(r"\bselect all\b|\bchoose (?:all|two|three)\b|\bwhich two\b",
                              re.IGNORECASE)


# ---------------------------------------------------------------------------
# Generator / repair output schema
# ---------------------------------------------------------------------------


class DraftOption(BaseModel):
    label: str
    text: str
    misconception: str = ""


class QuestionDraft(BaseModel):
    """What the Generator writes. Deliberately has no objective/difficulty/pool/unit
    fields: those come from the blueprint and cannot be changed by the model."""
    stem: str
    # Established BEFORE the options and key (field order is generation order):
    solution: str = Field(description="Working out the answer from the source and the stem's "
                                      "stated values, step by step, before writing any option. "
                                      "Internal — never shown to students.")
    result: str = Field(description="The established answer in a few words (value and unit for "
                                    "a calculation), or exactly 'CANNOT ESTABLISH'.")
    options: list[DraftOption]
    correct_label: str
    explanation: str
    source_excerpt: str
    source_ref: str
    concept_tested: str = ""
    variant_angle: str = ""

    def correct_text(self) -> str:
        return next((o.text for o in self.options if o.label == self.correct_label), "")


# ---------------------------------------------------------------------------
# Output artifacts
# ---------------------------------------------------------------------------


class AcceptedQuestion(BaseModel):
    question_id: str
    family_id: str
    version: str
    pool: str
    pool_code: str
    unit: str
    segment: str | None
    objective_id: str
    objective: str
    topic: str | None
    difficulty: str
    stem: str
    options: list[dict]
    correct_label: str
    explanation: str
    source_excerpt: str
    source_ref: str
    source_refs: list[str]
    scope_refs: list[str]
    concept_tested: str
    variant_angle: str
    tags: dict[str, str | None]
    attempts: int
    repairs: int
    path: str                                   # first_pass | after_repair | after_regeneration
    critic: dict[str, Any]
    checks_passed: list[str]
    difficulty_evidence: str | None = None      # analysis evidence shown to the Generator
    rejected_attempts: list[str] = []           # drafts rejected for this slot before acceptance
    rejected_drafts: list[dict] = []            # the full rejected drafts, codes and reasons
    arithmetic: dict[str, Any] = {}             # verified count + unverified statements
    solution: str = ""                          # the Generator's working (audit; never shown)
    result: str = ""                            # the answer it established before the options


class FailedSlot(BaseModel):
    question_id: str
    family_id: str
    version: str
    pool: str
    reason: str
    last_failure_codes: list[str] = []
    attempts: int = 0
    rejected_attempts: list[str] = []          # each rejected draft and why
    rejected_drafts: list[dict] = []           # the full rejected drafts, codes and reasons


class QuestionDataset(BaseModel):
    dataset_version: int = DATASET_VERSION
    subject: str
    module: str
    blueprint_fingerprint: str
    source_mode: str | None
    source_files: dict[str, str]
    questions: list[AcceptedQuestion]
    failed_slots: list[FailedSlot]
    answer_positions: dict[str, dict[str, int]]
    metrics: dict[str, Any]


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


class AuthoringMetrics:
    """Thread-safe counters, failures by code, and API usage per stage."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started = time.perf_counter()
        self.counters: Counter[str] = Counter()
        self.deterministic: Counter[str] = Counter()
        self.critic: Counter[str] = Counter()
        self.usages: dict[str, list[TokenUsage]] = defaultdict(list)

    def count(self, name: str, n: int = 1) -> None:
        with self._lock:
            self.counters[name] += n

    def failures(self, kind: str, codes) -> None:
        with self._lock:
            (self.deterministic if kind == "deterministic" else self.critic).update(
                c.value if isinstance(c, FailureCode) else c for c in codes)

    def usage(self, stage: str, usage: TokenUsage | None) -> None:
        if usage is not None and usage.api_calls:
            with self._lock:
                self.usages[stage].append(usage)

    def to_dict(self, settings: Settings) -> dict[str, Any]:
        c = self.counters
        slots, accepted = c["slots_requested"], c["accepted"]
        critic_calls = c["critic_calls"]

        def rate(numerator: float, denominator: float) -> float | None:
            return round(numerator / denominator, 3) if denominator else None

        def cost(stage: str, pricing) -> float | None:
            """USD for *stage*, or None when its model is unpriced."""
            return LLMClient.estimate_cost(
                sum_usage(self.usages.get(stage, [])),
                pricing.input_per_million_tokens, pricing.output_per_million_tokens,
                cache_write_multiplier=CACHE_WRITE_MULTIPLIER[settings.prompt_cache_ttl])

        stage_cost = {"generate": cost("generate", settings.stage_pricing("generator")),
                      "critic": cost("critic", settings.stage_pricing("critic")),
                      "repair": cost("repair", settings.stage_pricing("critic")),
                      "dedup": cost("dedup", settings.stage_pricing("critic"))}
        all_usage = sum_usage([u for us in self.usages.values() for u in us])
        total_cost = add_costs(*stage_cost.values())
        critic = self.critic
        return {
            "slots_requested": slots, "generated": c["generated"], "accepted": accepted,
            "failed_slots": c["failed_slots"], "repairs": c["repairs"],
            "regenerations": c["regenerations"],
            "accepted_first_pass": c["path:first_pass"],
            "accepted_after_repair": c["path:after_repair"],
            "accepted_after_regeneration": c["path:after_regeneration"],
            "critic_calls": critic_calls, "critic_passes": c["critic_passes"],
            "api_errors": c["api_errors"],
            "rates": {
                "acceptance": rate(accepted, slots),
                "first_pass_acceptance": rate(c["path:first_pass"], slots),
                "post_repair_acceptance": rate(c["path:after_repair"], slots),
                "post_regeneration_acceptance": rate(c["path:after_regeneration"], slots),
                "deterministic_failure": rate(c["deterministic_failed"], c["evaluations"]),
                "critic_failure": rate(critic_calls - c["critic_passes"], critic_calls),
                "duplicate": rate(c["duplicate_failed"], c["evaluations"]),
                "variant_failure": rate(c["variant_failed"], c["variant_evaluations"]),
                "ambiguity": rate(critic["ambiguous"] + critic["multiple_defensible_answers"],
                                  critic_calls),
                "source_support_failure": rate(critic["unsupported_answer"]
                                               + critic["out_of_scope"], critic_calls),
                "difficulty_failure": rate(critic["wrong_difficulty"], critic_calls),
            },
            "deterministic_failures_by_code": dict(self.deterministic),
            "critic_failures_by_code": dict(critic),
            "api": {stage: {"calls": sum_usage(us).api_calls,
                            "input_tokens": sum_usage(us).input_tokens
                            + sum_usage(us).cache_read_tokens + sum_usage(us).cache_write_tokens,
                            "output_tokens": sum_usage(us).output_tokens,
                            "cache_read_tokens": sum_usage(us).cache_read_tokens,
                            "retries": sum_usage(us).retries}
                    for stage, us in self.usages.items()},
            "api_calls": all_usage.api_calls,
            "input_tokens": all_usage.input_tokens + all_usage.cache_read_tokens
            + all_usage.cache_write_tokens,
            "output_tokens": all_usage.output_tokens,
            "total_tokens": all_usage.total_tokens,
            "models": settings.models_report(),
            "cost_usd": round_cost(total_cost, 4),
            "cost_by_stage_usd": {k: round_cost(v, 4) for k, v in stage_cost.items()},
            "cost_per_accepted_usd": (round(total_cost / accepted, 4)
                                      if accepted and total_cost is not None else None),
            "generations_per_accepted": rate(c["generated"], accepted),
            "runtime_seconds": round(time.perf_counter() - self._started, 1),
            "difficulty": {
                "families": c["families"],
                "families_with_difficulty_evidence": c["families_with_difficulty_evidence"],
                "difficulty_mismatches": critic["wrong_difficulty"],
                "regenerations_due_to_difficulty": c["regenerate_cause:wrong_difficulty"],
                "slots_failed_on_difficulty": c["failed_cause:wrong_difficulty"],
                "accepted_by_difficulty": {k.split(":", 1)[1]: v for k, v in sorted(c.items())
                                           if k.startswith("accepted_difficulty:")},
            },
            "arithmetic": {
                "statements_verified": c["arithmetic_verified"],
                "statements_unverified": c["arithmetic_unverified"],
                "statements_wrong": self.deterministic["incorrect_calculation"],
            },
            "variants": {
                "variant_failures": self.deterministic["variant_too_similar"]
                + critic["variant_too_similar"],
                "slots_failed_on_variant": c["failed_cause:variant_too_similar"],
                "regenerations_due_to_variant": c["regenerate_cause:variant_too_similar"],
            },
            "length": {
                "length_imbalance_failures": self.deterministic["length_imbalance"],
                "correct_option_repairs": c["correct_option_repairs"],
                "correct_option_repairs_successful": c["correct_option_repairs_successful"],
                "correct_option_repairs_unsafe": c["correct_option_repairs_unsafe"],
                "regenerations_due_to_length": c["regenerate_cause:length_imbalance"],
                "slots_failed_on_length": c["failed_cause:length_imbalance"],
            },
        }


# ---------------------------------------------------------------------------
# Deterministic checks (pure)
# ---------------------------------------------------------------------------


def _norm(text: str, numbers: bool = True) -> str:
    text = text.lower()
    if numbers:
        text = re.sub(r"\d+(?:[.,]\d+)?", "#", text)
    return " ".join(re.sub(r"[^\w#\s]", " ", text).split())


def draft_as_mcq(draft: QuestionDraft) -> MCQ:
    """Adapter so the shared validators can run. Only fields those validators read
    are meaningful; the enum fields are inert placeholders (difficulty is checked
    against the spec by the Critic, not by these validators)."""
    return MCQ(
        question=draft.stem,
        options=[Option(label=o.label, text=o.text, is_correct=o.label == draft.correct_label,
                        distractor_rationale=None if o.label == draft.correct_label
                        else (o.misconception or "-")) for o in draft.options],
        explanation=draft.explanation, source_excerpt=draft.source_excerpt,
        source_heading=draft.source_ref, bloom_level=BloomLevel.APPLY,
        difficulty=Difficulty.MEDIUM, question_type=QuestionType.SINGLE_CORRECT,
        stem_pattern=StemPattern.SCENARIO, concept_tested=draft.concept_tested)


def mcq_as_draft(mcq: MCQ, template: QuestionDraft) -> QuestionDraft:
    """Inverse of draft_as_mcq after AnswerPositionBalancer reordered options."""
    by_text = {o.text: o for o in template.options}
    return template.model_copy(update={
        "options": [DraftOption(label=o.label, text=o.text,
                                misconception=by_text[o.text].misconception if o.text in by_text
                                else "") for o in mcq.options],
        "correct_label": next(o.label for o in mcq.options if o.is_correct),
        "explanation": mcq.explanation,
    })


def _calculation_text(draft: QuestionDraft) -> str:
    """Where a draft states calculations: its working, the explanation and the options."""
    return "\n".join([draft.solution, draft.explanation] + [o.text for o in draft.options])


_RESULT_VALUE = re.compile(
    r"^(?:[^\d=≈:]{0,40}[=≈:]\s*)?(?:about|approximately|approx\.?|roughly|around|≈|~)?\s*"
    r"(-?\d+(?:[.,]\d+)*)")
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def _same_value(a: float, b: float) -> bool:
    """Equal within 1 % (or rounding), allowing a unit-prefix factor of 10^±3."""
    return any(abs(a * 10 ** k - b) <= max(0.01 * abs(b), 0.005) for k in (0, 3, -3))


def result_key_problem(draft: QuestionDraft) -> str | None:
    """For a numeric result: the keyed option must state it. Reports a wrong key (the
    result is in another option) or a missing correct option (it is in none)."""
    match = _RESULT_VALUE.match(draft.result.strip())
    if not match:
        return None                                  # not a numeric result: the Critic judges
    value = float(match.group(1).replace(",", ""))
    holders = [o.label for o in draft.options
               if any(_same_value(float(n), value)
                      for n in _NUMBER.findall(o.text.replace(",", "")))]
    if draft.correct_label in holders:
        return None
    if holders:
        return (f"the worked result ({draft.result.strip()}) is stated by option "
                f"{'/'.join(holders)}, but the key is {draft.correct_label}")
    return (f"no option states the worked result ({draft.result.strip()}) — the correct "
            "option is missing")


# Working or an explanation admitting that more than one answer fits (human review, Q3).
_ADMITS_ALTERNATIVES = re.compile(
    r"\b(?:both|either) (?:fit|apply|are (?:plausible|possible|consistent)|could explain|"
    r"explain (?:it|this|the))\b"
    r"|\b(?:two|several|multiple) (?:possible |plausible )?(?:explanations|causes|answers) "
    r"(?:are|remain) (?:plausible|possible|consistent)"
    r"|\b(?:also|equally) (?:plausible|possible|valid|likely)\b"   # not "also consistent with"
    r"|\bcannot (?:be )?(?:determined|distinguished)\b|\bcan(?:'|no)t tell\b",
    re.IGNORECASE)
# Stems that legitimately ask how to tell the alternatives apart.
_ASKS_TO_DISTINGUISH = re.compile(
    r"\b(?:distinguish|tell (?:whether|which|them apart)|determine whether|next measurement|"
    r"measure next|which measurement|what (?:should|would) you (?:measure|check)|"
    r"(?:single|one) measurement|(?:settle|decide|identify) (?:which|whether|between)|"
    r"which (?:explanation|cause) is (?:correct|right|true))\b",
    re.IGNORECASE)
# A sentence saying how a value arises ("results from…", "dividing by…").
_DERIVATION_CUE = re.compile(
    r"\b(?:results? from|comes? from|arises? from|obtained by|produced by|you get|gives?|"
    r"giving|dividing|multiplying|adding|subtracting|halving|doubling|squaring|inverting|"
    r"forgetting|omitting|treating)\b", re.IGNORECASE)


def admits_alternatives(draft: QuestionDraft) -> str | None:
    """The working or explanation says several answers fit, while the stem asks for one."""
    if _ASKS_TO_DISTINGUISH.search(draft.stem):
        return None
    for name in ("solution", "explanation"):
        match = _ADMITS_ALTERNATIVES.search(getattr(draft, name))
        if match:
            return (f"the {name} says more than one answer fits ('{match.group(0)}') but the stem "
                    "does not rule the alternatives out")
    return None


def unshown_option_values(draft: QuestionDraft) -> list[str]:
    """Numeric option values the explanation says it derives ('results from…') without a
    verified calculation in the explanation producing them (human review, Q6)."""
    from .arithmetic import _THOUSANDS
    from .validators import _leading_value

    def plain(text: str) -> str:
        # Thousands separators exactly as the arithmetic checker reads them ("14 400",
        # "1,200", thin/no-break spaces), so "14 400" is 14400, never 14.
        return _THOUSANDS.sub("", text).replace(",", "")

    verified = verify_arithmetic(draft.explanation).verified_values
    stem_numbers = {float(n) for n in _NUMBER.findall(plain(draft.stem))}
    problems = []
    for sentence in re.split(r"(?<=[.!?;])\s+", draft.explanation):
        if not _DERIVATION_CUE.search(sentence):
            continue
        mentioned = {float(n) for n in _NUMBER.findall(plain(sentence))}
        for option in draft.options:
            leading = _leading_value(plain(option.text))
            if leading is None or leading[0] in stem_numbers:
                continue
            value = leading[0]
            if any(_same_value(m, value) for m in mentioned) \
                    and not any(_same_value(v, value) for v in verified) \
                    and option.label not in problems:
                problems.append(option.label)
    return problems


def check_draft(draft: QuestionDraft, *, num_options: int, sources: dict[str, SourceSection],
                grounding_threshold: float,
                memory_patterns: list[re.Pattern]) -> list[tuple[FailureCode, str]]:
    """All deterministic checks of one draft. Structural failures stop the rest."""
    failures: list[tuple[FailureCode, str]] = []
    labels = list(LABELS[:num_options])
    if not draft.stem.strip():
        failures.append((FailureCode.STRUCTURE, "empty stem"))
    if [o.label for o in draft.options] != labels:
        failures.append((FailureCode.STRUCTURE, f"options must be exactly {labels} in order, "
                                                f"got {[o.label for o in draft.options]}"))
    if any(not o.text.strip() for o in draft.options):
        failures.append((FailureCode.STRUCTURE, "empty option text"))
    if draft.correct_label not in [o.label for o in draft.options]:
        failures.append((FailureCode.STRUCTURE, f"key '{draft.correct_label}' is not an option"))
    if not draft.explanation.strip():
        failures.append((FailureCode.STRUCTURE, "empty explanation"))
    if not draft.solution.strip() or not draft.result.strip():
        failures.append((FailureCode.STRUCTURE, "no worked solution / result before the options"))
    if failures:
        return failures
    if draft.result.strip().upper().startswith("CANNOT ESTABLISH"):
        return [(FailureCode.UNSUPPORTED_ANSWER,
                 "the Generator could not establish the answer from the source")]
    key_problem = result_key_problem(draft)
    if key_problem:
        failures.append((FailureCode.WRONG_KEY, key_problem))
    alternatives = admits_alternatives(draft)
    if alternatives:
        failures.append((FailureCode.AMBIGUOUS, alternatives))
    unshown = unshown_option_values(draft)
    if unshown:
        failures.append((FailureCode.EXPLANATION_WORDING,
                         f"the explanation says how option(s) {'/'.join(unshown)} arise without a "
                         "calculation that produces their value — show it with the stem's numbers"))

    mcq = draft_as_mcq(draft)
    for check, code in (
        (validate_unique_options, FailureCode.DUPLICATE_OPTION),
        (validate_distinct_answer_values, FailureCode.DUPLICATE_OPTION),
        (validate_no_rationale_leakage, FailureCode.OPTION_FORMATTING),
        (validate_no_all_none_of_above, FailureCode.BANNED_PATTERN),
        (validate_not_true_false, FailureCode.BANNED_PATTERN),
        (validate_no_giveaway, FailureCode.ANSWER_LEAK),
        (validate_explanation_key_agreement, FailureCode.EXPLANATION_KEY_MISMATCH),
        (validate_length_parity, FailureCode.LENGTH_IMBALANCE),
        (validate_source_phrase_overlap, FailureCode.MINOR_PHRASING),
    ):
        ok, reason = check(mcq)
        if not ok:
            failures.append((code, reason))

    for option in draft.options:
        if _BANNED_OPTION.search(option.text):
            failures.append((FailureCode.BANNED_PATTERN,
                             f"option {option.label} refers to other options or uses a banned form"))
    if _SELECT_ALL_STEM.search(draft.stem):
        failures.append((FailureCode.BANNED_PATTERN, "stem asks for several answers"))
    word_counts = [len(o.text.split()) for o in draft.options]
    median = sorted(word_counts)[len(word_counts) // 2]
    for option, words in zip(draft.options, word_counts):
        if option.label != draft.correct_label and words <= 1 and median >= 4:
            failures.append((FailureCode.WEAK_DISTRACTOR,
                             f"one-word distractor {option.label} among detailed options"))
    framing = " ".join([draft.stem] + [o.text for o in draft.options])
    for pattern in memory_patterns:
        match = pattern.search(framing)
        if match:
            failures.append((FailureCode.COURSE_MEMORY, f"course-memory framing: '{match.group(0)}'"))
            break
    stem = draft.stem.strip()
    if len(stem.split()) < 5 or not ("?" in stem or stem.endswith((":", "…", "_", "..."))):
        failures.append((FailureCode.FLAWED_STEM, "stem is not a complete question"))

    refs = [r.strip() for r in re.split(r"[,;]", draft.source_ref) if r.strip()]
    unknown = [r for r in refs if r not in sources]
    if not refs or unknown:
        failures.append((FailureCode.SOURCE_EXCERPT,
                         f"source_ref '{draft.source_ref}' is not one of this family's sections"))
    else:                                       # one or more cited sections
        cited = " ".join(sources[r].render() for r in refs)
        score = fuzz.partial_ratio(_norm(draft.source_excerpt, False), _norm(cited, False)) / 100
        if score < grounding_threshold:
            failures.append((FailureCode.SOURCE_EXCERPT,
                             f"source_excerpt not found in {draft.source_ref} ({score:.2f})"))

    wrong = check_arithmetic(_calculation_text(draft))
    if wrong:
        failures.append((FailureCode.INCORRECT_CALCULATION, f"arithmetic error: {wrong[0]}"))
    return failures


def check_variant(draft: QuestionDraft, earlier: list[QuestionDraft]) -> list[tuple[FailureCode, str]]:
    """Versions of one family must be genuinely different instances (spec.variant_policy)."""
    failures = []
    stem, correct = _norm(draft.stem), _norm(draft.correct_text())
    options = {_norm(o.text) for o in draft.options}
    for other in earlier:
        other_stem = _norm(other.stem)
        if stem == other_stem:
            reason = "same stem with only numbers changed"
        elif options == {_norm(o.text) for o in other.options} \
                and fuzz.ratio(stem, other_stem) >= 90:
            reason = "same question with options reordered"
        elif fuzz.token_set_ratio(stem, other_stem) >= 88 \
                and fuzz.token_set_ratio(correct, _norm(other.correct_text())) >= 80:
            reason = "same question reworded or with a renamed element"
        else:
            continue
        failures.append((FailureCode.VARIANT_TOO_SIMILAR, reason))
        break
    return failures


class AcceptedPositionBalancer(AnswerPositionBalancer):
    """Moves each new draft's key to the position least used by the pool's ACCEPTED
    questions (ties broken by a seeded RNG), so rejected drafts never skew the balance.
    Only the order changes; option text is never altered."""

    def __init__(self, seed: str, accepted_positions: Callable[[], Counter]) -> None:
        super().__init__(seed=seed)
        self._accepted_positions = accepted_positions

    def _next_target(self, n_options: int) -> int:
        counts = self._accepted_positions()
        low = min(counts.get(LABELS[i], 0) for i in range(n_options))
        return self._rng.choice([i for i in range(n_options) if counts.get(LABELS[i], 0) == low])


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------


@dataclass
class AuthoringContext:
    spec: AssessmentSpec
    settings: Settings
    client: LLMClient
    bundle: SourceBundle
    scope: ScopeArtifact
    metrics: AuthoringMetrics
    judge: Callable[[dict, dict], bool] | None = None
    accepted: list[AcceptedQuestion] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    balancers: dict[str, AcceptedPositionBalancer] = field(default_factory=dict)
    # Key positions of drafts still in progress, per pool: counted with the accepted
    # positions so families running in parallel do not all pick the same position.
    pending_positions: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    balance_lock: threading.Lock = field(default_factory=threading.Lock)
    templates: dict[str, str] = field(default_factory=dict)
    memory_patterns: list[re.Pattern] = field(default_factory=list)
    # Phase 3 objective analysis (objective id → LearningObjective), for difficulty evidence.
    objectives: dict[str, Any] = field(default_factory=dict)
    # family id → rejected attempts of its earlier version slots (fed to later versions)
    family_rejections: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))

    def template(self, name: str) -> str:
        if name not in self.templates:
            self.templates[name] = (Path(self.settings.prompts_dir) / name).read_text(encoding="utf-8")
        return self.templates[name]


def _family_sources(ctx: AuthoringContext, family: FamilySlot) -> dict[str, SourceSection]:
    """The family's in-scope source sections — only what generation may use."""
    wanted = list(dict.fromkeys(family.source_refs + family.scope_refs))
    allowed = {s.id: s for s in generation_sections(ctx.bundle, ctx.scope)}
    return {sid: allowed[sid] for sid in wanted if sid in allowed}


def _source_text(sources: dict[str, SourceSection]) -> str:
    return "\n\n".join(s.render() for s in sources.values())


def _difficulty_definitions(spec: AssessmentSpec) -> str:
    return "\n".join(f"- {d.id}: {d.description}" for d in spec.difficulty_levels)


def _pool_rules(spec: AssessmentSpec, family: FamilySlot) -> str:
    rules = [f"- {r}: {spec.rules[r].prompt or spec.rules[r].description}" for r in family.rules]
    return "\n".join(rules) or "- (none)"


def _render_question(draft: QuestionDraft) -> str:
    options = "\n".join(f"{o.label}. {o.text}" for o in draft.options)
    return (f"Stem: {draft.stem}\n{options}\nKey: {draft.correct_label}\n"
            f"Explanation: {draft.explanation}\n"
            f"Cited source [{draft.source_ref}]: {draft.source_excerpt}")


def difficulty_evidence(ctx: AuthoringContext, family: FamilySlot) -> str | None:
    """The analysis evidence that this family's objective supports its difficulty."""
    objective = ctx.objectives.get(family.objective_id or "")
    evidence = getattr(objective, "difficulty_evidence", {}) or {}
    return evidence.get(family.difficulty)


def _evidence_block(ctx: AuthoringContext, family: FamilySlot) -> str:
    evidence = difficulty_evidence(ctx, family)
    if not evidence:
        return ("Difficulty evidence: none recorded for this objective — rely on the level "
                "definition above.")
    objective = ctx.objectives[family.objective_id]
    reach = getattr(objective, "cognitive_level", None)
    return (f"Why this objective supports {family.difficulty} (from the source analysis — "
            f"guidance, not a question template): {evidence}"
            + (f"\nHighest reasoning level the source supports for it: {reach}." if reach else "")
            + "\nUse the supplied difficulty evidence to construct a question whose reasoning "
              "genuinely reaches the requested difficulty. Do not artificially increase difficulty "
              "by adding irrelevant complexity. Write a natural question for this subject.")


def _taught_block(ctx: AuthoringContext, family: FamilySlot) -> str:
    """What the source states explicitly vs what may only be derived (Phase 3 analysis)."""
    objective = ctx.objectives.get(family.objective_id or "")
    taught = list(getattr(objective, "taught", []) or [])
    derived = list(getattr(objective, "derived", []) or [])
    uncertain = list(getattr(objective, "uncertain", []) or [])
    unsupported = list(getattr(objective, "unsupported", []) or [])
    if not (taught or derived or uncertain or unsupported):
        return ("Taught vs derived: not recorded for this objective — use only what the source "
                "material above states, and derive anything else explicitly in the solution.")
    lines = ["Stated explicitly in the source (may be used as taught):"]
    lines += [f"- {t}" for t in taught] or ["- (none recorded)"]
    if derived:
        lines.append("NOT stated in the source but derivable — use only if you derive it in the "
                     "solution from what the source states and the stem's assumptions:")
        lines += [f"- {d}" for d in derived]
    if uncertain:
        lines.append("Only partly supported by the source — do not rely on these unless the "
                     "source material above confirms them:")
        lines += [f"- {u}" for u in uncertain]
    if unsupported:
        lines.append("NOT supported by the source — do not use:")
        lines += [f"- {u}" for u in unsupported]
    lines.append("Any other formula or rule is outside knowledge: the question, key and "
                 "explanation must not depend on it or present it as taught.")
    return "\n".join(lines)


def _difficulty_description(spec: AssessmentSpec, level: str) -> str:
    return next((d.description for d in spec.difficulty_levels if d.id == level), level)


# ---------------------------------------------------------------------------
# LLM steps
# ---------------------------------------------------------------------------


def _cache_split(prompt: str, marker: str = "</source_material>") -> str | None:
    end = prompt.find(marker)
    return prompt[: end + len(marker)] if end >= 0 else None


def _generate(ctx: AuthoringContext, family: FamilySlot, version_index: int,
              sources: dict[str, SourceSection], earlier: list[QuestionDraft],
              rejected: list[str]) -> QuestionDraft:
    spec, settings = ctx.spec, ctx.settings
    policy = spec.variant_policy
    variant_block = _variant_block(ctx, family, version_index, earlier)
    with ctx.lock:
        others = [_describe(q) for q in ctx.accepted if q.objective_id == family.objective_id
                  and q.family_id != family.family_id][:6]
    avoid = ""
    if rejected or others:
        lines = [f"- REJECTED: {r}" for r in rejected[-5:]]
        lines += [f"- ALREADY ASSESSED for this objective: {s}" for s in others]
        avoid = ("\n<do_not_repeat>\nFor rejected attempts, fix the stated problem or take a "
                 "different angle. Questions already assessing this objective are listed so you test "
                 "a DIFFERENT specific point of it, or the same point in a genuinely different "
                 "situation — never the same scenario template with new numbers or names:\n"
                 + "\n".join(lines) + "\n</do_not_repeat>\n")
    version = family.variants[version_index]
    prompt = (ctx.template("family_generator.txt")
              .replace("{num_options}", str(settings.num_options))
              .replace("{labels}", ", ".join(LABELS[:settings.num_options]))
              .replace("{spec_writing_rules}",
                       "\n".join(f"- {r}" for r in spec.writing_rules + spec.distractor_rules))
              .replace("{spec_scope_rules}", "\n".join(f"- {r}" for r in spec.scope_rules))
              .replace("{difficulty_definitions}", _difficulty_definitions(spec))
              .replace("{source}", _source_text(sources))
              .replace("{objective_id}", family.objective_id or "")
              .replace("{objective}", family.objective or "")
              .replace("{topic}", family.topic or "")
              .replace("{difficulty_description}", _difficulty_description(spec, family.difficulty))
              .replace("{difficulty_evidence}", _evidence_block(ctx, family))
              .replace("{taught_block}", _taught_block(ctx, family))
              .replace("{difficulty}", family.difficulty)
              .replace("{pool_rules}", _pool_rules(spec, family))
              .replace("{pool}", family.pool).replace("{unit}", family.unit)
              .replace("{segment}", family.segment or "-")
              .replace("{version_number}", str(version_index + 1))
              .replace("{version_total}", str(len(family.variants)))
              .replace("{version}", version.version)
              .replace("{variant_block}", variant_block).replace("{avoid_block}", avoid))
    try:
        # One question per call: the small per-question budget (not max_tokens, sized for
        # whole batches) also keeps the scaled request timeout short.
        draft, usage = ctx.client.call(prompt=prompt, response_model=QuestionDraft,
                                       temperature=settings.temperature,
                                       model=settings.resolved_generator_model(),
                                       max_tokens=settings.critic_max_tokens,
                                       cache_prefix=_cache_split(prompt))
    except Exception as exc:
        ctx.metrics.usage("generate", usage_from_error(exc, settings.resolved_generator_model()))
        raise
    ctx.metrics.usage("generate", usage)
    return draft


def _variant_block(ctx: AuthoringContext, family: FamilySlot, version_index: int,
                   earlier: list[QuestionDraft]) -> str:
    """For versions after the first: the family invariant, the accepted versions with the
    angle each used, what was already rejected for this family, and what must change."""
    if version_index == 0:
        return ""
    spec, policy = ctx.spec, ctx.spec.variant_policy
    version = family.variants[version_index].version
    invariant = (
        "\n<family_invariant>\nIdentical for every version of this family — do not change:\n"
        f"- Learning objective ({family.objective_id}): {family.objective}\n"
        f"- Concept / topic: {family.topic or '-'}\n"
        f"- Difficulty: {family.difficulty}\n"
        f"- Source scope: {', '.join(family.source_refs + family.scope_refs) or '-'}\n"
        "</family_invariant>\n")
    accepted = ""
    if earlier:
        accepted = ("\n<earlier_versions>\nAccepted versions of this family:\n\n" + "\n\n".join(
            f"[{family.variants[i].version}] angle: {d.variant_angle or '-'}; "
            f"concept tested: {d.concept_tested or '-'}\n{_render_question(d)}"
            for i, d in enumerate(earlier)) + "\n</earlier_versions>\n")
    with ctx.lock:
        tried = list(ctx.family_rejections.get(family.family_id, []))[-6:]
    rejected = ("\n<rejected_for_this_family>\nAttempts already rejected for earlier versions of "
                "this family — do not repeat them:\n" + "\n".join(f"- {r}" for r in tried)
                + "\n</rejected_for_this_family>\n") if tried else ""
    requirements = (
        f"\n<variant_requirements>\nWrite version {version} as a GENUINELY DIFFERENT instance of "
        "the same objective, concept, source scope and difficulty. Change the assessment angle, "
        "the scenario, the application, or the reasoning path the student must follow — choose "
        "one that no accepted version above already uses.\n"
        f"Ways to differ: {', '.join(policy.vary_one_of)}.\n"
        f"Rejected automatically (not a new version): {', '.join(policy.insufficient)}; "
        "changing only numbers or values, only names, components or units, only the order of "
        "the options, or only the wording.\n"
        + "".join(f"- {r}\n" for r in spec.variant_rules)
        + "Decide the angle first, then write the question. In variant_angle, name the angle "
          "and say how this version differs from each accepted version.\n</variant_requirements>\n")
    return invariant + accepted + rejected + requirements


def _critique(ctx: AuthoringContext, family: FamilySlot, sources: dict[str, SourceSection],
              draft: QuestionDraft, earlier: list[QuestionDraft]) -> FamilyCritique:
    spec, settings = ctx.spec, ctx.settings
    earlier_block = ""
    if earlier:
        earlier_block = ("\n<earlier_versions>\nEarlier accepted versions of this family (judge "
                         "variant_valid against them):\n"
                         + "\n\n".join(_render_question(d) for d in earlier)
                         + "\n</earlier_versions>\n")
    prompt = (ctx.template("family_critic.txt")
              .replace("{failure_codes}", ", ".join(c.value for c in FailureCode))
              .replace("{difficulty_definitions}", _difficulty_definitions(spec))
              .replace("{source}", _source_text(sources))
              .replace("{objective}", family.objective or "")
              .replace("{difficulty_description}", _difficulty_description(spec, family.difficulty))
              .replace("{difficulty}", family.difficulty)
              .replace("{pool_rules}", _pool_rules(spec, family))
              .replace("{earlier_versions}", earlier_block)
              .replace("{question}", _render_question(draft)))
    last_error: Exception | None = None
    for _attempt in range(settings.critic_max_retries + 1):
        try:
            critique, usage = ctx.client.call(prompt=prompt, response_model=FamilyCritique,
                                              temperature=settings.critic_temperature,
                                              model=settings.resolved_critic_model(),
                                              max_tokens=settings.critic_max_tokens,
                                              cache_prefix=_cache_split(prompt))
            ctx.metrics.usage("critic", usage)
            ctx.metrics.count("critic_calls")
            return critique
        except Exception as exc:  # noqa: BLE001 — retried, then the slot fails in isolation
            ctx.metrics.usage("critic", usage_from_error(exc, settings.resolved_critic_model()))
            ctx.metrics.count("api_errors")
            last_error = exc
    raise RuntimeError(f"critic unavailable after {settings.critic_max_retries + 1} "
                       f"attempt(s): {last_error}")


def _repair(ctx: AuthoringContext, sources: dict[str, SourceSection], draft: QuestionDraft,
            codes: set[FailureCode], details: list[str] = ()) -> QuestionDraft:
    # Length is never fixed here (that would pad distractors): a separate shortening
    # repair handles it once it is the only remaining problem.
    instructions = "\n".join(f"- {REPAIR_INSTRUCTIONS[c]}" for c in sorted(codes, key=lambda c: c.value)
                             if c in REPAIR_INSTRUCTIONS and c is not FailureCode.LENGTH_IMBALANCE)
    details = [d for d in details if "median distractor length" not in d]
    if details:                                # the measured problem
        instructions += "\nProblems found:\n" + "\n".join(f"- {d}" for d in details)
    prompt = (ctx.template("family_repair.txt")
              .replace("{instructions}", instructions)
              .replace("{source}", _source_text(sources))
              .replace("{question}", draft.model_dump_json(indent=2)))
    try:
        repaired, usage = ctx.client.call(prompt=prompt, response_model=QuestionDraft,
                                          temperature=0.2, model=ctx.settings.resolved_critic_model(),
                                          max_tokens=ctx.settings.critic_max_tokens)
    except Exception as exc:
        ctx.metrics.usage("repair", usage_from_error(exc, ctx.settings.resolved_critic_model()))
        raise
    ctx.metrics.usage("repair", usage)
    return repaired


def _shorten_correct_option(ctx: AuthoringContext, sources: dict[str, SourceSection],
                            draft: QuestionDraft, details: list[str]) -> QuestionDraft:
    """Correct-option shortening repair (answer-length imbalance only)."""
    prompt = (ctx.template("family_length_repair.txt")
              .replace("{details}", "\n".join(d for d in details if "length" in d) or
                       "The correct option is noticeably longer than the distractors.")
              .replace("{source}", _source_text(sources))
              .replace("{question}", draft.model_dump_json(indent=2)))
    try:
        repaired, usage = ctx.client.call(prompt=prompt, response_model=QuestionDraft,
                                          temperature=0.0, model=ctx.settings.resolved_critic_model(),
                                          max_tokens=ctx.settings.critic_max_tokens)
    except Exception as exc:
        ctx.metrics.usage("repair", usage_from_error(exc, ctx.settings.resolved_critic_model()))
        raise
    ctx.metrics.usage("repair", usage)
    return repaired


_NEGATIONS = {"not", "no", "never", "none", "cannot", "can't", "won't", "isn't", "aren't",
              "doesn't", "don't", "without", "except", "only", "neither", "nor"}
_FILLER = {"a", "an", "the", "be", "to", "is", "are", "do", "does", "any", "all", "at"}


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+(?:'[a-z]+)?", text.lower())


def _negated(text: str) -> Counter:
    """(negation, the word it governs) pairs, e.g. 'does not stop' → ('not', 'stop')."""
    words = _words(text)
    pairs: Counter = Counter()
    for i, word in enumerate(words):
        if word in _NEGATIONS:
            head = next((w for w in words[i + 1:] if w not in _FILLER), "")
            pairs[(word, head)] += 1
    return pairs


def shortening_problem(original: QuestionDraft, repaired: QuestionDraft) -> str | None:
    """Why a correct-option shortening is unsafe, or None. Only the correct option's text
    may change; it must get shorter, keep every number, add at most one new content word,
    never negate or qualify anything new, and drop a negation/qualifier only together with
    what it governs (removing a whole clause). Meaning, correctness and ambiguity are then
    judged again by the full check sequence, Critic included."""
    def same(a: str, b: str) -> bool:
        return " ".join(a.split()).lower() == " ".join(b.split()).lower()

    if not same(original.stem, repaired.stem):
        return "shortening changed the stem"
    if repaired.correct_label != original.correct_label or \
            [o.label for o in repaired.options] != [o.label for o in original.options]:
        return "shortening changed the key or the option labels"
    for before, after in zip(original.options, repaired.options):
        if before.label != original.correct_label and not same(before.text, after.text):
            return f"shortening changed distractor {before.label}"
    for name in ("explanation", "solution", "result", "source_excerpt", "source_ref"):
        if not same(getattr(original, name), getattr(repaired, name)):
            return f"shortening changed the {name.replace('_', ' ')}"
    old, new = original.correct_text(), repaired.correct_text()
    if len(new.split()) >= len(old.split()):
        return "correct option was not shortened"
    if Counter(re.findall(r"\d+(?:\.\d+)?", old)) != Counter(re.findall(r"\d+(?:\.\d+)?", new)):
        return "shortening changed a value in the correct option"
    old_pairs, new_pairs = _negated(old), _negated(new)
    if new_pairs - old_pairs:
        return "shortening changed a negation or qualifier"
    new_words = set(_words(new))
    if any(head in new_words for _neg, head in (old_pairs - new_pairs)):
        return "shortening removed a negation or qualifier but kept what it qualified"
    known =set(re.findall(r"[a-z]{4,}", (old + " " + original.stem).lower()))
    added = set(re.findall(r"[a-z]{4,}", new.lower())) - known
    if len(added) > 1:
        return f"shortening added new content ({', '.join(sorted(added))})"
    return None


def _repair_kept_contract(original: QuestionDraft, repaired: QuestionDraft,
                          codes: set[FailureCode]) -> str | None:
    """A repair may not change the stem, the key or (unless rephrasing it) the correct option."""
    if _norm(repaired.stem, False) != _norm(original.stem, False):
        return "repair changed the stem"
    if repaired.correct_label != original.correct_label:
        return "repair changed the key"
    if FailureCode.MINOR_PHRASING not in codes and \
            _norm(repaired.correct_text(), False) != _norm(original.correct_text(), False):
        return "repair changed the correct option"
    return None


# ---------------------------------------------------------------------------
# Duplicates
# ---------------------------------------------------------------------------


def _as_similarity_dict(stem: str, options: list, correct_label: str, concept: str) -> dict:
    return {"question": stem, "concept_tested": concept,
            "options": [{"text": o["text"] if isinstance(o, dict) else o.text,
                         "is_correct": (o["label"] if isinstance(o, dict) else o.label) == correct_label}
                        for o in options]}


def _dedup_pool(ctx: AuthoringContext, family: FamilySlot,
                existing: list[AcceptedQuestion]) -> list[AcceptedQuestion]:
    policy = ctx.spec.pool(family.pool).dedup
    against = ({p.tag for p in ctx.spec.question_pools} if policy.against_pools == "all"
               else set() if policy.against_pools == "none" else set(policy.against_pools))
    return [q for q in existing if q.family_id != family.family_id
            and ((q.pool == family.pool and policy.within_pool) or q.pool in against - {family.pool})]


class AssessmentPointVerdict(BaseModel):
    same_assessment_point: bool = Field(description="True only if a student who answered one "
                                                    "could answer the other from memory of it.")
    reason: str = Field(description="One short sentence.")


def _judge_text(q: dict) -> str:
    return "\n".join(filter(None, [
        f"Learning objective: {q['objective']}" if q.get("objective") else "",
        f"Concept tested: {q['concept_tested']}" if q.get("concept_tested") else "",
        f"Question: {q['question']}",
        "Options: " + " | ".join(o["text"] for o in q["options"]),
        "Correct answer: " + next((o["text"] for o in q["options"] if o["is_correct"]), "")]))


def make_assessment_point_judge(client: LLMClient, settings: Settings,
                                on_usage: Callable[[TokenUsage], None] | None = None
                                ) -> Callable[[dict, dict], bool]:
    """judge(a, b) -> True when the two questions test the same narrow assessment point.
    One small call per new pair, cached; a failed call never blocks a question."""
    template = (Path(settings.prompts_dir) / "assessment_point_judge.txt").read_text(encoding="utf-8")
    cache: dict[tuple[str, str], bool] = {}
    lock = threading.Lock()

    def judge(a: dict, b: dict) -> bool:
        key = tuple(sorted((a["question"], b["question"])))
        with lock:
            if key in cache:
                return cache[key]
        prompt = template.replace("{a}", _judge_text(a)).replace("{b}", _judge_text(b))
        model = settings.resolved_critic_model()
        try:
            verdict, usage = client.call(prompt=prompt, response_model=AssessmentPointVerdict,
                                         temperature=0.0, model=model, max_tokens=400)
        except Exception as exc:  # noqa: BLE001
            if on_usage is not None:
                on_usage(usage_from_error(exc, model))
            return False
        if on_usage is not None:
            on_usage(usage)
        with lock:
            cache[key] = verdict.same_assessment_point
        return verdict.same_assessment_point

    return judge


def same_instance(stem_a: str, options_a: list[str], stem_b: str, options_b: list[str]) -> str | None:
    """The same question instance: stem identical apart from numbers (or near-verbatim),
    or the same option set reordered under a near-identical stem."""
    a, b = _norm(stem_a), _norm(stem_b)
    if a == b or fuzz.ratio(a, b) >= 95:
        return "same question with only numbers or a few words changed"
    if {_norm(o) for o in options_a} == {_norm(o) for o in options_b} and fuzz.ratio(a, b) >= 90:
        return "same question with the options reordered"
    return None


def _check_duplicates(ctx: AuthoringContext, family: FamilySlot, draft: QuestionDraft,
                      semantic: bool, existing: list[AcceptedQuestion]
                      ) -> list[tuple[FailureCode, str]]:
    """Duplicate = same narrow assessment point (see module docstring); same objective alone is not."""
    rules = ctx.settings.duplicate_detection
    if not rules.enabled:
        return []
    pool = _dedup_pool(ctx, family, existing)
    texts = [o.text for o in draft.options]
    for other in pool:
        reason = same_instance(draft.stem, texts, other.stem, [o["text"] for o in other.options])
        if reason:
            ctx.metrics.count("duplicate_definite")
            return [(FailureCode.DUPLICATE_QUESTION,
                     f"{reason} — {other.question_id}: {_describe(other)}")]
    if not semantic:
        return []
    candidate = _as_similarity_dict(draft.stem, draft.options, draft.correct_label,
                                    draft.concept_tested) | {"objective": family.objective}
    look_alikes = []
    for other in pool:
        other_dict = _as_similarity_dict(other.stem, other.options, other.correct_label,
                                         other.concept_tested) | {"objective": other.objective}
        wording = find_near_duplicate(candidate, [other_dict], rules)[0] is not None
        overlap = concept_overlap(candidate, other_dict) if rules.concept_check else 0.0
        if wording or overlap >= rules.concept_overlap_threshold:
            look_alikes.append((wording, overlap, other, other_dict))
    look_alikes.sort(key=lambda item: (item[0], item[1]), reverse=True)
    judge = ctx.judge if rules.llm_judge else None
    if judge is not None:
        for _wording, _overlap, other, other_dict in look_alikes[: rules.max_judge_calls_per_question]:
            ctx.metrics.count("duplicate_judged")
            if judge(candidate, other_dict):
                return [(FailureCode.DUPLICATE_QUESTION,
                         f"tests the same narrow point as {other.question_id}: {_describe(other)}")]
        return []
    for wording, overlap, other, _d in look_alikes:            # no judge: legacy rule
        if other.objective_id != family.objective_id and (
                wording or overlap >= rules.concept_overlap_definite):
            return [(FailureCode.DUPLICATE_QUESTION,
                     f"assesses the same thing as {other.question_id}: {_describe(other)}")]
    return []


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


def _key(q: AcceptedQuestion) -> str:
    return f"{q.pool}:{q.question_id}"


def _describe(q: AcceptedQuestion) -> str:
    """Short stem + answer of an accepted question, for do-not-repeat feedback."""
    answer = next((o["text"] for o in q.options if o["is_correct"]), "")
    return f"\"{' '.join(q.stem.split())[:140]}\" (answer: {answer[:80]})"


class _Rejections(list):
    """A slot's rejection summaries (fed back to the Generator) plus, in .drafts, each
    rejected draft in full with its codes and reasons — kept for diagnosis and review."""

    def __init__(self) -> None:
        super().__init__()
        self.drafts: list[dict] = []

    def add(self, draft: QuestionDraft, codes: set[FailureCode], details: list[str]) -> None:
        self.append(_summarise_rejection(draft, codes, details))
        self.drafts.append({"codes": sorted(c.value for c in codes),
                            "reasons": [d[:600] for d in details[:3]],
                            "draft": draft.model_dump()})


def _summarise_rejection(draft: QuestionDraft, codes: set[FailureCode], details: list[str]) -> str:
    stem = " ".join(draft.stem.split())[:140]
    reason = "; ".join(d[:300] for d in details[:2]) or ", ".join(sorted(c.value for c in codes))
    answer = " ".join(draft.correct_text().split())[:80]
    angle = f"; angle: {' '.join(draft.variant_angle.split())[:80]}" \
        if draft.variant_angle and draft.variant_angle != "primary" else ""
    codes_text = ", ".join(sorted(c.value for c in codes))
    return f"\"{stem}\" (answer: {answer}{angle}) — [{codes_text}] {reason}"


def _evaluate(ctx: AuthoringContext, family: FamilySlot, sources: dict[str, SourceSection],
              draft: QuestionDraft, earlier: list[QuestionDraft], checked: set[str] | None = None
              ) -> tuple[set[FailureCode], list[str], FamilyCritique | None]:
    """Full check sequence: deterministic → variant → duplicates → Critic."""
    ctx.metrics.count("evaluations")
    deterministic = check_draft(draft, num_options=ctx.settings.num_options, sources=sources,
                                grounding_threshold=ctx.settings.source_grounding_threshold,
                                memory_patterns=ctx.memory_patterns)
    arithmetic = verify_arithmetic(_calculation_text(draft))
    ctx.metrics.count("arithmetic_verified", len(arithmetic.verified))
    ctx.metrics.count("arithmetic_unverified", len(arithmetic.unverified))
    if earlier:
        ctx.metrics.count("variant_evaluations")
        variant = check_variant(draft, earlier)
        if variant:
            ctx.metrics.count("variant_failed")
        deterministic += variant
    if deterministic:
        ctx.metrics.count("deterministic_failed")
        ctx.metrics.failures("deterministic", [c for c, _m in deterministic])
        return {c for c, _m in deterministic}, [m for _c, m in deterministic], None
    with ctx.lock:
        snapshot = list(ctx.accepted)
    if checked is not None:
        checked.clear()
        checked.update(_key(q) for q in snapshot)
    duplicate = _check_duplicates(ctx, family, draft, semantic=True, existing=snapshot)
    if duplicate:
        ctx.metrics.count("duplicate_failed")
        ctx.metrics.failures("deterministic", [c for c, _m in duplicate])
        return {c for c, _m in duplicate}, [m for _c, m in duplicate], None
    critique = _critique(ctx, family, sources, draft, earlier)
    codes = decide_critique(critique, draft.correct_label, is_variant=bool(earlier))
    if codes:
        ctx.metrics.failures("critic", codes)
        if FailureCode.VARIANT_TOO_SIMILAR in codes:
            ctx.metrics.count("variant_failed")
    else:
        ctx.metrics.count("critic_passes")
    return codes, [critique.rationale] if codes else [], critique


def _accepted_positions(ctx: AuthoringContext, pool: str) -> Counter:
    with ctx.lock:
        return Counter(q.correct_label for q in ctx.accepted if q.pool == pool)             + ctx.pending_positions[pool]


class _PositionHold:
    """The key position this slot's current draft occupies until it is accepted or dropped."""

    def __init__(self, ctx: AuthoringContext, pool: str) -> None:
        self.ctx, self.pool, self.label = ctx, pool, None

    def set(self, label: str | None) -> None:
        with self.ctx.lock:
            self.set_locked(label)

    def set_locked(self, label: str | None) -> None:
        """Caller holds ctx.lock (used at commit: accepted and released in one step)."""
        if self.label is not None:
            self.ctx.pending_positions[self.pool][self.label] -= 1
        if label is not None:
            self.ctx.pending_positions[self.pool][label] += 1
        self.label = label


def author_version(ctx: AuthoringContext, family: FamilySlot, version_index: int,
                   sources: dict[str, SourceSection], earlier: list[QuestionDraft]
                   ) -> tuple[AcceptedQuestion | None, FailedSlot | None, QuestionDraft | None]:
    """One slot (family × version) through generate → check → repair/regenerate."""
    hold = _PositionHold(ctx, family.pool)
    try:
        result = _author_version(ctx, family, version_index, sources, earlier, hold)
    finally:
        hold.set(None)
    question, failure, _draft = result
    history = (question.rejected_attempts if question is not None
               else failure.rejected_attempts if failure is not None else [])
    if history:
        with ctx.lock:
            ctx.family_rejections[family.family_id].extend(
                f"[{family.variants[version_index].version}] {r}" for r in history)
    return result


def _author_version(ctx: AuthoringContext, family: FamilySlot, version_index: int,
                    sources: dict[str, SourceSection], earlier: list[QuestionDraft],
                    hold: _PositionHold
                    ) -> tuple[AcceptedQuestion | None, FailedSlot | None, QuestionDraft | None]:
    settings = ctx.settings
    version = family.variants[version_index]
    rejected = _Rejections()
    last_codes: set[FailureCode] = set()
    repairs_total = 0
    with ctx.lock:
        balancer = ctx.balancers.setdefault(family.pool, AcceptedPositionBalancer(
            family.pool, lambda: _accepted_positions(ctx, family.pool)))
    for attempt in range(1, settings.generation_max_attempts + 1):
        if attempt > 1:
            ctx.metrics.count("regenerations")
        try:
            draft = _generate(ctx, family, version_index, sources, earlier, rejected)
        except Exception as exc:  # noqa: BLE001 — malformed output / API failure: next attempt
            ctx.metrics.count("api_errors")
            rejected.append(f"(generation failed: {type(exc).__name__})")
            last_codes = {FailureCode.STRUCTURE}
            continue
        ctx.metrics.count("generated")
        if len(draft.options) == settings.num_options and draft.correct_label in \
                [o.label for o in draft.options] and \
                [o.label for o in draft.options] == list(LABELS[:settings.num_options]):
            with ctx.balance_lock:                  # pick and reserve atomically
                hold.set(None)
                draft = mcq_as_draft(balancer.apply(draft_as_mcq(draft)), draft)
                hold.set(draft.correct_label)
        repairs = 0
        length_repairs = 0
        after_length_repair = False
        while True:
            try:
                checked: set[str] = set()
                codes, details, critique = _evaluate(ctx, family, sources, draft, earlier, checked)
            except RuntimeError as exc:                       # critic unavailable
                ctx.metrics.count("failed_slots")
                ctx.metrics.count("failed_cause:critic_unavailable")
                return None, FailedSlot(question_id=version.question_id, family_id=family.family_id,
                                        version=version.version, pool=family.pool,
                                        reason=str(exc), attempts=attempt,
                                        rejected_attempts=rejected,
                                        rejected_drafts=rejected.drafts), None
            last_codes = codes
            if after_length_repair and not codes:
                ctx.metrics.count("correct_option_repairs_successful")
            after_length_repair = False
            if codes:
                log.info("authoring_rejected", question_id=version.question_id, attempt=attempt,
                         stage="critic" if critique else "checks",
                         codes=sorted(c.value for c in codes), details=details[:3])
            action = route(codes)
            if codes == {FailureCode.LENGTH_IMBALANCE} and \
                    length_repairs < settings.generation_max_length_repairs:
                length_repairs += 1
                repairs_total += 1
                ctx.metrics.count("correct_option_repairs")
                try:
                    shortened = _shorten_correct_option(ctx, sources, draft, details)
                except Exception:  # noqa: BLE001
                    ctx.metrics.count("api_errors")
                    shortened = None
                unsafe = "shortening failed" if shortened is None \
                    else shortening_problem(draft, shortened)
                if unsafe:
                    ctx.metrics.count("correct_option_repairs_unsafe")
                    rejected.add(draft, codes, [unsafe])
                    _count_regeneration_cause(ctx, codes, attempt)
                    break
                draft = shortened                   # full re-check, Critic included
                after_length_repair = True
                continue
            if action == "accept":
                accepted = _commit(ctx, family, version_index, draft, critique, sources,
                                   attempt, repairs_total, hold, checked, rejected)
                if accepted is not None:
                    return accepted, None, draft
                last_codes = {FailureCode.DUPLICATE_QUESTION}
                rejected.add(draft, last_codes, ["duplicate at commit"])
                _count_regeneration_cause(ctx, last_codes, attempt)
                break
            if action == "repair" and repairs < settings.generation_max_repairs:
                repairs += 1
                repairs_total += 1
                ctx.metrics.count("repairs")
                try:
                    repaired = _repair(ctx, sources, draft, codes, details)
                except Exception:  # noqa: BLE001
                    ctx.metrics.count("api_errors")
                    rejected.add(draft, codes, details)
                    break
                broken = _repair_kept_contract(draft, repaired, codes)
                if broken:
                    rejected.add(draft, codes, [broken])
                    last_codes = codes
                    _count_regeneration_cause(ctx, codes, attempt)
                    break
                draft = repaired                    # full re-check on the next loop
                continue
            rejected.add(draft, codes, details)
            _count_regeneration_cause(ctx, codes, attempt)
            break
    ctx.metrics.count("failed_slots")
    for code in last_codes:
        ctx.metrics.count(f"failed_cause:{code.value}")
    reason = f"retry budget exhausted ({settings.generation_max_attempts} generation attempt(s))"
    if FailureCode.VARIANT_TOO_SIMILAR in last_codes:
        reason += (": no genuinely different version was produced — the accepted versions may "
                   "already cover this objective's distinct angles")
    return None, FailedSlot(
        question_id=version.question_id, family_id=family.family_id, version=version.version,
        pool=family.pool, reason=reason,
        last_failure_codes=sorted(c.value for c in last_codes),
        attempts=settings.generation_max_attempts, rejected_attempts=rejected,
        rejected_drafts=rejected.drafts), None


def _arithmetic_record(draft: QuestionDraft) -> dict[str, Any]:
    report = verify_arithmetic(_calculation_text(draft))
    return {"verified": len(report.verified), "unverified": report.unverified}         if report.verified or report.unverified else {}


def _count_regeneration_cause(ctx: AuthoringContext, codes: set[FailureCode], attempt: int) -> None:
    """Attribute a rejection that leads to a fresh generation to its failure codes."""
    if attempt < ctx.settings.generation_max_attempts:
        for code in codes:
            ctx.metrics.count(f"regenerate_cause:{code.value}")


def _commit(ctx: AuthoringContext, family: FamilySlot, version_index: int,
            draft: QuestionDraft, critique: FamilyCritique | None,
            sources: dict[str, SourceSection], attempt: int,
            repairs: int, hold: _PositionHold | None = None,
            checked: set[str] | None = None,
            rejected: list[str] | None = None) -> AcceptedQuestion | None:
    """Accept under the registry lock. Questions accepted concurrently since the
    evaluation snapshot get the full duplicate check (judge calls run outside the
    lock), repeated until no new question has arrived."""
    version = family.variants[version_index]
    path = ("after_regeneration" if attempt > 1 else "after_repair" if repairs else "first_pass")
    question = AcceptedQuestion(
        question_id=version.question_id, family_id=family.family_id, version=version.version,
        pool=family.pool, pool_code=family.pool_code, unit=family.unit, segment=family.segment,
        objective_id=family.objective_id or "", objective=family.objective or "",
        topic=family.topic, difficulty=family.difficulty, stem=draft.stem,
        options=[{"label": o.label, "text": o.text, "is_correct": o.label == draft.correct_label}
                 for o in draft.options],
        correct_label=draft.correct_label, explanation=draft.explanation,
        source_excerpt=draft.source_excerpt, source_ref=draft.source_ref,
        source_refs=family.source_refs, scope_refs=family.scope_refs,
        concept_tested=draft.concept_tested, variant_angle=draft.variant_angle,
        tags={**family.tags, "version": version.version}, attempts=attempt, repairs=repairs,
        path=path,
        critic=({"assessed_difficulty": critique.assessed_difficulty,
                 "defensible_answer_count": critique.defensible_answer_count,
                 "correctness": critique.correctness.value, "rationale": critique.rationale}
                if critique else {}),
        checks_passed=["deterministic", "variant", "duplicate", "critic"],
        difficulty_evidence=difficulty_evidence(ctx, family),
        rejected_attempts=list(rejected or []),
        rejected_drafts=list(getattr(rejected, "drafts", [])),
        arithmetic=_arithmetic_record(draft),
        solution=draft.solution, result=draft.result)
    checked = set(checked or ())
    while True:
        with ctx.lock:
            arrived = [q for q in ctx.accepted if _key(q) not in checked]
            if not arrived:
                ctx.accepted.append(question)
                if hold is not None:
                    hold.set_locked(None)
                break
        if _check_duplicates(ctx, family, draft, semantic=True, existing=arrived):
            ctx.metrics.count("duplicate_failed")
            return None
        checked.update(_key(q) for q in arrived)
    ctx.metrics.count("accepted")
    ctx.metrics.count(f"path:{path}")
    ctx.metrics.count(f"accepted_difficulty:{family.difficulty}")
    log.info("authoring_accepted", question_id=question.question_id, path=path)
    return question


def author_family(ctx: AuthoringContext, family: FamilySlot
                  ) -> tuple[list[AcceptedQuestion], list[FailedSlot]]:
    """All versions of one family, in order; earlier accepted versions anchor later ones."""
    accepted: list[AcceptedQuestion] = []
    failed: list[FailedSlot] = []
    sources = _family_sources(ctx, family)
    ctx.metrics.count("families")
    if difficulty_evidence(ctx, family):
        ctx.metrics.count("families_with_difficulty_evidence")
    if not family.objective_id or not sources:
        for version in family.variants:
            failed.append(FailedSlot(question_id=version.question_id, family_id=family.family_id,
                                     version=version.version, pool=family.pool,
                                     reason="family has no learning objective or no in-scope "
                                            "source (plan the blueprint with --analysis)"))
        ctx.metrics.count("failed_slots", len(failed))
        return accepted, failed
    earlier: list[QuestionDraft] = []
    for index in range(len(family.variants)):
        try:
            question, failure, draft = author_version(ctx, family, index, sources, earlier)
        except Exception as exc:  # noqa: BLE001 — isolate unexpected failures to this slot
            ctx.metrics.count("failed_slots")
            failure, question, draft = FailedSlot(
                question_id=family.variants[index].question_id, family_id=family.family_id,
                version=family.variants[index].version, pool=family.pool,
                reason=f"unexpected error: {type(exc).__name__}: {str(exc)[:200]}"), None, None
        if question is not None:
            accepted.append(question)
            earlier.append(draft)
        if failure is not None:
            failed.append(failure)
    return accepted, failed


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def select_families(blueprint: Blueprint, n: int) -> list[FamilySlot]:
    """Deterministic sample of n families: round-robin over pools, each pick taking
    the pool's next family of its least-sampled difficulty (covers pools,
    difficulties and versions)."""
    by_pool: dict[str, list[FamilySlot]] = defaultdict(list)
    for family in blueprint.families:
        by_pool[family.pool].append(family)
    chosen: list[FamilySlot] = []
    seen: Counter[str] = Counter()
    while len(chosen) < n and any(by_pool.values()):
        for pool in list(by_pool):
            if len(chosen) >= n or not by_pool[pool]:
                continue
            family = min(by_pool[pool], key=lambda f: (seen[f.difficulty], f.index))
            by_pool[pool].remove(family)
            seen[family.difficulty] += 1
            chosen.append(family)
    return chosen


def author_blueprint(
    blueprint: Blueprint,
    spec: AssessmentSpec,
    settings: Settings,
    client: LLMClient,
    bundle: SourceBundle,
    scope: ScopeArtifact,
    families: list[FamilySlot] | None = None,
    judge: Callable[[dict, dict], bool] | None = None,
    objectives: list | None = None,
) -> QuestionDataset:
    """Author every family (or *families*) of the blueprint into a QuestionDataset.

    objectives: the Phase 3 LearningObjectives (AnalysisArtifact.objectives); each
    family's Generator contract then carries its objective's difficulty evidence."""
    families = families if families is not None else blueprint.families
    metrics = AuthoringMetrics()
    metrics.count("slots_requested", sum(len(f.variants) for f in families))
    if judge is None and settings.duplicate_detection.llm_judge:
        judge = make_assessment_point_judge(client, settings,
                                            on_usage=lambda u: metrics.usage("dedup", u))
    ctx = AuthoringContext(
        spec=spec, settings=settings, client=client, bundle=bundle, scope=scope,
        metrics=metrics, judge=judge,
        memory_patterns=[re.compile(p, re.IGNORECASE)
                         for p in COURSE_MEMORY_PATTERNS + spec.course_memory_patterns],
        objectives={o.objective_id: o for o in objectives or []})
    questions: list[AcceptedQuestion] = []
    failed: list[FailedSlot] = []
    with ThreadPoolExecutor(max_workers=settings.critic_concurrency) as pool:
        for accepted, failures in pool.map(lambda f: author_family(ctx, f), families):
            questions += accepted
            failed += failures
    order = {f.family_id + f.pool: i for i, f in enumerate(families)}
    questions.sort(key=lambda q: (order.get(q.family_id + q.pool, 0), q.question_id))
    positions = {p: dict(sorted(Counter(q.correct_label for q in questions if q.pool == p).items()))
                 for p in sorted({q.pool for q in questions})}
    files = {bundle.reading_material.file: bundle.reading_material.sha256}
    if bundle.ppt is not None:
        files[bundle.ppt.file] = bundle.ppt.sha256
    return QuestionDataset(subject=spec.subject, module=spec.module,
                           blueprint_fingerprint=blueprint.fingerprint,
                           source_mode=bundle.source_mode, source_files=files,
                           questions=questions, failed_slots=failed, answer_positions=positions,
                           metrics=metrics.to_dict(settings))


# ---------------------------------------------------------------------------
# Human review
# ---------------------------------------------------------------------------

REVIEW_FIELDS = ("correct", "unambiguous", "source_supported", "distractors_good",
                 "difficulty_correct", "variant_valid", "overall_pass")


def review_artifact(dataset: QuestionDataset, bundle: SourceBundle | None = None) -> dict:
    """A frozen review sheet: each question with its evidence and blank reviewer fields
    (true / false; variant_valid is null for primaries)."""
    items = []
    for q in dataset.questions:
        source = None
        if bundle is not None:
            try:
                section = bundle.section(q.source_ref)
                source = {"id": section.id, "heading": " > ".join(section.heading_path),
                          "locator": section.locator}
            except KeyError:
                source = None
        items.append({
            "question_id": q.question_id, "family_id": q.family_id, "version": q.version,
            "pool": q.pool, "difficulty": q.difficulty, "objective": q.objective,
            "stem": q.stem, "options": {o["label"]: o["text"] for o in q.options},
            "key": q.correct_label, "explanation": q.explanation,
            "source_excerpt": q.source_excerpt, "source": source,
            "source_refs": q.source_refs, "difficulty_evidence": q.difficulty_evidence,
            "critic": q.critic, "validation": q.checks_passed, "path": q.path,
            "rejected_attempts": q.rejected_attempts,
            "worked_solution": {"solution": q.solution, "result": q.result},
            "review": {f: None for f in REVIEW_FIELDS} | {"defects": [], "notes": ""},
        })
    return {"review_version": 2, "subject": dataset.subject,
            "blueprint_fingerprint": dataset.blueprint_fingerprint,
            "instructions": "For each question set every review field to true or false "
                            "(variant_valid: null for primary versions), list defect "
                            "categories in 'defects', then run `mcq-agent review-score`. "
                            "failed_slots lists what was rejected and why (no review fields).",
            "items": items,
            "failed_slots": [f.model_dump() for f in dataset.failed_slots]}


def score_review(review: dict) -> dict:
    """Quality rate and defect categories from a filled review sheet."""
    reviewed = [i for i in review["items"] if i["review"].get("overall_pass") is not None]
    passed = sum(1 for i in reviewed if i["review"]["overall_pass"])
    field_fail = Counter(f for i in reviewed for f in REVIEW_FIELDS
                         if f != "overall_pass" and i["review"].get(f) is False)
    defects = Counter(d for i in reviewed for d in i["review"].get("defects", []))
    return {"items": len(review["items"]), "reviewed": len(reviewed), "passed": passed,
            "quality_rate": round(passed / len(reviewed), 3) if reviewed else None,
            "failed_fields": dict(field_fail), "defect_categories": dict(defects)}


def load_bundle_for(analysis_files: dict[str, str],
                    include_speaker_notes: bool = False) -> SourceBundle:
    """Reload the analysed sources, refusing any whose content changed since analysis."""
    from .sources import load_bundle

    paths = [Path(p) for p in analysis_files]
    rm = next(p for p in paths if p.suffix.lower() != ".pptx")
    ppt = next((p for p in paths if p.suffix.lower() == ".pptx"), None)
    bundle = load_bundle(rm, ppt, include_speaker_notes=include_speaker_notes)
    loaded = {bundle.reading_material.file: bundle.reading_material.sha256}
    if bundle.ppt is not None:
        loaded[bundle.ppt.file] = bundle.ppt.sha256
    for file, sha in analysis_files.items():
        if loaded.get(file) != sha:
            raise ValueError(f"{file} changed since it was analysed — re-run `mcq-agent analyze`")
    return bundle


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = payload.model_dump_json(indent=2) if isinstance(payload, BaseModel) \
        else json.dumps(payload, indent=2, ensure_ascii=False)
    path.write_text(text, encoding="utf-8")
