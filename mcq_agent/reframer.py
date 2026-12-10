"""
Module: reframer.py
Salvage pipeline for rejected MCQs.

Instead of discarding rejected questions, this module attempts targeted fixes
based on the specific failure reason. Each failure type gets the minimum
intervention needed — no full regeneration, no wasted tokens.

Failure class taxonomy
----------------------
CLASS A — Validator: length_parity
  The correct answer is >30% longer than the median distractor.
  Fix: expand the short distractors to match the correct answer length.
  LLM call: YES (small — sends 4 options + issue, asks to rebalance)
  Model: critic model (cheap/fast is fine)

CLASS B — Validator: source_excerpt
  The source_excerpt fuzzy-match score is < threshold.
  Fix: re-ground the question by finding the correct excerpt from the document.
  LLM call: YES (sends question + source section, asks for verbatim excerpt)
  Model: critic model

CLASS C — Critic: weak/implausible distractor
  One or more distractors are obvious or not grounded in source.
  Fix: replace the named bad distractor(s) with better alternatives using
       confusion_pairs from the concept map.
  LLM call: YES (targeted — sends the MCQ + critique issues + confusion_pairs)
  Model: critic model

CLASS D — Critic: unsourced claim in correct answer or explanation
  The correct answer or explanation contains claims not in the source.
  Fix: trim the correct answer and explanation to what the source supports.
  LLM call: YES (sends MCQ + critique + relevant source section)
  Model: critic model

CLASS E — Validator: multiple concurrent failures
  Both source_excerpt AND length_parity fail together.
  Fix: run CLASS B first (re-ground), then CLASS A (rebalance lengths).
  Two sequential LLM calls.

Questions that fail validator checks other than source_excerpt or length_parity
(e.g. option count, uniqueness) are not reframed — these indicate structural
problems that require full regeneration and are left in the rejected pool.

Output
------
Reframed questions that pass all validators AND the critic are added to
final_mcqs. Questions that still fail after reframing stay in rejected_mcqs
with an updated critique noting the reframe attempt.

The reframe attempt is tracked in a new `reframe_attempted` flag in the output
so the human reviewer can distinguish original rejections from failed salvage.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Callable

import structlog
from pydantic import BaseModel

from .config import Settings
from .llm_client import LLMClient, TokenUsage, client_options, make_client, usage_from_error
from .parser import ParsedDocument
from .schemas import ConceptMap, CritiqueResult, MCQ
from .validators import run_all_validators

if TYPE_CHECKING:
    from .metrics import RunMetrics

log = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Failure routing
# ---------------------------------------------------------------------------
#
# Every rejection is routed explicitly, from structured signals (validator
# check names, the Critic's boolean criteria) rather than by guessing from
# free text:
#
#   wrong_key, ambiguous_answer, incorrect_logic, scope_failure → regenerate
#   bad_distractor, option_quality, length_parity, source_excerpt → targeted repair
#   duplicate, structural                                          → reject
#
# Only the "repair" kinds are ever sent to a reframer fix. A repaired question
# always goes back through every validator, the duplicate gate and the Critic.


class FailureKind(str, Enum):
    WRONG_KEY = "wrong_key"
    AMBIGUOUS_ANSWER = "ambiguous_answer"
    INCORRECT_LOGIC = "incorrect_logic"
    SCOPE_FAILURE = "scope_failure"
    BAD_DISTRACTOR = "bad_distractor"
    OPTION_QUALITY = "option_quality"
    LENGTH_PARITY = "length_parity"
    SOURCE_EXCERPT = "source_excerpt"
    DUPLICATE = "duplicate"
    STRUCTURAL = "structural"


_ACTION = {
    FailureKind.WRONG_KEY: "regenerate",
    FailureKind.AMBIGUOUS_ANSWER: "regenerate",
    FailureKind.INCORRECT_LOGIC: "regenerate",
    FailureKind.SCOPE_FAILURE: "regenerate",
    FailureKind.BAD_DISTRACTOR: "repair",
    FailureKind.OPTION_QUALITY: "repair",
    FailureKind.LENGTH_PARITY: "repair",
    FailureKind.SOURCE_EXCERPT: "repair",
    FailureKind.DUPLICATE: "reject",
    FailureKind.STRUCTURAL: "reject",
}
_SEVERITY = list(FailureKind)   # declaration order: most severe first


@dataclass(frozen=True)
class Route:
    """What to do with a rejected question."""
    kinds: tuple[FailureKind, ...]
    action: str                     # regenerate | repair | reject
    reframe_class: str | None = None

    @property
    def kind(self) -> FailureKind:
        return self.kinds[0]


# Validator check name → failure kind (names from run_all_validators_named).
_VALIDATOR_KINDS = {
    "explanation_key_agreement": FailureKind.WRONG_KEY,
    "source_grounding": FailureKind.SOURCE_EXCERPT,
    "length_parity": FailureKind.LENGTH_PARITY,
    "unique_options": FailureKind.OPTION_QUALITY,
    "distinct_answer_values": FailureKind.OPTION_QUALITY,
    "rationale_leakage": FailureKind.OPTION_QUALITY,
    "duplicate": FailureKind.DUPLICATE,
    "uniqueness": FailureKind.STRUCTURAL,
    "option_count": FailureKind.STRUCTURAL,
    "distractor_rationales": FailureKind.STRUCTURAL,
    "bloom_difficulty": FailureKind.STRUCTURAL,
    "source_phrase_overlap": FailureKind.STRUCTURAL,
    "giveaway": FailureKind.STRUCTURAL,
    "all_none_of_above": FailureKind.STRUCTURAL,
    "true_false": FailureKind.STRUCTURAL,
}

# Critic criterion (False) → failure kind.
_CRITERION_KINDS = {
    "matches_marked_answer": FailureKind.WRONG_KEY,
    "uniquely_correct": FailureKind.AMBIGUOUS_ANSWER,
    "source_grounded": FailureKind.SCOPE_FAILURE,
    "on_topic": FailureKind.SCOPE_FAILURE,
    "answer_fully_supported": FailureKind.SCOPE_FAILURE,
    "clear_wording": FailureKind.INCORRECT_LOGIC,
    "self_contained": FailureKind.INCORRECT_LOGIC,
    "stem_quality": FailureKind.INCORRECT_LOGIC,
    "matches_difficulty": FailureKind.INCORRECT_LOGIC,
    "stem_economy": FailureKind.INCORRECT_LOGIC,
    "source_phrase_independence": FailureKind.INCORRECT_LOGIC,
    "distractors_plausible": FailureKind.BAD_DISTRACTOR,
    "length_parity": FailureKind.LENGTH_PARITY,
}

# Safety net for Critic issues whose booleans disagree with their text.
_WRONG_KEY_TEXT = re.compile(
    r"marked (?:correct )?answer[^.]*\b(?:wrong|incorrect|not correct|mathematically)"
    r"|answer key\b[^.]*\b(?:wrong|incorrect)|\bkeyed answer\b[^.]*\b(?:wrong|incorrect)",
    re.IGNORECASE,
)
_AMBIGUOUS_TEXT = re.compile(
    r"\b(?:more than one|two|multiple|several) (?:defensible|correct|valid) (?:answers?|options?)"
    r"|\balso (?:correct|valid|defensible|true)\b|\bambiguous\b",
    re.IGNORECASE,
)


def _route_from_kinds(kinds: set[FailureKind]) -> Route:
    ordered = tuple(k for k in _SEVERITY if k in kinds)
    actions = {_ACTION[k] for k in ordered}
    if "reject" in actions:
        return Route(ordered, "reject")
    if "regenerate" in actions:
        return Route(ordered, "regenerate")
    # Only repairable kinds remain: pick the one fix that addresses all of them.
    if kinds == {FailureKind.LENGTH_PARITY}:
        return Route(ordered, "repair", "A")
    if kinds == {FailureKind.SOURCE_EXCERPT}:
        return Route(ordered, "repair", "B")
    if kinds == {FailureKind.SOURCE_EXCERPT, FailureKind.LENGTH_PARITY}:
        return Route(ordered, "repair", "E")
    if kinds <= {FailureKind.BAD_DISTRACTOR, FailureKind.OPTION_QUALITY,
                 FailureKind.LENGTH_PARITY}:
        return Route(ordered, "repair", "C")   # distractor fix also restores length parity
    return Route(ordered, "regenerate")         # e.g. excerpt + distractor: too much to patch


def route_validator_failure(check_names: list[str]) -> Route:
    """Route a rule-check rejection from its failed check names."""
    kinds = {_VALIDATOR_KINDS.get(name, FailureKind.STRUCTURAL) for name in check_names}
    return _route_from_kinds(kinds or {FailureKind.STRUCTURAL})


def route_critic_failure(critique: CritiqueResult) -> Route:
    """Route a Critic rejection from its boolean criteria (+ text safety net)."""
    kinds = {kind for criterion, kind in _CRITERION_KINDS.items()
             if getattr(critique, criterion) is False}
    if critique.defensible_answer_count != 1:
        kinds.add(FailureKind.AMBIGUOUS_ANSWER)
    text = " ".join(critique.issues + [critique.suggested_fix or ""])
    if _WRONG_KEY_TEXT.search(text):
        kinds.add(FailureKind.WRONG_KEY)
    if _AMBIGUOUS_TEXT.search(text):
        kinds.add(FailureKind.AMBIGUOUS_ANSWER)
    # Failed overall but no criterion says why: do not guess a patch.
    return _route_from_kinds(kinds or {FailureKind.INCORRECT_LOGIC})


# Validator failure messages → check names, for synthetic critiques that only
# carry message text (end-of-run reframer, GUI rejection events).
_MESSAGE_CHECKS = (
    ("source_excerpt not found", "source_grounding"),
    ("median distractor length", "length_parity"),
    ("reproduces a", "source_phrase_overlap"),
    ("near-identical options", "unique_options"),
    ("duplicate answer values", "distinct_answer_values"),
    ("rationale/meta language", "rationale_leakage"),
    ("explanation/key mismatch", "explanation_key_agreement"),
    ("giveaway", "giveaway"),
    ("all/none of the above", "all_none_of_above"),
    ("true/false question", "true_false"),
    ("duplicate of accepted question", "duplicate"),
    ("options, found", "option_count"),
    ("distractor_rationale missing", "distractor_rationales"),
    ("is inconsistent with difficulty", "bloom_difficulty"),
)


def validator_names_from_issues(issues: list[str]) -> list[str]:
    names = []
    for issue in issues:
        for marker, name in _MESSAGE_CHECKS:
            if marker in issue:
                names.append(name)
                break
        else:
            names.append("structural")
    return names


def route_rejection(critique: CritiqueResult) -> Route:
    """Route any rejection: synthetic (rule-check / duplicate) or from the Critic."""
    if critique.independent_answer == "":           # synthetic: never reached the Critic
        return route_validator_failure(validator_names_from_issues(critique.issues))
    return route_critic_failure(critique)


def classify_rejection(
    mcq: MCQ,
    critique: CritiqueResult,
) -> tuple[str, list[str]]:
    """
    Reframe class for a rejection: "A"/"B"/"C"/"E" when a targeted repair is
    appropriate, otherwise "SKIP" (regenerate or reject). See route_rejection.
    Class D (unsourced claim) is no longer routed to: an answer the source does
    not support is a scope failure and is regenerated.
    """
    route = route_rejection(critique)
    if route.action == "repair":
        return route.reframe_class, critique.issues
    return "SKIP", []


# ---------------------------------------------------------------------------
# Reframe prompts
# ---------------------------------------------------------------------------

_PROMPT_A_LENGTH_PARITY = """\
You are fixing a rejected MCQ. The ONLY problem is that the correct answer option
is significantly longer than the distractors. Expand the distractor options so all
four options are approximately the same length. Do NOT change the correct answer text,
the question stem, the explanation, or any other field.

<mcq>
{mcq_json}
</mcq>

<issue>
{issue}
</issue>

Rules:
- Keep the same claim and the same misconception in each distractor — only make the
  wording fuller (add concrete detail about the claim itself, not about learners)
- Each distractor should reach approximately the same word count as the correct answer
- Option text is what the student reads. It must NEVER contain rationale, explanation,
  reasoning about why it is wrong or right, meta-commentary, references to students,
  learners or misconceptions (e.g. "students may assume…"), references to other options,
  or any wording that reveals which option is correct. That material belongs only in
  distractor_rationale.
- A distractor must stay definitely wrong for the question as asked
- Maintain the same distractor_rationale for each option (you may lightly edit for coherence)
- Return the complete fixed MCQ object with all fields intact
"""

_PROMPT_B_SOURCE_EXCERPT = """\
You are fixing a rejected MCQ. The ONLY problem is that the source_excerpt field
does not match any passage in the source document closely enough. Find the exact
verbatim passage in the source that best supports the correct answer, and update
source_excerpt with that verbatim text.

<mcq>
{mcq_json}
</mcq>

<source_section>
{source_section}
</source_section>

<issue>
{issue}
</issue>

Rules:
- The source_excerpt MUST be copied verbatim from source_section — do not paraphrase
- Choose the shortest passage that unambiguously supports the correct answer
- Update source_heading if the passage comes from a different heading than currently listed
- Do NOT change the question, options, explanation, or any other field
- Return the complete fixed MCQ object with all fields intact
"""

_PROMPT_C_DISTRACTOR = """\
You are fixing a rejected MCQ. The critic identified one or more distractors as
implausible, too obvious, or not grounded in the source material.

<mcq>
{mcq_json}
</mcq>

<critique_issues>
{issues}
</critique_issues>

<suggested_fix>
{suggested_fix}
</suggested_fix>

<source_section>
{source_section}
</source_section>

<confusion_pairs>
{confusion_pairs}
</confusion_pairs>

Rules:
- If <suggested_fix> is not empty, treat it as a strong hint — follow its direction
  for which distractor to replace and what kind of replacement to use
- Replace ONLY the distractor(s) explicitly named in the critique_issues
- Use the confusion_pairs above as your primary source for replacement distractors
- Each new distractor must be plausible to a learner with partial knowledge
- Each new distractor must be DEFINITELY WRONG for the question exactly as asked. It must
  not be another valid explanation, cause or answer — e.g. if the stem's observation could
  also be produced by the situation the distractor describes, that distractor is a second
  correct answer and is not allowed
- Each new distractor must be grounded in the source content (not invented)
- Option text must not contain rationale, meta-commentary, references to students or
  learners, or references to other options — that belongs in distractor_rationale
- Update distractor_rationale to explain the specific confusion the new distractor exploits
- Do NOT change the correct answer, the question stem, the explanation, or the source_excerpt
- Match the word count of the new distractor to the correct answer (length parity)
- Return the complete fixed MCQ object with all fields intact
"""

_PROMPT_D_UNSOURCED = """\
You are fixing a rejected MCQ. The critic found that the correct answer option
or the explanation contains claims not explicitly supported by the source content.

<mcq>
{mcq_json}
</mcq>

<critique_issues>
{issues}
</critique_issues>

<suggested_fix>
{suggested_fix}
</suggested_fix>

<source_section>
{source_section}
</source_section>

Rules:
- If <suggested_fix> is not empty, treat it as a strong hint for how to rewrite
- Trim or rewrite the correct answer option text so it only contains claims
  explicitly present in source_section. Do not add new claims.
- Trim or rewrite the explanation to match — remove any phrase not found in
  or directly inferable from source_section.
- Do NOT change the question stem, the distractors, or the source_excerpt
- If trimming the correct answer changes its length significantly, also trim
  the distractor options proportionally to maintain length parity
- Return the complete fixed MCQ object with all fields intact
"""


# ---------------------------------------------------------------------------
# Per-class fix functions
# ---------------------------------------------------------------------------

def get_repair_client(settings: Settings, llm_client: LLMClient) -> LLMClient:
    """Return a stage-specific client for the reframer (uses critic model)."""
    from .config import load_dotenv_and_get_api_key
    resolved_provider = settings.resolved_critic_provider()
    resolved_model = settings.resolved_critic_model()
    if resolved_provider != settings.resolved_provider() or resolved_model != settings.resolved_model():
        api_key = load_dotenv_and_get_api_key(resolved_provider)
        return make_client(
            provider=resolved_provider.value,
            api_key=api_key,
            default_model=resolved_model,
            **client_options(settings),
        )
    return llm_client


def _relevant_source(mcq: MCQ, document: ParsedDocument) -> str:
    """Return the most relevant source section for this MCQ (reuse critic logic)."""
    from .critic import _get_relevant_source
    return _get_relevant_source(mcq, document)


def _fix_length_parity(
    mcq: MCQ,
    issues: list[str],
    settings: Settings,
    client: LLMClient,
) -> tuple[MCQ | None, TokenUsage]:
    prompt = _PROMPT_A_LENGTH_PARITY.format(
        mcq_json=mcq.model_dump_json(indent=2),
        issue="\n".join(issues),
    )
    try:
        fixed, usage = client.call(
            prompt=prompt,
            response_model=MCQ,
            temperature=0.3,
            model=settings.resolved_critic_model(),
            max_tokens=2000,
        )
        return fixed, usage
    except Exception as exc:
        log.warning("reframe_fix_a_error", error=str(exc))
        return None, usage_from_error(exc)


def _fix_source_excerpt(
    mcq: MCQ,
    issues: list[str],
    source_section: str,
    settings: Settings,
    client: LLMClient,
) -> tuple[MCQ | None, TokenUsage]:
    prompt = _PROMPT_B_SOURCE_EXCERPT.format(
        mcq_json=mcq.model_dump_json(indent=2),
        source_section=source_section,
        issue="\n".join(issues),
    )
    try:
        fixed, usage = client.call(
            prompt=prompt,
            response_model=MCQ,
            temperature=0.2,
            model=settings.resolved_critic_model(),
            max_tokens=2000,
        )
        return fixed, usage
    except Exception as exc:
        log.warning("reframe_fix_b_error", error=str(exc))
        return None, usage_from_error(exc)


def _format_confusion_pairs(concept_map: ConceptMap, mcq: MCQ) -> str:
    """Find confusion pairs from concepts related to this MCQ's topic."""
    lines: list[str] = []
    question_lower = mcq.question.lower()
    for concept in concept_map.concepts:
        if concept.name.lower() in question_lower or any(
            opt.text.lower().find(concept.name.lower()) >= 0 for opt in mcq.options
        ):
            for cp in concept.confusion_pairs:
                lines.append(
                    f"- confuse '{concept.name}' with '{cp.confused_with}': {cp.why_confused}"
                )
    if not lines:
        # fallback: include all confusion pairs
        for concept in concept_map.concepts:
            for cp in concept.confusion_pairs:
                lines.append(
                    f"- confuse '{concept.name}' with '{cp.confused_with}': {cp.why_confused}"
                )
    return "\n".join(lines) if lines else "No confusion pairs available."


def _fix_distractor(
    mcq: MCQ,
    issues: list[str],
    source_section: str,
    concept_map: ConceptMap,
    settings: Settings,
    client: LLMClient,
    suggested_fix: str = "",
) -> tuple[MCQ | None, TokenUsage]:
    confusion_text = _format_confusion_pairs(concept_map, mcq)
    prompt = _PROMPT_C_DISTRACTOR.format(
        mcq_json=mcq.model_dump_json(indent=2),
        issues="\n".join(f"- {i}" for i in issues),
        suggested_fix=suggested_fix or "No specific fix suggested.",
        source_section=source_section,
        confusion_pairs=confusion_text,
    )
    try:
        fixed, usage = client.call(
            prompt=prompt,
            response_model=MCQ,
            temperature=0.5,
            model=settings.resolved_critic_model(),
            max_tokens=2000,
        )
        return fixed, usage
    except Exception as exc:
        log.warning("reframe_fix_c_error", error=str(exc))
        return None, usage_from_error(exc)


def _fix_unsourced_claim(
    mcq: MCQ,
    issues: list[str],
    source_section: str,
    settings: Settings,
    client: LLMClient,
    suggested_fix: str = "",
) -> tuple[MCQ | None, TokenUsage]:
    prompt = _PROMPT_D_UNSOURCED.format(
        mcq_json=mcq.model_dump_json(indent=2),
        issues="\n".join(f"- {i}" for i in issues),
        suggested_fix=suggested_fix or "No specific fix suggested.",
        source_section=source_section,
    )
    try:
        fixed, usage = client.call(
            prompt=prompt,
            response_model=MCQ,
            temperature=0.2,
            model=settings.resolved_critic_model(),
            max_tokens=2000,
        )
        return fixed, usage
    except Exception as exc:
        log.warning("reframe_fix_d_error", error=str(exc))
        return None, usage_from_error(exc)


def repair(
    mcq: MCQ,
    critique: CritiqueResult,
    reframe_class: str,
    issues: list[str],
    document: ParsedDocument,
    concept_map: ConceptMap,
    settings: Settings,
    client: LLMClient,
) -> tuple[MCQ | None, list[TokenUsage]]:
    """
    Apply the targeted fix for *reframe_class* (A-E) — the LLM step only.

    The caller re-validates and re-critiques the result. Returns
    (fixed MCQ or None, usages of the fix calls). Class E makes two calls.
    """
    usages: list[TokenUsage] = []
    source_section = _relevant_source(mcq, document)
    suggested_fix = critique.suggested_fix or ""
    fixed: MCQ | None = None

    if reframe_class == "A":
        fixed, usage = _fix_length_parity(mcq, issues, settings, client)
        usages.append(usage)
    elif reframe_class == "B":
        fixed, usage = _fix_source_excerpt(mcq, issues, source_section, settings, client)
        usages.append(usage)
    elif reframe_class == "C":
        fixed, usage = _fix_distractor(mcq, issues, source_section, concept_map, settings,
                                       client, suggested_fix=suggested_fix)
        usages.append(usage)
    elif reframe_class == "D":
        fixed, usage = _fix_unsourced_claim(mcq, issues, source_section, settings,
                                            client, suggested_fix=suggested_fix)
        usages.append(usage)
    elif reframe_class == "E":
        # Fix the excerpt first, then length parity
        fixed, usage = _fix_source_excerpt(mcq, issues, source_section, settings, client)
        usages.append(usage)
        parity_issues = [i for i in issues if "length" in i.lower() or "parity" in i.lower()]
        if fixed is not None and parity_issues:
            fixed, usage = _fix_length_parity(fixed, parity_issues, settings, client)
            usages.append(usage)

    return fixed, usages


# ---------------------------------------------------------------------------
# Main reframe orchestrator
# ---------------------------------------------------------------------------


class ReframeResult(BaseModel):
    """Result of a single reframe attempt."""
    original_mcq: MCQ
    original_critique: CritiqueResult
    reframe_class: str
    fixed_mcq: MCQ | None = None
    final_critique: CritiqueResult | None = None
    accepted: bool = False
    skip_reason: str = ""
    usages: list[TokenUsage] = []


def reframe_rejected(
    rejected_mcqs: list[tuple[MCQ, CritiqueResult]],
    document: ParsedDocument,
    concept_map: ConceptMap,
    config,          # MCQConfig
    settings: Settings,
    llm_client: LLMClient,
    max_salvage: int | None = None,
    find_duplicate: Callable[[MCQ, list[MCQ]], MCQ | None] | None = None,
    metrics: RunMetrics | None = None,
) -> tuple[list[MCQ], list[tuple[MCQ, CritiqueResult]], list[TokenUsage]]:
    """
    Attempt to salvage rejected MCQs via targeted fixes.

    max_salvage stops reframing once that many questions are salvaged; the
    remaining rejections are returned untouched (no LLM calls spent on them).
    find_duplicate(fixed, salvaged_so_far) drops a fix that duplicates a
    question already accepted — the caller closes over its accepted pool.

    Returns:
        salvaged      — MCQs that passed after reframing (add to final_mcqs)
        still_rejected — MCQs that still failed after reframe attempt
        usages         — all TokenUsage records from reframe LLM calls
    """
    from . import critic as critic_mod
    from .pipeline import _make_synthetic_critique

    salvaged: list[MCQ] = []
    still_rejected: list[tuple[MCQ, CritiqueResult]] = []
    all_usages: list[TokenUsage] = []

    stage_client = get_repair_client(settings, llm_client)

    for index, (mcq, critique) in enumerate(rejected_mcqs):
        if max_salvage is not None and len(salvaged) >= max_salvage:
            log.info("reframe_target_reached", salvaged=len(salvaged),
                     skipped=len(rejected_mcqs) - index)
            still_rejected.extend(rejected_mcqs[index:])
            break

        reframe_class, issues = classify_rejection(mcq, critique)

        if reframe_class == "SKIP":
            log.info("reframe_skip", question=mcq.question[:60], reason="non-reframeable failure")
            still_rejected.append((mcq, critique))
            continue

        log.info("reframe_attempt", question=mcq.question[:60], reframe_class=reframe_class)
        if metrics is not None:
            metrics.record_reframe(reframe_class)
        fixed_mcq, fix_usages = repair(mcq, critique, reframe_class, issues,
                                       document, concept_map, settings, stage_client)
        all_usages.extend(fix_usages)

        if fixed_mcq is None:
            log.warning("reframe_fix_returned_none", reframe_class=reframe_class)
            still_rejected.append((mcq, critique))
            continue

        # --- Validate the fix ---
        val_passed, val_failures = run_all_validators(fixed_mcq, document, config, settings)
        if not val_passed:
            log.info("reframe_validator_fail", reasons=val_failures)
            # Build a synthetic critique to record the failure
            still_rejected.append((fixed_mcq, _make_synthetic_critique(
                f"Reframe ({reframe_class}) attempted but failed validators.", val_failures
            )))
            continue

        # --- Drop fixes that duplicate an accepted question (before paying the critic) ---
        if find_duplicate is not None:
            match = find_duplicate(fixed_mcq, salvaged)
            if match is not None:
                log.info("reframe_duplicate", question=fixed_mcq.question[:60])
                if metrics is not None:
                    metrics.count("duplicate")
                still_rejected.append((fixed_mcq, _make_synthetic_critique(
                    f"Reframe ({reframe_class}) produced a duplicate.",
                    [f"duplicate of accepted question: '{match.question[:80]}'"],
                )))
                continue

        # --- Run critic on the fixed MCQ ---
        re_critique, crit_usage = critic_mod.critique_mcq(fixed_mcq, document, settings, llm_client)
        all_usages.append(crit_usage)
        if metrics is not None:
            metrics.record_critique(re_critique)

        if re_critique.passes:
            log.info("reframe_accepted", reframe_class=reframe_class, question=fixed_mcq.question[:60])
            salvaged.append(fixed_mcq)
        else:
            log.info("reframe_critic_fail", reframe_class=reframe_class, issues=re_critique.issues)
            still_rejected.append((fixed_mcq, re_critique))

    log.info(
        "reframe_complete",
        attempted=len(rejected_mcqs),
        salvaged=len(salvaged),
        still_rejected=len(still_rejected),
        reframe_tokens=sum(u.total_tokens for u in all_usages),
    )

    return salvaged, still_rejected, all_usages
