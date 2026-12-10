"""
pipeline.py — Orchestrates the full MCQ generation pipeline (v0.3).

Flow
----
0. Parse the .md file into a ParsedDocument (T1 + T2 + T3 in one pass).
1. Run Layer 1 static linter — abort if FAIL (or WARN with linter_fail_on_warn).
2. Check SQLite concept-map cache (composite key: source, model, prompt,
   schema, settings). Cache hit  → zero Analyzer tokens spent.
   Cache miss → call Analyzer (premium model), save to cache.
3. Run Layer 2 concept-density check — may abort if FAIL.
4. Write source quality report to output/<label>_source_quality.json.
5. Generator uses T2 (section summaries) — not the full document. Its
   source + concept-map prefix is prompt-cached; accepted and rejected stems
   are appended so retries do not repeat them.
6. Each candidate runs a lifecycle (see _run_lifecycle): validators (free) →
   duplicate gate (free) → Critic, with ONE targeted reframer fix for
   repairable failures and regeneration only when a fix is inappropriate or
   fails. Candidates run in concurrent waves no larger than the shortfall.
7. Critic uses T3 fingerprint-based source slicing — no full-doc fallback.
8. Guarantee-n retry loop: keep running Generator+lifecycles until
   accepted >= num_questions OR guarantee_n_retries exhausted; the end-of-run
   reframer only handles rejections never repair-attempted.
9. Aggregate per-stage token usage and cost separately.
10. Write output/<label>_accepted.json, output/<label>_rejected.json,
    output/<label>_run_config.json.
11. Log to SQLite.

Per-stage cost tracking
-----------------------
Each stage (analyzer, generator, critic) has its own Pricing config so cost
reports show how much each stage actually spent.
"""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import structlog

from . import analyzer as analyzer_mod
from . import critic as critic_mod
from . import generator as generator_mod
from . import storage
from .config import Settings
from .llm_client import (
    add_costs,
    round_cost,
    CACHE_WRITE_MULTIPLIER,
    LLMClient,
    TokenUsage,
    sum_usage,
    usage_from_error,
)
from .metrics import RunMetrics
from .parser import ParsedDocument, parse_markdown
from .schemas import ConceptMap, CritiqueResult, MCQ, MCQConfig, PipelineRun
from .similarity import find_concept_duplicate, find_near_duplicate, make_llm_duplicate_judge
from .source_linter import run_concept_density_check, run_static_linter
from .reframer import (
    Route,
    classify_rejection,
    get_repair_client,
    reframe_rejected,
    repair,
    route_critic_failure,
    route_validator_failure,
)
from .validators import (
    AnswerPositionBalancer,
    run_all_validators_named,
    source_grounding_score,
)

log = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Regeneration helper
# ---------------------------------------------------------------------------

_REGEN_PROMPT = """\
The following MCQ was rejected by the quality critic. Generate ONE
replacement question on the same topic that addresses the critique feedback.

<original_mcq>
{mcq_json}
</original_mcq>

<critique_issues>
{issues}
</critique_issues>

<suggested_fix>
{suggested_fix}
</suggested_fix>

<source_content>
{source_content}
</source_content>

Return a single MCQ object that fixes the identified problems. Keep the same
topic, difficulty level ({difficulty}), question type ({question_type}), and
stem pattern ({stem_pattern}).

Produce exactly {num_options} options labelled A, B, C, … in order.
"""


def _regenerate_single_mcq(
    failed_mcq: MCQ,
    critique: CritiqueResult,
    document: ParsedDocument,
    config: MCQConfig,
    settings: Settings,
    llm_client: LLMClient,
) -> tuple[MCQ | None, TokenUsage | None]:
    from .generator import MCQList
    from .parser import build_t2_prompt_text

    issues_text = "\n".join(f"- {i}" for i in critique.issues) or "(none listed)"
    suggested_fix = critique.suggested_fix or "No specific fix suggested."

    # Use T2 for regen too — not the full document
    t2_text = build_t2_prompt_text(document)

    prompt = _REGEN_PROMPT.format(
        mcq_json=failed_mcq.model_dump_json(indent=2),
        issues=issues_text,
        suggested_fix=suggested_fix,
        source_content=t2_text,
        difficulty=config.difficulty.value,
        question_type=config.question_type.value,
        stem_pattern=failed_mcq.stem_pattern.value,
        num_options=config.num_options,
    )

    try:
        mcq_list, usage = llm_client.call(
            prompt=prompt,
            response_model=MCQList,
            temperature=settings.temperature,
            model=settings.resolved_generator_model(),
            max_tokens=settings.max_tokens,
        )
        return (mcq_list.mcqs[0] if mcq_list.mcqs else None), usage
    except Exception as exc:
        log.warning("regeneration_llm_error", error=str(exc))
        return None, usage_from_error(exc, settings.resolved_generator_model())


# ---------------------------------------------------------------------------
# Batch processing helper
# ---------------------------------------------------------------------------

def _make_synthetic_critique(reason: str, failures: list[str]) -> CritiqueResult:
    return CritiqueResult(
        independent_answer="",
        independent_reasoning=reason,
        matches_marked_answer=False,
        source_grounded=False,
        source_grounding_quote=None,
        uniquely_correct=False,
        defensible_answer_count=0,
        answer_fully_supported=False,
        distractors_plausible=False,
        matches_difficulty=False,
        on_topic=False,
        clear_wording=False,
        self_contained=False,
        stem_quality=False,
        stem_economy=False,
        length_parity=False,
        source_phrase_independence=False,
        passes=False,
        issues=failures,
        suggested_fix=None,
    )


def _make_duplicate_finder(settings: Settings, final_mcqs: list[MCQ], judge=None):
    """
    Return find_duplicate(mcq, extra_pool=(), pool=None, semantic=False) -> MCQ | None.

    Layer 1 (wording) checks *pool* — the run's accepted questions, read live
    from *final_mcqs*, by default — plus *extra_pool*. With semantic=True,
    layers 2-3 (concept overlap, then the LLM *judge* for uncertain pairs) run
    too; they cost a judge call, so callers use them where it pays off.
    Returns a no-op finder when detection is disabled.
    """
    rules = settings.duplicate_detection

    def find_duplicate(mcq: MCQ, extra_pool: list[MCQ] = (), pool: list[MCQ] | None = None,
                       semantic: bool = False) -> MCQ | None:
        if not rules.enabled:
            return None
        candidates = list(final_mcqs if pool is None else pool) + list(extra_pool)
        if not candidates:
            return None
        dumps = [m.model_dump() for m in candidates]
        target = mcq.model_dump()
        match, _scores = find_near_duplicate(target, dumps, rules)
        if match is None and semantic and rules.concept_check:
            match, _overlap = find_concept_duplicate(
                target, dumps, rules, judge if rules.llm_judge else None)
        if match is None:
            return None
        return candidates[next(i for i, d in enumerate(dumps) if d is match)]

    return find_duplicate


@dataclass
class _BatchContext:
    """Everything a candidate's lifecycle needs; shared by worker threads."""
    document: ParsedDocument
    concept_map: ConceptMap
    config: MCQConfig
    settings: Settings
    llm_client: LLMClient
    repair_client: LLMClient
    metrics: RunMetrics
    find_duplicate: Callable[..., MCQ | None]
    balancer: AnswerPositionBalancer | None
    gen_usages: list[TokenUsage]
    critic_usages: list[TokenUsage]
    reframe_usages: list[TokenUsage]


@dataclass
class _Outcome:
    """Result of one candidate's lifecycle, committed on the main thread."""
    accepted: MCQ | None = None
    how: str = "original"              # original | repaired | regenerated
    revisions: int = 0
    rejected: MCQ | None = None
    rejection: CritiqueResult | None = None
    status: str = ""                   # rejected_validator | rejected_duplicate | rejected_critic
    reason_code: str = ""              # for the Generator's rejected-question list
    repair_attempted: bool = False

    def reject(self, mcq: MCQ, rejection: CritiqueResult, status: str, reason: str) -> "_Outcome":
        self.rejected, self.rejection, self.status, self.reason_code = mcq, rejection, status, reason
        return self


def _validator_rejection(mcq: MCQ, ctx: _BatchContext, context: str):
    """Run every rule check; return (synthetic critique, failed check names) or None."""
    named = run_all_validators_named(mcq, ctx.document, ctx.config, ctx.settings)
    if not named:
        return None
    reasons = [reason for _name, reason in named]
    log.info("pipeline_validator_fail", reasons=reasons)
    ctx.metrics.count("validator_failed")
    ctx.metrics.record_validator_failures([name for name, _reason in named])
    return (_make_synthetic_critique(f"{context}: failed validators.", reasons),
            [name for name, _reason in named])


def _duplicate_rejection(mcq: MCQ, ctx: _BatchContext, context: str,
                         extra_pool: list[MCQ] = (), pool: list[MCQ] | None = None,
                         semantic: bool = False) -> CritiqueResult | None:
    match = ctx.find_duplicate(mcq, extra_pool, pool=pool, semantic=semantic)
    if match is None:
        return None
    log.info("pipeline_duplicate_dropped", stem=mcq.question[:100], semantic=semantic)
    ctx.metrics.count("duplicate")
    return _make_synthetic_critique(
        f"{context}: duplicate.", [f"duplicate of accepted question: '{match.question[:80]}'"]
    )


def _critique(mcq: MCQ, ctx: _BatchContext, stage: str = "critic") -> CritiqueResult:
    try:
        with ctx.metrics.timer(stage):
            critique, usage = critic_mod.critique_mcq(mcq, ctx.document, ctx.settings,
                                                      ctx.llm_client)
    except Exception as exc:
        failed = usage_from_error(exc, ctx.settings.resolved_critic_model())
        (ctx.critic_usages if stage == "critic" else ctx.reframe_usages).append(failed)
        ctx.metrics.record_usage(stage, failed)
        raise
    (ctx.critic_usages if stage == "critic" else ctx.reframe_usages).append(usage)
    ctx.metrics.record_usage(stage, usage)
    ctx.metrics.record_critique(critique)
    return critique


def _repair(mcq: MCQ, critique: CritiqueResult, route: Route, ctx: _BatchContext) -> MCQ | None:
    """Targeted reframer fix (no validation / critique — the caller re-gates)."""
    ctx.metrics.record_reframe(route.reframe_class)
    with ctx.metrics.timer("reframe"):
        fixed, usages = repair(mcq, critique, route.reframe_class, critique.issues,
                               ctx.document, ctx.concept_map, ctx.settings, ctx.repair_client)
    ctx.reframe_usages.extend(usages)
    for usage in usages:
        ctx.metrics.record_usage("reframe", usage)
    log.info("pipeline_inline_repair", reframe_class=route.reframe_class,
             failure=route.kind.value, fixed=fixed is not None)
    return fixed


def _regenerate(mcq: MCQ, critique: CritiqueResult, ctx: _BatchContext) -> MCQ | None:
    with ctx.metrics.timer("generate"):
        new_mcq, usage = _regenerate_single_mcq(
            mcq, critique, ctx.document, ctx.config, ctx.settings, ctx.llm_client
        )
    if usage is not None:
        ctx.gen_usages.append(usage)
        ctx.metrics.record_usage("generate", usage)
    if new_mcq is None:
        return None
    ctx.metrics.count("regenerated")
    return ctx.balancer.apply(new_mcq) if ctx.balancer is not None else new_mcq


def _gate_and_critique(mcq: MCQ, ctx: _BatchContext, context: str,
                       stage: str = "critic") -> tuple[CritiqueResult, str, str]:
    """
    The full pipeline for a question that was just produced or revised: EVERY
    rule check → wording + concept duplicate gate → Critic. Nothing bypasses it.

    Returns (critique or synthetic rejection, status, reason_code); status is
    "" when the Critic passed it.
    """
    rejected = _validator_rejection(mcq, ctx, context)
    if rejected is not None:
        return rejected[0], "rejected_validator", rejected[1][0]
    duplicate = _duplicate_rejection(mcq, ctx, context, semantic=True)
    if duplicate is not None:
        return duplicate, "rejected_duplicate", "duplicate"
    critique = _critique(mcq, ctx, stage)
    if critique.passes:
        return critique, "", ""
    return critique, "rejected_critic", route_critic_failure(critique).kind.value


def _note_route(ctx: _BatchContext, route: Route) -> None:
    ctx.metrics.count(f"route:{route.kind.value}->{route.action}")
    log.info("pipeline_failure_routed", failure=route.kind.value, action=route.action,
             reframe_class=route.reframe_class)


def _run_lifecycle(mcq: MCQ, pre_rejection: tuple[CritiqueResult, list[str]] | None,
                   ctx: _BatchContext) -> _Outcome:
    """Run _lifecycle; an API error that survives retries rejects this question only."""
    try:
        return _lifecycle(mcq, pre_rejection, ctx)
    except Exception as exc:  # noqa: BLE001 — one failed call must not abort the run
        log.warning("pipeline_lifecycle_error", stem=mcq.question[:80],
                    error=f"{type(exc).__name__}: {str(exc)[:200]}")
        ctx.metrics.count("api_errors")
        return _Outcome(repair_attempted=True).reject(
            mcq, _make_synthetic_critique("API error during lifecycle.",
                                          [f"api_error: {type(exc).__name__}"]),
            "rejected_error", "api_error")


def _lifecycle(mcq: MCQ, pre_rejection: tuple[CritiqueResult, list[str]] | None,
               ctx: _BatchContext) -> _Outcome:
    """
    One candidate, start to finish. Runs on a worker thread.

    Every failure is routed explicitly (reframer.route_*): a targeted repair only
    for safely repairable kinds (length parity, source excerpt, distractor /
    option quality); regeneration for a wrong key, an ambiguous answer, broken
    logic or a scope failure — and as the fallback when a repair fails;
    rejection for structural failures and duplicates. A repaired or
    regenerated question goes through _gate_and_critique — every rule check,
    the duplicate gate and the Critic — before it can be accepted. At most one
    repair and one regeneration per candidate.
    """
    out = _Outcome()
    allow_regen = ctx.config.max_regeneration_attempts > 0

    if pre_rejection is not None:
        failure, names = pre_rejection
        out.reject(mcq, failure, "rejected_validator", names[0])
        route = route_validator_failure(names)
    else:
        duplicate = _duplicate_rejection(mcq, ctx, "Dropped before critique", semantic=True)
        if duplicate is not None:
            return out.reject(mcq, duplicate, "rejected_duplicate", "duplicate")
        failure = _critique(mcq, ctx)
        if failure.passes:
            out.accepted = mcq
            return out
        route = route_critic_failure(failure)
        out.reject(mcq, failure, "rejected_critic", route.kind.value)
    _note_route(ctx, route)

    if route.action == "repair" and ctx.settings.inline_repair:
        out.repair_attempted = True
        fixed = _repair(mcq, failure, route, ctx)
        if fixed is not None:
            critique, status, reason = _gate_and_critique(
                fixed, ctx, "Repaired MCQ dropped", stage="reframe")
            if not status:
                out.accepted, out.how, out.revisions = fixed, "repaired", 1
                return out
            out.reject(fixed, critique, status, reason)
            out.revisions = 1

    if route.action in ("repair", "regenerate") and allow_regen:
        new_mcq = _regenerate(mcq, failure, ctx)
        if new_mcq is not None:
            critique, status, reason = _gate_and_critique(new_mcq, ctx, "Regenerated MCQ dropped")
            if not status:
                out.accepted, out.how = new_mcq, "regenerated"
                out.revisions += 1
                return out
            out.reject(new_mcq, critique, status, reason)
            out.revisions += 1
    return out


def _process_batch(
    candidates: list[MCQ],
    ctx: _BatchContext,
    final_mcqs: list[MCQ],
    rejected_mcqs: list[tuple[MCQ, CritiqueResult]],
    rejected_notes: list[tuple[str, str]],
    reframe_eligible: set[int],
) -> None:
    """
    Run *candidates* through the lifecycle in concurrent waves until the run
    target is met or the candidates are exhausted.

    A wave holds at most min(critic_concurrency, still-needed) candidates, so a
    wave can never push the run past its target. Free checks run first on the
    main thread (rule checks, wording-duplicate gate against accepted questions
    and the rest of the wave); a candidate whose rule-check failure routes to
    "reject" is dropped without any LLM call. Results are committed in order,
    with a final duplicate check (wording + concept) against questions accepted
    earlier in the same wave.

    rejected_notes collects (stem, reason_code) for the Generator's avoid list;
    reframe_eligible collects id()s of rejections never repair-attempted (the
    end-of-run reframer only looks at those).
    """
    target = ctx.config.num_questions
    pending = list(candidates)

    def reject(out: _Outcome) -> None:
        entry = (out.rejected, out.rejection)
        rejected_mcqs.append(entry)
        if not out.repair_attempted:
            reframe_eligible.add(id(entry))
        rejected_notes.append((out.rejected.question, out.reason_code))
        ctx.metrics.record_question(out.rejected, out.status, revisions=out.revisions,
                                    reasons=out.rejection.issues)

    def worth_a_lifecycle(names: list[str]) -> bool:
        route = route_validator_failure(names)
        if route.action == "repair":
            return ctx.settings.inline_repair or ctx.config.max_regeneration_attempts > 0
        if route.action == "regenerate":
            return ctx.config.max_regeneration_attempts > 0
        return False

    with ThreadPoolExecutor(max_workers=ctx.settings.critic_concurrency) as pool:
        while pending and len(final_mcqs) < target:
            wave_size = min(ctx.settings.critic_concurrency, target - len(final_mcqs))
            wave: list[tuple[MCQ, tuple[CritiqueResult, list[str]] | None]] = []

            while pending and len(wave) < wave_size:
                mcq = pending.pop(0)
                rejected = _validator_rejection(mcq, ctx, "Dropped before critique")
                if rejected is not None:
                    if worth_a_lifecycle(rejected[1]):
                        wave.append((mcq, rejected))
                    else:
                        _note_route(ctx, route_validator_failure(rejected[1]))
                        reject(_Outcome().reject(mcq, rejected[0], "rejected_validator",
                                                 rejected[1][0]))
                    continue
                duplicate = _duplicate_rejection(
                    mcq, ctx, "Dropped before critique",
                    extra_pool=[m for m, pre in wave if pre is None])
                if duplicate is not None:
                    reject(_Outcome().reject(mcq, duplicate, "rejected_duplicate", "duplicate"))
                    continue
                wave.append((mcq, None))

            if not wave:
                continue
            outcomes = list(pool.map(lambda item: _run_lifecycle(item[0], item[1], ctx), wave))

            accepted_this_wave: list[MCQ] = []
            for out in outcomes:
                if out.accepted is None:
                    reject(out)
                    continue
                duplicate = _duplicate_rejection(out.accepted, ctx, "Dropped at commit",
                                                 pool=accepted_this_wave, semantic=True)
                if duplicate is not None:
                    out.repair_attempted = True
                    reject(out.reject(out.accepted, duplicate, "rejected_duplicate", "duplicate"))
                    continue
                final_mcqs.append(out.accepted)
                accepted_this_wave.append(out.accepted)
                if out.how == "repaired":
                    ctx.metrics.count("repaired_inline")
                ctx.metrics.record_question(
                    out.accepted, "accepted", revisions=out.revisions,
                    grounding=source_grounding_score(out.accepted, ctx.document),
                    reasons=[f"accepted after {out.how}"] if out.how != "original" else [])
                event = {"original": "pipeline_mcq_accepted",
                         "regenerated": "pipeline_regen_accepted",
                         "repaired": "pipeline_salvaged_accepted"}[out.how]
                log.info(event, total_accepted=len(final_mcqs),
                         stem=out.accepted.question[:100],
                         difficulty=out.accepted.difficulty.value,
                         bloom_level=out.accepted.bloom_level.value)


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def _make_run_label(run_number: int, config) -> str:
    """
    Build a human-readable label for output filenames.
    Format: run_001_medium_10q
    """
    return f"run_{run_number:03d}_{config.difficulty.value}_{config.num_questions}q"


def _checkpoint_accepted(
    final_mcqs: list[MCQ],
    label: str,
    output_dir: Path,
) -> None:
    """
    Write accepted questions to disk immediately after each batch.

    This is a safety checkpoint — if the pipeline crashes mid-run, the
    last written checkpoint file contains all questions accepted so far.
    The final _write_output_files() call at the end overwrites this with
    the complete set and applies the difficulty label suffix.

    File: output/<label>_accepted.json  (overwritten on each checkpoint)
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"{label}_accepted.json"
    records = []
    for m in final_mcqs:
        record = json.loads(m.model_dump_json())
        record["question"] = f"{record['question']} ({record['difficulty'].capitalize()})"
        records.append(record)
    path.write_text(json.dumps(records, indent=2), encoding="utf-8")


def _write_output_files(
    label: str,
    final_mcqs: list[MCQ],
    rejected_mcqs: list[tuple[MCQ, CritiqueResult]],
    output_dir: Path,
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)

    accepted_path = output_dir / f"{label}_accepted.json"
    accepted_records = []
    for m in final_mcqs:
        record = json.loads(m.model_dump_json())
        record["question"] = f"{record['question']} ({record['difficulty'].capitalize()})"
        accepted_records.append(record)
    accepted_path.write_text(json.dumps(accepted_records, indent=2), encoding="utf-8")

    rejected_path = output_dir / f"{label}_rejected.json"
    rejected_data = [
        {"mcq": json.loads(m.model_dump_json()), "critique": json.loads(c.model_dump_json())}
        for m, c in rejected_mcqs
    ]
    rejected_path.write_text(json.dumps(rejected_data, indent=2), encoding="utf-8")

    return accepted_path, rejected_path


def _write_run_config(
    label: str,
    run: "PipelineRun",
    settings,
    salvaged_details: list[dict],
    token_breakdown: dict,
    output_dir: Path,
) -> Path:
    """
    Write a human-readable configuration + cost report for the run.
    File: output/<label>_run_config.json
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    analyzer_cached = (run.analyzer_cost_usd == 0.0)

    config_doc = {
        "run_label": label,
        "run_id": run.run_id,
        "timestamp": run.timestamp.isoformat(),
        "input_file": run.input_file,

        "configuration": {
            "difficulty": run.config.difficulty.value,
            "question_type": run.config.question_type.value,
            "num_questions_requested": run.config.num_questions,
            "num_options": run.config.num_options,
            "over_generation_factor": run.config.over_generation_factor,
            "max_regeneration_attempts": run.config.max_regeneration_attempts,
            "guarantee_n_retries": settings.guarantee_n_retries,
            "source_grounding_threshold": settings.source_grounding_threshold,
        },

        "models": {
            "analyzer": {
                "provider": settings.resolved_analyzer_provider().value,
                "model": settings.resolved_analyzer_model(),
                "note": "cached — no API call made" if analyzer_cached else "fresh LLM call",
            },
            "generator": {
                "provider": settings.resolved_generator_provider().value,
                "model": settings.resolved_generator_model(),
            },
            "critic": {
                "provider": settings.resolved_critic_provider().value,
                "model": settings.resolved_critic_model(),
            },
            "reframer": {
                "provider": settings.resolved_critic_provider().value,
                "model": settings.resolved_critic_model(),
                "note": "uses critic model for all targeted fix calls",
            },
        },

        "question_counts": {
            "generated": run.generated_count,
            "accepted_original": run.passed_count - run.salvaged_count,
            "salvaged_via_reframe": run.salvaged_count,
            "total_accepted": run.passed_count,
            "rejected_final": len(run.rejected_mcqs),
        },

        "tokens": {
            "analyzer":  {"input": token_breakdown["a_in"],  "output": token_breakdown["a_out"],
                          "note": "0 = concept map loaded from cache"},
            "generator": {"input": token_breakdown["g_in"],  "output": token_breakdown["g_out"]},
            "critic":    {"input": token_breakdown["c_in"],  "output": token_breakdown["c_out"]},
            "reframer":  {"input": token_breakdown["r_in"],  "output": token_breakdown["r_out"]},
            "total":     token_breakdown["a_in"] + token_breakdown["a_out"] +
                         token_breakdown["g_in"] + token_breakdown["g_out"] +
                         token_breakdown["c_in"] + token_breakdown["c_out"] +
                         token_breakdown["r_in"] + token_breakdown["r_out"],
        },

        "cost_usd": {
            "analyzer":  round_cost(run.analyzer_cost_usd),
            "generator": round_cost(run.generator_cost_usd),
            "critic":    round_cost(run.critic_cost_usd),
            "reframer":  round_cost(run.reframe_cost_usd),
            "total":     round_cost(run.total_cost_usd),
        },

        "salvaged_questions": salvaged_details,

        "output_files": {
            "accepted":       f"{label}_accepted.json",
            "rejected":       f"{label}_rejected.json",
            "source_quality": f"{label}_source_quality.json",
            "run_config":     f"{label}_run_config.json",
            "metrics":        f"{label}_metrics.json",
        },
    }

    path = output_dir / f"{label}_run_config.json"
    path.write_text(json.dumps(config_doc, indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------



def _log_partial_cost(
    run_id: str,
    analyzer_usages: list,
    gen_usages: list,
    critic_usages: list,
    reframe_usages: list,
    settings,
    stage: str,
    final_mcqs: list,
    rejected_mcqs: list,
    total_generated: int,
) -> None:
    """
    Log token usage and estimated cost for a partial or failed run.
    Called from any early-exit path so the user always sees what was spent.
    """
    stages = _stage_costs(settings, analyzer_usages, gen_usages, critic_usages, reframe_usages)
    log.warning(
        "pipeline_partial_cost_report",
        run_id=run_id,
        failed_at_stage=stage,
        total_generated=total_generated,
        accepted=len(final_mcqs),
        rejected=len(rejected_mcqs),
        total_tokens=sum(usage.total_tokens for usage, _cost in stages.values()),
        **{f"{name}_tokens": usage.total_tokens for name, (usage, _cost) in stages.items()},
        **{f"{name}_cost_usd": round_cost(cost) for name, (_usage, cost) in stages.items()},
        total_cost_usd=round_cost(add_costs(*(cost for _usage, cost in stages.values()))),
    )


def _stage_cost(usages: list[TokenUsage], pricing,
                settings: Settings) -> tuple[TokenUsage, float | None]:
    """(summed usage, USD cost) for one stage, pricing cache reads/writes.
    The cost is None when the stage's model is unpriced."""
    total = sum_usage(usages)
    cost = LLMClient.estimate_cost(
        total,
        pricing.input_per_million_tokens,
        pricing.output_per_million_tokens,
        cache_write_multiplier=CACHE_WRITE_MULTIPLIER[settings.prompt_cache_ttl],
    )
    return total, cost


def _stage_costs(settings: Settings, analyzer_usages, gen_usages, critic_usages,
                 reframe_usages) -> dict[str, tuple[TokenUsage, float]]:
    """Per-stage (usage, cost). The reframer is billed at critic-model prices."""
    return {
        "analyzer": _stage_cost(analyzer_usages, settings.stage_pricing("analyzer"), settings),
        "generator": _stage_cost(gen_usages, settings.stage_pricing("generator"), settings),
        "critic": _stage_cost(critic_usages, settings.stage_pricing("critic"), settings),
        "reframe": _stage_cost(reframe_usages, settings.stage_pricing("critic"), settings),
    }

def run_pipeline(
    input_file: Path,
    config: MCQConfig,
    settings: Settings,
    llm_client: LLMClient,
    output_dir: Path | None = None,
    topic: str | None = None,
) -> PipelineRun:
    run_id = str(uuid.uuid4())
    started_at = datetime.now(tz=timezone.utc)

    if output_dir is None:
        output_dir = Path("output")

    db_path = Path(settings.log_db_path)

    # Sequential run number for human-readable filenames
    storage.init_db(db_path)
    run_number = storage.get_run_count(db_path) + 1
    run_label = _make_run_label(run_number, config)

    # Per-stage usage accumulators
    analyzer_usages: list[TokenUsage] = []
    gen_usages: list[TokenUsage] = []
    critic_usages: list[TokenUsage] = []
    reframe_usages: list[TokenUsage] = []

    final_mcqs: list[MCQ] = []
    rejected_mcqs: list[tuple[MCQ, CritiqueResult]] = []
    total_generated = 0
    salvaged_count = 0
    salvaged_details: list[dict] = []  # records each salvaged question for run_config

    metrics = RunMetrics(run_id=run_id, requested=config.num_questions)
    repair_client = get_repair_client(settings, llm_client)

    def _judge_usage(usage: TokenUsage) -> None:
        critic_usages.append(usage)           # billed at critic-model prices
        metrics.record_usage("dedup", usage)
        metrics.count("duplicate_llm_checks")

    duplicate_judge = make_llm_duplicate_judge(
        repair_client, settings.resolved_critic_model(), on_usage=_judge_usage)
    find_duplicate = _make_duplicate_finder(settings, final_mcqs, duplicate_judge)
    balancer = AnswerPositionBalancer(seed=run_id) if settings.balance_answer_positions else None
    rejected_notes: list[tuple[str, str]] = []   # (stem, reason) for the Generator
    reframe_eligible: set[int] = set()            # rejections never repair-attempted

    log.info("pipeline_start", run_id=run_id, input_file=str(input_file))

    # ------------------------------------------------------------------
    # Stage 0 — Parse (builds T1 + T2 + T3 in one pass)
    # ------------------------------------------------------------------
    with metrics.timer("parse"):
        document: ParsedDocument = parse_markdown(input_file)
    log.info("pipeline_parse_done", chars=len(document.raw_text),
             sections=len(document.section_summaries))

    # ------------------------------------------------------------------
    # Layer 1 — Static linter
    # ------------------------------------------------------------------
    linter_report = run_static_linter(document, settings, str(input_file), run_id)
    log.info("pipeline_linter_done", status=linter_report.overall_status)

    if linter_report.overall_status == "FAIL":
        linter_report.write(output_dir, run_label)
        _log_partial_cost(
            run_id=run_id,
            analyzer_usages=analyzer_usages,
            gen_usages=gen_usages,
            critic_usages=critic_usages,
            reframe_usages=reframe_usages,
            settings=settings,
            stage="linter_layer1_fail",
            final_mcqs=final_mcqs,
            rejected_mcqs=rejected_mcqs,
            total_generated=total_generated,
        )
        raise ValueError(
            f"Source quality gate FAILED. "
            f"See {output_dir}/{run_label}_source_quality.json for details.\n"
            + "\n".join(
                f"  [{c.status}] {c.name}: {c.message}"
                for c in linter_report.checks if c.status != "PASS"
            )
        )

    # ------------------------------------------------------------------
    # Stage 1 — Analyze (with concept-map cache)
    # ------------------------------------------------------------------
    with metrics.timer("analyze"):
        concept_map, analyze_usage = analyzer_mod.analyze_content(
            document=document,
            settings=settings,
            llm_client=llm_client,
            input_file=input_file,
            db_path=db_path,
        )
    analyzer_usages.append(analyze_usage)
    metrics.record_usage("analyze", analyze_usage)
    _analyzer_pricing = settings.stage_pricing("analyzer")
    _analyze_cost = LLMClient.estimate_cost(
        analyze_usage.model_copy(update={"cache_read_tokens": 0, "cache_write_tokens": 0}),
        _analyzer_pricing.input_per_million_tokens,
        _analyzer_pricing.output_per_million_tokens,
    )
    log.info(
        "pipeline_analyze_done",
        concepts=len(concept_map.concepts),
        cache_hit=(analyze_usage.model == "cache"),
        tokens_in=analyze_usage.input_tokens,
        tokens_out=analyze_usage.output_tokens,
        cost=round_cost(_analyze_cost),
    )

    # ------------------------------------------------------------------
    # Layer 2 — Concept density check (post-Analyzer, zero tokens)
    # ------------------------------------------------------------------
    linter_report = run_concept_density_check(concept_map, document, settings, linter_report)
    linter_report.write(output_dir, run_label)
    log.info("pipeline_density_check_done", status=linter_report.overall_status)

    if linter_report.overall_status == "FAIL":
        _log_partial_cost(
            run_id=run_id,
            analyzer_usages=analyzer_usages,
            gen_usages=gen_usages,
            critic_usages=critic_usages,
            reframe_usages=reframe_usages,
            settings=settings,
            stage="linter_layer2_concept_density_fail",
            final_mcqs=final_mcqs,
            rejected_mcqs=rejected_mcqs,
            total_generated=total_generated,
        )
        raise ValueError(
            f"Post-analyzer concept density FAILED. "
            f"See {output_dir}/{run_label}_source_quality.json for details."
        )

    # ------------------------------------------------------------------
    # Stages 2+3 — Generate → Validate → Critique (with retry loop)
    #
    # Generation fans out across the Bloom levels the concept map actually
    # supports: one Generator call per level, each at that level's configured
    # temperature (settings.bloom_temperatures). The run's deficit is split
    # across active levels each attempt. If no concept declares a Bloom level
    # (degenerate source), fall back to a single flat-temperature call.
    # ------------------------------------------------------------------
    max_retries = settings.guarantee_n_retries
    attempt = 0
    # enable_per_bloom_generation=False forces the legacy single batched call
    # (the degenerate empty-active-levels branch below). A/B toggle / revert switch.
    active_levels = (
        generator_mod._active_bloom_levels(concept_map)
        if settings.enable_per_bloom_generation else []
    )
    log.info("pipeline_generation_mode",
             per_bloom=settings.enable_per_bloom_generation,
             active_levels=[b.value for b in active_levels])

    # The FULL run config: _process_batch's wave sizing / early stop use the run
    # target (config.num_questions), not a per-level generation quota.
    batch_ctx = _BatchContext(
        document=document,
        concept_map=concept_map,
        config=config,
        settings=settings,
        llm_client=llm_client,
        repair_client=repair_client,
        metrics=metrics,
        find_duplicate=find_duplicate,
        balancer=balancer,
        gen_usages=gen_usages,
        critic_usages=critic_usages,
        reframe_usages=reframe_usages,
    )

    while len(final_mcqs) < config.num_questions:
        deficit = config.num_questions - len(final_mcqs)

        log.info("pipeline_generate_attempt", attempt=attempt + 1,
                 need=deficit, have=len(final_mcqs))

        # Plan the per-level calls for this attempt: (bloom_target, count, temp).
        if active_levels:
            alloc = generator_mod._distribute_deficit(deficit, active_levels, concept_map)
            level_plan = [
                (lvl, q, getattr(settings.bloom_temperatures, lvl.value))
                for lvl, q in alloc.items()
            ]
        else:
            # Degenerate fallback — legacy single flat-temperature call.
            level_plan = [(None, deficit, None)]

        attempt_generated = 0
        for bloom_target, count, lvl_temp in level_plan:
            # A prior level this attempt may have already satisfied the run.
            if len(final_mcqs) >= config.num_questions:
                break

            level_config = config.model_copy(update={"num_questions": count})
            concept_slice = (
                generator_mod._concepts_for_bloom(concept_map, bloom_target)
                if bloom_target is not None else None
            )

            with metrics.timer("generate"):
                candidates, gen_usage = generator_mod.generate_mcqs(
                    document, concept_map, level_config, settings, llm_client,
                    concept_slice=concept_slice,
                    temperature_override=lvl_temp,
                    bloom_target=bloom_target,
                    avoid_questions=[m.question for m in final_mcqs],
                    rejected_questions=rejected_notes,
                )
            gen_usages.append(gen_usage)
            metrics.record_usage("generate", gen_usage)
            if balancer is not None:
                candidates = [balancer.apply(m) for m in candidates]
            batch_count = len(candidates)
            total_generated += batch_count
            attempt_generated += batch_count
            metrics.count("generated", batch_count)
            # One stage_progress per level — the GUI reducer sums `generated`.
            log.info("pipeline_generate_done", generated=batch_count,
                     bloom_level=bloom_target.value if bloom_target else "flat",
                     tokens_in=gen_usage.input_tokens, tokens_out=gen_usage.output_tokens)

            _process_batch(
                candidates=candidates,
                ctx=batch_ctx,
                final_mcqs=final_mcqs,
                rejected_mcqs=rejected_mcqs,
                rejected_notes=rejected_notes,
                reframe_eligible=reframe_eligible,
            )

        # ── Checkpoint: flush accepted questions to disk after every attempt ──
        # This ensures accepted questions are never lost if the pipeline
        # crashes during a later generation or critic call.
        if final_mcqs:
            _checkpoint_accepted(final_mcqs, run_label, output_dir)
            log.info(
                "pipeline_checkpoint_written",
                accepted_so_far=len(final_mcqs),
                file=f"{run_label}_accepted.json",
            )

        if attempt == 0 and attempt_generated > 0 and len(final_mcqs) == 0:
            _log_partial_cost(
                run_id=run_id,
                analyzer_usages=analyzer_usages,
                gen_usages=gen_usages,
                critic_usages=critic_usages,
                reframe_usages=reframe_usages,
                settings=settings,
                stage="generator_first_pass_all_failed_validation",
                final_mcqs=final_mcqs,
                rejected_mcqs=rejected_mcqs,
                total_generated=total_generated,
            )
            log.warning(
                "pipeline_first_pass_all_failed",
                hint="All questions failed the source_excerpt validator. "
                     "Try lowering source_grounding_threshold in config.yaml "
                     "(current value checked against document T2 summaries). "
                     "Continuing with retry loop — reframer may recover some."
            )

        attempt += 1
        if attempt > max_retries:
            if len(final_mcqs) < config.num_questions:
                log.warning("pipeline_guarantee_exhausted",
                            requested=config.num_questions,
                            produced=len(final_mcqs),
                            retries_used=attempt - 1)
            break

    # Emit the Generate stage_done with aggregate generator cost (GUI §8.2).
    # Generation is a retry/per-Bloom loop, so this is the summed cost of every
    # generator call, surfaced once the loop is complete.
    _gen_usage, _gen_cost = _stage_cost(gen_usages, settings.stage_pricing("generator"), settings)
    log.info("pipeline_generate_stage_done",
             tokens_in=_gen_usage.input_tokens + _gen_usage.cache_read_tokens
             + _gen_usage.cache_write_tokens,
             tokens_out=_gen_usage.output_tokens, cost=round_cost(_gen_cost))

    # ------------------------------------------------------------------
    # Stage 4 — Reframe rejected MCQs (targeted fixes, not full regen)
    # Runs after all generation retries are exhausted, and only when the run is
    # still short of its target: it salvages at most the shortfall, so no LLM
    # calls are spent on questions that would exceed num_questions. Rejections
    # already repair-attempted inline (inline_repair) are not tried again.
    # Salvaged questions are appended to final_mcqs.
    # ------------------------------------------------------------------
    shortfall = config.num_questions - len(final_mcqs)
    eligible = [entry for entry in rejected_mcqs if id(entry) in reframe_eligible]
    if rejected_mcqs and (shortfall <= 0 or not eligible):
        log.info("pipeline_reframe_skipped",
                 reason="target_reached" if shortfall <= 0 else "already_repaired_inline",
                 rejected=len(rejected_mcqs))
    if eligible and shortfall > 0:
        log.info("pipeline_reframe_start", candidates=len(eligible))
        with metrics.timer("reframe"):
            salvaged, still_rejected, reframe_usage_list = reframe_rejected(
                rejected_mcqs=eligible,
                document=document,
                concept_map=concept_map,
                config=config,
                settings=settings,
                llm_client=llm_client,
                max_salvage=shortfall,
                find_duplicate=find_duplicate,
                metrics=metrics,
            )
        reframe_usages.extend(reframe_usage_list)
        for usage in reframe_usage_list:
            metrics.record_usage("reframe", usage)
        final_mcqs.extend(salvaged)
        rejected_mcqs = [e for e in rejected_mcqs if id(e) not in reframe_eligible] + still_rejected
        salvaged_count = len(salvaged)
        metrics.count("salvaged", salvaged_count)
        # Record details of each salvaged question for run_config
        for mcq in salvaged:
            metrics.record_question(mcq, "accepted", revisions=1,
                                    grounding=source_grounding_score(mcq, document),
                                    reasons=["salvaged by reframer"])
            salvaged_details.append({
                "question": mcq.question[:120],
                "difficulty": mcq.difficulty.value,
                "stem_pattern": mcq.stem_pattern.value,
                "bloom_level": mcq.bloom_level.value,
            })
            # Surface each salvaged question to the live feed (GUI --json-events).
            log.info("pipeline_salvaged_accepted", stem=mcq.question[:100],
                     difficulty=mcq.difficulty.value, bloom_level=mcq.bloom_level.value)
        _reframe_usage, _reframe_cost = _stage_cost(reframe_usages,
                                                    settings.stage_pricing("critic"), settings)
        log.info(
            "pipeline_reframe_done",
            salvaged=len(salvaged),
            still_rejected=len(still_rejected),
            tokens_in=_reframe_usage.input_tokens + _reframe_usage.cache_read_tokens
            + _reframe_usage.cache_write_tokens,
            tokens_out=_reframe_usage.output_tokens,
            cost=round_cost(_reframe_cost),
        )

    # ------------------------------------------------------------------
    # Emit the final rejections to the GUI stream (GUI spec §8.2). Emitted here,
    # after reframe, so the count matches run_complete.rejected — a question
    # rejected mid-generation may still have been salvaged by the reframer.
    # failure_class reuses the reframer's taxonomy (A–E / SKIP).
    # ------------------------------------------------------------------
    for mcq, critique in rejected_mcqs:
        failure_class, _ = classify_rejection(mcq, critique)
        log.info("pipeline_question_rejected",
                 failure_class=failure_class, issues=critique.issues)
    metrics.count("rejected_final", len(rejected_mcqs))
    # Questions accepted after an inline targeted fix are salvaged too.
    salvaged_count += metrics.counters["repaired_inline"]

    # ------------------------------------------------------------------
    # Per-stage cost accounting (prompt-cache reads/writes priced separately;
    # "input" below counts every input token, cached or not)
    # ------------------------------------------------------------------
    stages = _stage_costs(settings, analyzer_usages, gen_usages, critic_usages, reframe_usages)
    (a_usage, analyzer_cost), (g_usage, generator_cost), (c_usage, critic_cost), \
        (r_usage, reframe_cost) = stages.values()

    def _all_input(usage: TokenUsage) -> int:
        return usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens

    a_in, a_out = _all_input(a_usage), a_usage.output_tokens
    g_in, g_out = _all_input(g_usage), g_usage.output_tokens
    c_in, c_out = _all_input(c_usage), c_usage.output_tokens
    r_in, r_out = _all_input(r_usage), r_usage.output_tokens
    total_cost = add_costs(analyzer_cost, generator_cost, critic_cost, reframe_cost)
    total_tokens = sum(usage.total_tokens for usage, _cost in stages.values())

    log.info(
        "pipeline_complete",
        run_id=run_id,
        total_generated=total_generated,
        passed=len(final_mcqs),
        rejected=len(rejected_mcqs),
        total_tokens=total_tokens,
        analyzer_cost_usd=round_cost(analyzer_cost),
        generator_cost_usd=round_cost(generator_cost),
        critic_cost_usd=round_cost(critic_cost),
        reframe_cost_usd=round_cost(reframe_cost),
        total_cost_usd=round_cost(total_cost),
    )

    # ------------------------------------------------------------------
    # Assign globally-sequential question and generation numbers
    # run_number is already computed at the top of this function.
    # get_total_accepted_count reads the DB *before* this run is logged,
    # so it reflects all previously accepted questions from prior runs.
    # ------------------------------------------------------------------
    next_question_number = storage.get_total_accepted_count(db_path) + 1
    for i, mcq in enumerate(final_mcqs):
        mcq.generation_number = run_number
        mcq.question_number = next_question_number + i

    # ------------------------------------------------------------------
    # Write output files
    # ------------------------------------------------------------------
    token_breakdown = {
        "a_in": a_in, "a_out": a_out,
        "g_in": g_in, "g_out": g_out,
        "c_in": c_in, "c_out": c_out,
        "r_in": r_in, "r_out": r_out,
    }

    accepted_path, rejected_path = _write_output_files(
        run_label, final_mcqs, rejected_mcqs, output_dir
    )

    # Assemble PipelineRun first so _write_run_config can read its fields
    pipeline_run = PipelineRun(
        run_id=run_id,
        timestamp=started_at,
        input_file=str(input_file),
        config=config,
        concept_map=concept_map,
        generated_count=total_generated,
        passed_count=len(final_mcqs),
        final_mcqs=final_mcqs,
        rejected_mcqs=rejected_mcqs,
        total_tokens_used=total_tokens,
        total_cost_usd=total_cost,
        analyzer_cost_usd=round_cost(analyzer_cost),
        generator_cost_usd=round_cost(generator_cost),
        critic_cost_usd=round_cost(critic_cost),
        reframe_cost_usd=round_cost(reframe_cost),
        salvaged_count=salvaged_count,
        generation_number=run_number,
        topic=topic,
    )

    config_path = _write_run_config(
        label=run_label,
        run=pipeline_run,
        settings=settings,
        salvaged_details=salvaged_details,
        token_breakdown=token_breakdown,
        output_dir=output_dir,
    )

    metrics_report = metrics.to_dict()
    metrics_report["cost_usd"] = round_cost(total_cost)
    metrics_report["models"] = settings.models_report()
    metrics_path = output_dir / f"{run_label}_metrics.json"
    metrics_path.write_text(json.dumps(metrics_report, indent=2), encoding="utf-8")

    log.info(
        "pipeline_output_written",
        accepted=str(accepted_path),
        rejected=str(rejected_path),
        run_config=str(config_path),
        metrics=str(metrics_path),
    )

    # ------------------------------------------------------------------
    # Persist to SQLite
    # ------------------------------------------------------------------
    storage.log_run(pipeline_run, db_path)

    # ------------------------------------------------------------------
    # Sync to Supabase via similarity gate (if enabled)
    # The gate deduplicates against existing Supabase questions and
    # re-assigns contiguous question_numbers before inserting.
    # ------------------------------------------------------------------
    if settings.enable_supabase:
        try:
            from . import supabase_gate
            result = supabase_gate.filter_and_sync(
                pipeline_run,
                threshold=settings.supabase_similarity_threshold,
            )
            log.info(
                "supabase_sync_done",
                run_id=run_id,
                generation=result.generation_number,
                pushed=result.pushed,
                filtered=result.filtered,
                question_range=(
                    f"{result.first_question_number}–{result.last_question_number}"
                    if result.first_question_number else "none"
                ),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("supabase_sync_failed", error=str(exc))

    return pipeline_run