"""
similarity.py

Shared similarity primitives used by:
  - check_similarity.py   (CLI deduplication tool, run manually)
  - supabase_gate.py      (automated pre-Supabase filter)
  - pipeline.py           (in-run near-duplicate gate before the Critic)
  - evaluation.py         (offline benchmark scoring)

Keeping the logic here prevents the two from diverging silently.

Algorithm
---------
rapidfuzz.fuzz.token_set_ratio on a composite string built from the question
stem + all option texts.  token_set_ratio is order-insensitive — it tokenises
both strings, sorts the tokens, then computes ratio on the sorted+unsorted
combinations.  This catches paraphrasing ("Which tool builds X?" vs "What tool
is used to build X?") far better than plain string ratio.  Scores: 0–100.
"""

from __future__ import annotations

import re
import threading
from typing import Callable

from pydantic import BaseModel, Field
from rapidfuzz import fuzz

DEFAULT_THRESHOLD = 80


def composite_text(mcq: dict) -> str:
    """Combine question stem + option texts into a single comparison string."""
    stem = mcq.get("question", "")
    options = " ".join(opt.get("text", "") for opt in mcq.get("options", []))
    return f"{stem} {options}"


def best_match(candidate: dict, pool: list[dict]) -> tuple[float, dict | None]:
    """
    Return (highest_score, most_similar_question) of candidate vs pool.
    Returns (0.0, None) when pool is empty.
    """
    candidate_text = composite_text(candidate)
    top_score = 0.0
    top_q: dict | None = None
    for existing in pool:
        score = fuzz.token_set_ratio(candidate_text, composite_text(existing))
        if score > top_score:
            top_score = score
            top_q = existing
    return top_score, top_q


def correct_answer_text(mcq: dict) -> str:
    """Text of the correct option(s); the label sequence for ORDERING questions."""
    texts = [opt.get("text", "") for opt in mcq.get("options", []) if opt.get("is_correct")]
    if texts:
        return " ".join(texts)
    return " ".join(mcq.get("correct_order") or [])


def find_near_duplicate(candidate: dict, pool: list[dict], rules) -> tuple[dict | None, dict]:
    """
    Return (first matching question in *pool* or None, scores of the best match).

    *rules* is a ``config.DuplicateDetection`` (duck-typed to avoid an import
    cycle). A single composite threshold misses paraphrased duplicates that
    keep the same answer, so three signals are combined — see
    DuplicateDetection for the rule definitions.
    """
    cand_text = composite_text(candidate)
    cand_stem = candidate.get("question", "")
    cand_answer = correct_answer_text(candidate)
    best_scores = {"composite": 0.0, "answer": 0.0, "stem": 0.0}

    for existing in pool:
        scores = {
            "composite": fuzz.token_set_ratio(cand_text, composite_text(existing)),
            "answer": fuzz.token_set_ratio(cand_answer, correct_answer_text(existing)),
            "stem": fuzz.token_set_ratio(cand_stem, existing.get("question", "")),
        }
        if (
            scores["composite"] >= rules.composite_threshold
            or (scores["composite"] >= rules.composite_with_answer_threshold
                and scores["answer"] >= rules.answer_threshold)
            or (scores["stem"] >= rules.stem_threshold
                and scores["composite"] >= rules.stem_with_composite_threshold)
        ):
            return existing, scores
        if scores["composite"] > best_scores["composite"]:
            best_scores = scores

    return None, best_scores


# ---------------------------------------------------------------------------
# Concept-level (semantic) duplicates
# ---------------------------------------------------------------------------
#
# Paraphrased duplicates ("Which sequence correctly describes the recommended
# order of fault-finding steps?" vs "Which represents the correct priority order
# for fault-finding steps?") score low on wording similarity. Layer 2 compares
# the content words of concept_tested + stem + correct answer (overlap
# coefficient); pairs at or above concept_overlap_threshold are uncertain and go
# to a small LLM judge (layer 3). On the Applied IoT benchmarks a 0.35 threshold
# caught 14/14 known duplicate pairs and sent 35 of 251 distinct pairs to the judge.

_STOP_WORDS = frozenset("""
a an the and or but in on at to for of with is are was were be been being have has had
do does did will would could should may might can this that these those it its which what
when where why how who whom whose there their they them than then into onto from by as if
so not no yes any all each every some more most other such only own same very just also
both either neither nor about above below over under again further once here because while
during before after up down out off between through per
""".split())
_CODE_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_SUFFIX = re.compile(r"(ing|ed|es|s)$")


def concept_words(mcq: dict) -> set[str]:
    """Normalised content words of concept_tested + stem + correct answer."""
    text = " ".join([mcq.get("concept_tested", "") or "", mcq.get("question", ""),
                     correct_answer_text(mcq)])
    words = re.findall(r"[a-z][a-z\-]{2,}", _CODE_BLOCK.sub(" ", text).lower())
    return {_SUFFIX.sub("", w) for w in words if w not in _STOP_WORDS}


def concept_overlap(a: dict, b: dict) -> float:
    """Overlap coefficient of the two questions' concept words (0.0-1.0)."""
    wa, wb = concept_words(a), concept_words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / min(len(wa), len(wb))


class DuplicateVerdict(BaseModel):
    same_objective: bool = Field(description=(
        "True if both questions assess the same learning objective with the same "
        "reasoning task, so a student who can answer one can answer the other the same way."))
    reason: str = Field(description="One short sentence.")


_JUDGE_PROMPT = """\
Two multiple-choice questions from the same question bank are shown below. Decide
whether they are duplicates.

They ARE duplicates if they assess the same learning objective with the same reasoning
task — a student who can answer one could answer the other the same way. Different
numbers, component names, wording or option order do not make them different.

They are NOT duplicates if they test different concepts, or a genuinely different
reasoning task on the same concept (e.g. applying a rule vs. diagnosing a fault with it).

<question_a>
{a}
</question_a>

<question_b>
{b}
</question_b>
"""


def _judge_text(mcq: dict) -> str:
    parts = [f"Question: {mcq.get('question', '')}",
             f"Correct answer: {correct_answer_text(mcq)}"]
    if mcq.get("concept_tested"):
        parts.insert(0, f"Concept tested: {mcq['concept_tested']}")
    return "\n".join(parts)


def make_llm_duplicate_judge(client, model: str, max_tokens: int = 400,
                             on_usage: Callable | None = None) -> Callable[[dict, dict], bool]:
    """
    Return judge(a, b) -> bool backed by one small LLM call per new pair.

    Verdicts are cached per (stem, stem) pair, so a question re-checked after a
    repair does not pay again. on_usage(usage) receives each call's TokenUsage.
    A failed call counts as "not a duplicate" (never blocks a question).
    """
    cache: dict[tuple[str, str], bool] = {}
    lock = threading.Lock()

    def judge(a: dict, b: dict) -> bool:
        key = tuple(sorted((a.get("question", ""), b.get("question", ""))))
        with lock:
            if key in cache:
                return cache[key]
        prompt = _JUDGE_PROMPT.format(a=_judge_text(a), b=_judge_text(b))
        try:
            verdict, usage = client.call(prompt=prompt, response_model=DuplicateVerdict,
                                         temperature=0.0, model=model, max_tokens=max_tokens)
        except Exception as exc:  # noqa: BLE001 — a judge failure must not block the run
            from .llm_client import usage_from_error
            if on_usage is not None:
                on_usage(usage_from_error(exc, model))
            return False
        if on_usage is not None:
            on_usage(usage)
        with lock:
            cache[key] = verdict.same_objective
        return verdict.same_objective

    return judge


def find_concept_duplicate(
    candidate: dict,
    pool: list[dict],
    rules,
    judge: Callable[[dict, dict], bool] | None = None,
) -> tuple[dict | None, float]:
    """
    Layers 2-3: concept-word overlap, then the LLM judge for uncertain pairs.

    Pairs at or above rules.concept_overlap_threshold are judged, highest
    overlap first, at most rules.max_judge_calls_per_question of them. Without a
    judge, only pairs at or above rules.concept_overlap_definite count.
    Returns (matching question or None, best overlap seen).
    """
    scored = sorted(((concept_overlap(candidate, existing), existing) for existing in pool),
                    key=lambda item: -item[0])
    best = scored[0][0] if scored else 0.0
    uncertain = [(s, e) for s, e in scored if s >= rules.concept_overlap_threshold]
    if judge is None:
        definite = [e for s, e in uncertain if s >= rules.concept_overlap_definite]
        return (definite[0] if definite else None), best
    for _score, existing in uncertain[: rules.max_judge_calls_per_question]:
        if judge(candidate, existing):
            return existing, best
    return None, best


def filter_questions(
    candidates: list[dict],
    existing: list[dict],
    threshold: int = DEFAULT_THRESHOLD,
    check_intra: bool = True,
) -> tuple[list[dict], list[dict]]:
    """
    Partition *candidates* into accepted and flagged lists.

    Parameters
    ----------
    candidates : questions to evaluate (dict representations of MCQ)
    existing   : reference pool to check against (e.g. questions in the DB)
    threshold  : score >= threshold → flagged as duplicate
    check_intra: also check each candidate against already-accepted candidates
                 in this call (catches duplicates within a single batch)

    Returns
    -------
    accepted     — candidates that passed; same dict objects as in candidates
    flagged_items— list of {question, score, matched_question, source}
                   where source is "existing" or "batch"
    """
    accepted: list[dict] = []
    flagged: list[dict] = []

    for candidate in candidates:
        cross_score, cross_match = best_match(candidate, existing)

        intra_score, intra_match = 0.0, None
        if check_intra and accepted:
            intra_score, intra_match = best_match(candidate, accepted)

        if cross_score >= intra_score:
            top_score, top_match, source = cross_score, cross_match, "existing"
        else:
            top_score, top_match, source = intra_score, intra_match, "batch"

        if top_score >= threshold:
            flagged.append({
                "question":         candidate,
                "score":            top_score,
                "matched_question": top_match,
                "source":           source,
            })
        else:
            accepted.append(candidate)

    return accepted, flagged
