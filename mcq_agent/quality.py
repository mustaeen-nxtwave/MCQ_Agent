"""
Module: quality.py
The single source of truth for question-quality decisions in the blueprint-driven
pipeline (authoring.py): failure codes, how each is routed, and the structured
Critic contract.

    deterministic checks ─┐
    duplicate checks     ─┼─▶ FailureCode set ─▶ route() ─▶ accept | repair | regenerate | reject
    FamilyCritique       ─┘

Failure codes are a closed enum: the Critic must pick from it (structured
output), it cannot invent categories. Routing is a table, not prose:

  regenerate — the question is wrong or unsafe at its core (wrong key, ambiguity,
               unsupported answer, broken calculation/code, scope, flawed stem,
               wrong objective/difficulty, course-memory framing, duplicate,
               variant too close to another version)
  repair     — a localized defect a targeted edit can fix without touching the
               stem, key or correct option (weak distractor, duplicate option,
               formatting, length imbalance, explanation wording, phrasing,
               excerpt re-grounding)

A Critic verdict is never trusted on its own pass flag: decide_critique()
derives failure codes from every structured field and the question passes only
when none remain.
"""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


class FailureCode(str, Enum):
    # -- regenerate ----------------------------------------------------------
    WRONG_KEY = "wrong_key"
    MULTIPLE_DEFENSIBLE = "multiple_defensible_answers"
    AMBIGUOUS = "ambiguous"
    UNSUPPORTED_ANSWER = "unsupported_answer"
    OUT_OF_SCOPE = "out_of_scope"
    INCORRECT_CALCULATION = "incorrect_calculation"
    INCORRECT_CODE = "incorrect_code"
    FLAWED_STEM = "flawed_stem"
    WRONG_OBJECTIVE = "wrong_objective"
    WRONG_DIFFICULTY = "wrong_difficulty"
    COURSE_MEMORY = "course_memory"
    EXPLANATION_KEY_MISMATCH = "explanation_key_mismatch"
    VARIANT_TOO_SIMILAR = "variant_too_similar"
    DUPLICATE_QUESTION = "duplicate_question"
    STRUCTURE = "structure"                       # wrong option count, no key, …
    BANNED_PATTERN = "banned_pattern"             # all/none/both/select-all, true/false
    ANSWER_LEAK = "answer_leak"
    # -- targeted repair ------------------------------------------------------
    WEAK_DISTRACTOR = "weak_distractor"
    DUPLICATE_OPTION = "duplicate_option"
    OPTION_FORMATTING = "option_formatting"
    LENGTH_IMBALANCE = "length_imbalance"
    EXPLANATION_WORDING = "explanation_wording"
    MINOR_PHRASING = "minor_phrasing"
    SOURCE_EXCERPT = "source_excerpt"


REPAIRABLE = frozenset({
    FailureCode.WEAK_DISTRACTOR, FailureCode.DUPLICATE_OPTION, FailureCode.OPTION_FORMATTING,
    FailureCode.LENGTH_IMBALANCE, FailureCode.EXPLANATION_WORDING, FailureCode.MINOR_PHRASING,
    FailureCode.SOURCE_EXCERPT,
})
REGENERATE = frozenset(FailureCode) - REPAIRABLE

# What a targeted repair is told to do, per code — the only instruction it gets.
REPAIR_INSTRUCTIONS: dict[FailureCode, str] = {
    FailureCode.WEAK_DISTRACTOR: "Replace each weak, absurd or implausible distractor with a "
                                 "plausible but definitely wrong option based on a realistic "
                                 "misconception from the source.",
    FailureCode.DUPLICATE_OPTION: "Replace the option that duplicates another (or repeats its "
                                  "answer value) with a distinct, definitely wrong option.",
    FailureCode.OPTION_FORMATTING: "Fix option formatting so all four options are grammatically "
                                   "parallel with the stem and with each other.",
    FailureCode.LENGTH_IMBALANCE: "Shorten the correct option only where possible while "
                                  "preserving exactly the same meaning and correctness; never "
                                  "pad the distractors.",
    FailureCode.EXPLANATION_WORDING: "Wherever the explanation says how a numeric option value "
                                     "arises, show that calculation with the stem's numbers "
                                     "(e.g. '12 ÷ 330 ≈ 0.036 W') and make sure it produces the "
                                     "option's value. Rewrite the explanation so it clearly justifies the keyed "
                                     "option from the source and does not contradict it.",
    FailureCode.MINOR_PHRASING: "Rephrase the correct option so it does not copy the source "
                                "wording verbatim, keeping its meaning exactly.",
    FailureCode.SOURCE_EXCERPT: "Replace source_excerpt with a passage copied verbatim from the "
                                "source that supports the keyed answer, and set source_ref to "
                                "that passage's section id.",
}


def route(codes: set[FailureCode]) -> str:
    """'accept' (no codes), 'regenerate' (any core defect) or 'repair'."""
    if not codes:
        return "accept"
    return "regenerate" if codes & REGENERATE else "repair"


# ---------------------------------------------------------------------------
# Critic contract
# ---------------------------------------------------------------------------


class Correctness(str, Enum):
    CORRECT = "correct"
    INCORRECT = "incorrect"
    UNCERTAIN = "uncertain"


class Ambiguity(str, Enum):
    NONE = "none"
    MINOR = "minor"
    MAJOR = "major"


class DistractorQuality(str, Enum):
    GOOD = "good"
    WEAK = "weak"
    BROKEN = "broken"          # a distractor is also correct, or options are equivalent


class Applicability(str, Enum):
    VALID = "valid"
    INVALID = "invalid"
    NOT_APPLICABLE = "not_applicable"


class FamilyCritique(BaseModel):
    """Structured Critic verdict for one generated question (one version of a family)."""
    model_config = ConfigDict(populate_by_name=True)

    independent_answer: str = Field(description="The option label YOU judge correct, decided "
                                                "from the stem and source before trusting the key.")
    correctness: Correctness = Field(description="Is the keyed answer correct?")
    source_supported: bool = Field(description="Is the question's content taught by the source?")
    answer_fully_supported: bool = Field(description="Is every claim needed to justify the key "
                                                     "(and reject each distractor) in the source?")
    defensible_answer_count: int = Field(ge=0, description="How many options an expert could "
                                                            "defend as correct. Must be 1.")
    ambiguity: Ambiguity
    distractor_quality: DistractorQuality
    assessed_difficulty: str = Field(description="The difficulty level id the question actually "
                                                 "has, judged independently of the target.")
    difficulty_valid: bool = Field(description="Does the actual difficulty match the target?")
    explanation_valid: bool = Field(description="Does the explanation justify the key without "
                                                "contradiction?")
    variant_valid: bool | None = Field(description="Versions after the first: same objective but a "
                                                   "genuinely different instance? null for the first.")
    course_memory: bool = Field(description="True if answering mainly requires remembering course "
                                            "material/activities rather than the concept.")
    numerical_or_code_valid: Applicability
    objective_assessed: bool = Field(description="Does the question assess the target objective?")
    key_uniquely_determined: bool = Field(
        description="Is the key the ONLY conclusion the stem's stated information supports, "
                    "considering every alternative the source mentions — including ones that "
                    "are not among the options?")
    failure_codes: list[FailureCode] = Field(description="Every failure that applies, from the "
                                                         "allowed list only.")
    rationale: str = Field(description="At most three sentences.")
    passes: bool = Field(alias="pass", description="True only if no failure applies.")


def decide_critique(critique: FamilyCritique, key_label: str,
                    is_variant: bool) -> set[FailureCode]:
    """
    All failure codes a critique implies — its own list plus every structured
    field. The question passes only when this set is empty; critique.passes alone
    never accepts a question.
    """
    codes = set(critique.failure_codes)
    if critique.correctness is not Correctness.CORRECT or (
            critique.independent_answer.strip().upper()[:1] not in ("", key_label.upper())):
        codes.add(FailureCode.WRONG_KEY)
    if critique.defensible_answer_count != 1:
        codes.add(FailureCode.MULTIPLE_DEFENSIBLE)
    if not critique.source_supported:
        codes.add(FailureCode.OUT_OF_SCOPE)
    if not critique.answer_fully_supported:
        codes.add(FailureCode.UNSUPPORTED_ANSWER)
    if critique.ambiguity is Ambiguity.MAJOR:
        codes.add(FailureCode.AMBIGUOUS)
    elif critique.ambiguity is Ambiguity.MINOR:
        codes.add(FailureCode.MINOR_PHRASING)
    if critique.distractor_quality is DistractorQuality.BROKEN:
        codes.add(FailureCode.MULTIPLE_DEFENSIBLE)
    elif critique.distractor_quality is DistractorQuality.WEAK:
        codes.add(FailureCode.WEAK_DISTRACTOR)
    if not critique.difficulty_valid:
        codes.add(FailureCode.WRONG_DIFFICULTY)
    if not critique.explanation_valid:
        codes.add(FailureCode.EXPLANATION_WORDING)
    if is_variant and critique.variant_valid is not True:
        codes.add(FailureCode.VARIANT_TOO_SIMILAR)
    if critique.course_memory:
        codes.add(FailureCode.COURSE_MEMORY)
    if critique.numerical_or_code_valid is Applicability.INVALID:
        codes.add(FailureCode.INCORRECT_CALCULATION)
    if not critique.objective_assessed:
        codes.add(FailureCode.WRONG_OBJECTIVE)
    if not critique.key_uniquely_determined:
        codes.add(FailureCode.AMBIGUOUS)
    if not critique.passes and not codes:
        codes.add(FailureCode.FLAWED_STEM)       # failed without saying why: don't patch
    return codes
