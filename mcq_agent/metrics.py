"""
Module: metrics.py
Per-run quality and efficiency metrics.

The pipeline feeds a :class:`RunMetrics` as it goes; ``to_dict()`` is written to
``output/<label>_metrics.json`` at the end of every run. Recording methods are
thread-safe (Critic and repair calls run concurrently).

Per-question records carry an open ``tags`` dict (difficulty, bloom_level, ...)
rather than fixed columns, so later dimensions (pool, unit, family) can be
grouped on without changing this module — see :func:`group_by_tag`.

API accounting comes from the TokenUsage each LLM call returns: ``api_calls``
counts every request including instructor re-asks and transport retries, and
calls that raised still report what they consumed (llm_client.usage_from_error).
``stage_seconds`` sums call durations per stage, so concurrent stages can sum
to more than the wall-clock ``runtime_seconds``.
"""

from __future__ import annotations

import threading
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from statistics import mean
from typing import Any, Iterator

from .llm_client import TokenUsage
from .schemas import CritiqueResult, MCQ

# CritiqueResult boolean criteria — a failed one counts as a critic failure.
CRITIC_CRITERIA = (
    "matches_marked_answer", "source_grounded", "uniquely_correct",
    "distractors_plausible", "matches_difficulty", "on_topic", "clear_wording",
    "self_contained", "stem_quality", "stem_economy", "length_parity",
    "source_phrase_independence", "answer_fully_supported",
)

_USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def question_tags(mcq: MCQ) -> dict[str, str]:
    """Default tag set for a generated question."""
    return {
        "difficulty": mcq.difficulty.value,
        "bloom_level": mcq.bloom_level.value,
        "stem_pattern": mcq.stem_pattern.value,
        "question_type": mcq.question_type.value,
    }


def failed_criteria(critique: CritiqueResult) -> list[str]:
    return [name for name in CRITIC_CRITERIA if getattr(critique, name) is False]


class RunMetrics:
    """Accumulates counters, timings, API usage and per-question records."""

    def __init__(self, run_id: str, requested: int) -> None:
        self.run_id = run_id
        self.requested = requested
        self._started = time.perf_counter()
        self._lock = threading.Lock()
        self.counters: Counter[str] = Counter()
        self.validator_failures: Counter[str] = Counter()
        self.critic_failures: Counter[str] = Counter()
        self.reframe_classes: Counter[str] = Counter()
        self.stage_seconds: defaultdict[str, float] = defaultdict(float)
        self.api: defaultdict[str, Counter[str]] = defaultdict(Counter)
        self.critic_scores: list[float] = []
        self.questions: list[dict[str, Any]] = []

    # -- recording ---------------------------------------------------------

    @contextmanager
    def timer(self, stage: str) -> Iterator[None]:
        start = time.perf_counter()
        try:
            yield
        finally:
            with self._lock:
                self.stage_seconds[stage] += time.perf_counter() - start

    def count(self, name: str, n: int = 1) -> None:
        with self._lock:
            self.counters[name] += n

    def record_usage(self, stage: str, usage: TokenUsage | None) -> None:
        """Add one call's usage; cache-hit / no-call sentinels have api_calls=0."""
        if usage is None or usage.api_calls == 0:
            return
        with self._lock:
            stage_counts = self.api[stage]
            stage_counts["calls"] += usage.api_calls
            stage_counts["retries"] += usage.retries
            for field in _USAGE_FIELDS:
                stage_counts[field] += getattr(usage, field)

    def record_reframe(self, reframe_class: str) -> None:
        with self._lock:
            self.counters["reframe_attempted"] += 1
            self.reframe_classes[reframe_class] += 1

    def record_validator_failures(self, names: list[str]) -> None:
        with self._lock:
            self.validator_failures.update(names)

    def record_critique(self, critique: CritiqueResult) -> None:
        failed = failed_criteria(critique)
        with self._lock:
            self.critic_failures.update(failed)
            self.critic_scores.append(1 - len(failed) / len(CRITIC_CRITERIA))
            if not critique.passes:
                self.counters["critic_failed"] += 1

    def record_question(
        self,
        mcq: MCQ,
        status: str,
        *,
        revisions: int = 0,
        grounding: float | None = None,
        reasons: list[str] | None = None,
    ) -> None:
        """status: accepted | rejected_validator | rejected_duplicate | rejected_critic"""
        record = {
            "status": status,
            "revisions": revisions,
            "source_grounding": None if grounding is None else round(grounding, 3),
            "tags": question_tags(mcq),
            "reasons": reasons or [],
            "stem": mcq.question[:120],
        }
        with self._lock:
            self.questions.append(record)

    # -- reporting ---------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        accepted = [q for q in self.questions if q["status"] == "accepted"]
        generated = self.counters["generated"]
        groundings = [q["source_grounding"] for q in accepted
                      if q["source_grounding"] is not None]
        api_total: Counter[str] = Counter()
        for stage_counts in self.api.values():
            api_total.update(stage_counts)
        api_total["total_tokens"] = sum(api_total[f] for f in _USAGE_FIELDS)

        return {
            "run_id": self.run_id,
            "requested": self.requested,
            "generated": generated,
            "accepted": len(accepted),
            "acceptance_rate": round(len(accepted) / generated, 3) if generated else None,
            "deterministic_failures": self.counters["validator_failed"],
            "duplicates": self.counters["duplicate"],
            "duplicate_llm_checks": self.counters["duplicate_llm_checks"],
            "api_errors": self.counters["api_errors"],
            # "failure_kind->action" counts, e.g. "wrong_key->regenerate"
            "failure_routes": {k[len("route:"):]: v for k, v in sorted(self.counters.items())
                               if k.startswith("route:")},
            "critic_failures": self.counters["critic_failed"],
            "repaired_inline": self.counters["repaired_inline"],
            "regenerated": self.counters["regenerated"],
            "reframe_attempted": self.counters["reframe_attempted"],
            "salvaged": self.counters["salvaged"],
            "rejected_final": self.counters["rejected_final"],
            "revisions_on_accepted": sum(q["revisions"] for q in accepted),
            # Fraction of the 13 critic criteria passed, averaged over every
            # critique (an interim score until the Critic returns a rubric).
            "critic_score_mean": (round(mean(self.critic_scores), 3)
                                  if self.critic_scores else None),
            "source_grounding_mean": round(mean(groundings), 3) if groundings else None,
            "validator_failures_by_check": dict(self.validator_failures),
            "critic_failures_by_criterion": dict(self.critic_failures),
            "reframe_classes": dict(self.reframe_classes),
            "runtime_seconds": round(time.perf_counter() - self._started, 1),
            "stage_seconds": {k: round(v, 1) for k, v in self.stage_seconds.items()},
            "api": {stage: dict(c) for stage, c in self.api.items()},
            "api_total": dict(api_total),
            "accepted_by_tag": {
                key: group_by_tag(accepted, key) for key in ("difficulty", "bloom_level",
                                                              "stem_pattern", "question_type")
            },
            "questions": self.questions,
        }


def group_by_tag(questions: list[dict[str, Any]], key: str) -> dict[str, int]:
    """Count question records by the value of tag *key* (missing → "untagged")."""
    return dict(Counter(q.get("tags", {}).get(key, "untagged") for q in questions))
