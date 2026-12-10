"""
Module: evaluation.py
Offline, deterministic scoring of a question set — no LLM calls, no cost.

Used to measure a benchmark set before and after each pipeline change
(`mcq-agent evaluate`). It checks what can be checked mechanically:

Per question
  schema, option_count, answer_key, no_all_none_of_above, no_duplicate_options,
  not_true_false, distractor_rationales, length_parity,
  source_phrase_independence, explanation_key_agreement,
  source_grounding (only when source documents are supplied)
Set level
  near-duplicates (same rule as the pipeline's in-run gate),
  correct-answer position balance, distributions by tag.

The headline `deterministic_pass_rate` is the share of questions that pass every
check and are not flagged as a duplicate. It is a floor on quality, not a
quality score: it cannot judge correctness, scope or distractor plausibility.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .config import DuplicateDetection
from .parser import ParsedDocument
from .schemas import MCQ, QuestionType
from .similarity import find_near_duplicate
from .validators import (
    source_grounding_score,
    validate_distinct_answer_values,
    validate_distractor_rationales,
    validate_explanation_key_agreement,
    validate_length_parity,
    validate_no_all_none_of_above,
    validate_no_giveaway,
    validate_no_rationale_leakage,
    validate_not_true_false,
    validate_source_phrase_overlap,
    validate_unique_options,
)

# Pipeline output appends " (Medium)" to stems; strip it before scoring.
_DIFFICULTY_SUFFIX = re.compile(r"\s*\((?:Easy|Medium|Hard|Expert)\)\s*$", re.IGNORECASE)
_TAG_KEYS = ("difficulty", "bloom_level", "stem_pattern", "question_type")


def load_questions(paths: list[Path]) -> list[dict]:
    """Load question dicts from JSON files containing a list of MCQs."""
    questions: list[dict] = []
    for path in paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        for index, record in enumerate(data, start=1):
            record = dict(record)
            record["question"] = _DIFFICULTY_SUFFIX.sub("", record.get("question", ""))
            record.setdefault("_ref", f"{path.name}#{index}")
            questions.append(record)
    return questions



def _question_tags(record: dict) -> dict[str, str]:
    tags = {key: str(record[key]) for key in _TAG_KEYS if record.get(key) is not None}
    tags.update({k: str(v) for k, v in (record.get("tags") or {}).items()})
    return tags


def _check_question(
    record: dict,
    num_options: int,
    sources: list[ParsedDocument],
    grounding_threshold: float,
) -> dict[str, str | None]:
    """Return {check_name: failure_reason or None}."""
    results: dict[str, str | None] = {}
    try:
        mcq = MCQ.model_validate(record)
    except ValidationError as exc:
        return {"schema": f"invalid MCQ: {exc.errors()[0]['msg']}"}
    results["schema"] = None

    options = mcq.options
    results["option_count"] = (
        None if len(options) == num_options
        else f"expected {num_options} options, found {len(options)}"
    )

    n_correct = sum(opt.is_correct for opt in options)
    if mcq.question_type == QuestionType.ORDERING:
        results["answer_key"] = None if n_correct == 0 else "ordering question marks an option correct"
    else:
        results["answer_key"] = None if n_correct == 1 else f"{n_correct} options marked correct"

    # Same checks the pipeline runs (validators.py), under the report's names.
    results["no_all_none_of_above"] = validate_no_all_none_of_above(mcq)[1]
    results["no_duplicate_options"] = validate_unique_options(mcq)[1]
    results["not_true_false"] = validate_not_true_false(mcq)[1]
    results["distractor_rationales"] = validate_distractor_rationales(mcq)[1]
    results["length_parity"] = validate_length_parity(mcq)[1]
    results["source_phrase_independence"] = validate_source_phrase_overlap(mcq)[1]
    results["explanation_key_agreement"] = validate_explanation_key_agreement(mcq)[1]
    results["no_rationale_leakage"] = validate_no_rationale_leakage(mcq)[1]
    results["no_giveaway"] = validate_no_giveaway(mcq)[1]
    results["distinct_answer_values"] = validate_distinct_answer_values(mcq)[1]

    if sources:
        score = max(source_grounding_score(mcq, doc) for doc in sources)
        results["source_grounding"] = (
            None if score >= grounding_threshold
            else f"source_excerpt best match {score:.2f} < {grounding_threshold}"
        )
    return results


def evaluate(
    questions: list[dict],
    *,
    sources: list[ParsedDocument] | None = None,
    num_options: int = 4,
    grounding_threshold: float = 0.65,
    duplicate_rules: DuplicateDetection | None = None,
) -> dict[str, Any]:
    """Score *questions* and return a JSON-serialisable report."""
    sources = sources or []
    duplicate_rules = duplicate_rules or DuplicateDetection()

    per_question: list[dict[str, Any]] = []
    seen: list[dict] = []
    for index, record in enumerate(questions, start=1):
        record = {**record, "_ref": record.get("_ref") or f"q{index}"}
        checks = _check_question(record, num_options, sources, grounding_threshold)
        match, _scores = find_near_duplicate(record, seen, duplicate_rules)
        seen.append(record)
        failures = {name: reason for name, reason in checks.items() if reason}
        per_question.append({
            "ref": record["_ref"],
            "stem": record.get("question", "")[:120],
            "tags": _question_tags(record),
            "failures": failures,
            "duplicate_of": match["_ref"] if match else None,
            "passes": not failures and match is None,
        })

    total = len(per_question)
    failure_counts = Counter(name for q in per_question for name in q["failures"])
    positions = Counter(
        opt.get("label") for record in questions
        if record.get("question_type", "single_correct") != "ordering"
        for opt in record.get("options", []) if opt.get("is_correct")
    )
    n_single = sum(positions.values())

    by_tag: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for key in sorted({k for q in per_question for k in q["tags"]}):
        groups: dict[str, list[dict]] = defaultdict(list)
        for q in per_question:
            groups[q["tags"].get(key, "untagged")].append(q)
        by_tag[key] = {
            value: {"count": len(items),
                    "pass_rate": round(sum(q["passes"] for q in items) / len(items), 3)}
            for value, items in sorted(groups.items())
        }

    return {
        "total_questions": total,
        "deterministic_pass_rate": (round(sum(q["passes"] for q in per_question) / total, 3)
                                    if total else None),
        "duplicates": sum(1 for q in per_question if q["duplicate_of"]),
        "failures_by_check": dict(failure_counts),
        "answer_positions": dict(sorted(positions.items())),
        "answer_position_max_share": (round(max(positions.values()) / n_single, 3)
                                      if n_single else None),
        "checks_run": sorted({name for q in per_question for name in q["failures"]}
                             | {"schema", "option_count", "answer_key", "no_all_none_of_above",
                                "no_duplicate_options", "not_true_false",
                                "distractor_rationales", "length_parity",
                                "source_phrase_independence", "explanation_key_agreement",
                                "no_rationale_leakage", "no_giveaway",
                                "distinct_answer_values"}
                             | ({"source_grounding"} if sources else set())),
        "by_tag": dict(by_tag),
        "questions": per_question,
    }
