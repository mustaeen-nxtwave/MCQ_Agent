"""
Module: cli.py  (v0.3)
Typer CLI for the MCQ generation agent.

Changes:
- Shows per-stage model configuration on startup.
- Shows accepted/rejected/source-quality output file paths in summary.
- Displays concept-map cache status.
"""

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Annotated

import structlog
import typer
from rich.console import Console
from rich.table import Table

from . import pipeline as pipeline_mod
from . import storage
from .config import Settings, load_config, load_dotenv_and_get_api_key, resolve_provider
from .llm_client import LLMClient, make_client, client_options, format_cost, round_cost
from .parser import parse_markdown
from .schemas import Difficulty, MCQConfig, QuestionType
from .source_linter import run_static_linter

app = typer.Typer(
    name="mcq-agent",
    help="Generate high-quality MCQs from Markdown content using an LLM.",
    add_completion=False,
)

console = Console()
err_console = Console(stderr=True)
log = structlog.get_logger(__name__)


def _resolve_settings(settings: Settings, *, to_stderr: bool = False) -> Settings:
    """Resolve provider "auto" from the keys in .env and print the one-line
    choice, e.g. "Provider: anthropic (from ANTHROPIC_API_KEY), model: …".
    Keys themselves are never printed."""
    settings, line = resolve_provider(settings)
    (err_console if to_stderr else console).print(line, markup=False, highlight=False)
    return settings


def _build_client(settings: Settings) -> LLMClient:
    """Build a global client using the base provider/model (settings resolved)."""
    provider = settings.resolved_provider()
    api_key = load_dotenv_and_get_api_key(provider)
    return make_client(
        provider=provider.value,
        api_key=api_key,
        default_model=settings.resolved_model(),
        **client_options(settings),
    )


def _configure_logging(verbose: bool) -> None:
    import logging
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(level=level)
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(level))


# ---------------------------------------------------------------------------
# GUI integration — newline-delimited JSON event stream (--json-events)
# ---------------------------------------------------------------------------
#
# When `--json-events` is passed, the command emits machine-readable NDJSON to
# stdout instead of pretty Rich output, so an Electron/React frontend can drive
# a live pipeline-stage timeline. The schema is documented in the GUI spec §8.2.
# Internal structlog events are translated to the GUI protocol below; everything
# else is dropped so stdout carries ONLY protocol events (one JSON object/line).
#
# CANONICAL EVENT CONTRACT (frozen — keep in sync with docs/GUI_SPEC.md §8.2):
#   run_start         {event, run_id}
#   stage_start       {event, stage, [attempt, need, have]}
#   stage_done        {event, stage, [tokens_in, tokens_out, cost, cache_hit],
#                      <detail: chars|sections|concepts|status|salvaged|still_rejected>}
#   stage_progress    {event, stage:"generate", generated, tokens_in, tokens_out}
#   question_accepted {event, total_accepted, stem, difficulty, bloom_level, salvaged}
#   question_rejected {event, failure_class, issues}
#   run_complete      {event, run_id, run_label, generated, accepted, salvaged,
#                      rejected, requested, cost_usd, cost_breakdown{...}, output_files{...}}
#   error             {event, stage, message, retryable}
# stage ids: parse | linter_l1 | analyze | linter_l2 | generate | reframe
#
# Per-stage cost: the `generate` and `reframe` stages now carry aggregate
# tokens_in/tokens_out/cost on their stage_done events. `critic` has no timeline
# stage of its own — its cost remains in run_complete.cost_breakdown.critic.

# internal structlog event  →  GUI "stage_done" stage id
_STAGE_DONE_MAP = {
    "pipeline_parse_done": "parse",
    "pipeline_linter_done": "linter_l1",
    "pipeline_analyze_done": "analyze",
    "pipeline_density_check_done": "linter_l2",
    "pipeline_generate_stage_done": "generate",
    "pipeline_reframe_done": "reframe",
}
# internal structlog event  →  GUI "stage_start" stage id
_STAGE_START_MAP = {
    "pipeline_generate_attempt": "generate",
    "pipeline_reframe_start": "reframe",
}
_ACCEPTED_EVENTS = {
    "pipeline_mcq_accepted",
    "pipeline_regen_accepted",
    "pipeline_salvaged_accepted",
}


def _emit(event: dict) -> None:
    """Write a single GUI protocol event as one line of JSON to stdout."""
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def _json_event_processor(logger, method_name, event_dict):
    """structlog processor: translate internal events to the GUI protocol."""
    name = event_dict.get("event", "")

    if name == "pipeline_start":
        _emit({"event": "run_start", "run_id": event_dict.get("run_id")})
    elif name in _STAGE_START_MAP:
        payload = {"event": "stage_start", "stage": _STAGE_START_MAP[name]}
        for k in ("attempt", "need", "have"):
            if k in event_dict:
                payload[k] = event_dict[k]
        _emit(payload)
    elif name in _STAGE_DONE_MAP:
        payload = {"event": "stage_done", "stage": _STAGE_DONE_MAP[name]}
        # Per-stage cost transparency (GUI spec §8.2): tokens_in/tokens_out/cost/
        # cache_hit are present on API stages (analyze); omitted on zero-token
        # stages (parse, linter). Remaining keys are stage-specific detail.
        for k in ("tokens_in", "tokens_out", "cost", "cache_hit",
                  "chars", "sections", "concepts", "status",
                  "salvaged", "still_rejected"):
            if k in event_dict:
                payload[k] = event_dict[k]
        _emit(payload)
    elif name == "pipeline_generate_done":
        _emit({"event": "stage_progress", "stage": "generate",
               "generated": event_dict.get("generated"),
               "tokens_in": event_dict.get("tokens_in"),
               "tokens_out": event_dict.get("tokens_out")})
    elif name in _ACCEPTED_EVENTS:
        _emit({
            "event": "question_accepted",
            "total_accepted": event_dict.get("total_accepted"),
            "stem": event_dict.get("stem"),
            "difficulty": event_dict.get("difficulty"),
            "bloom_level": event_dict.get("bloom_level"),
            "salvaged": name == "pipeline_salvaged_accepted",
        })
    elif name == "pipeline_question_rejected":
        _emit({
            "event": "question_rejected",
            "failure_class": event_dict.get("failure_class"),
            "issues": event_dict.get("issues", []),
        })

    raise structlog.DropEvent  # nothing reaches stdout except our emitted events


def _configure_json_logging() -> None:
    import logging
    # Route library/stdlib logs to stderr so stdout stays pure NDJSON.
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    structlog.configure(
        processors=[_json_event_processor],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    )


@app.command()
def generate(
    input: Annotated[Path, typer.Option("--input", "-i", help="Path to source .md file")],
    output_dir: Annotated[
        Path, typer.Option("--output-dir", "-o", help="Directory for output JSON files")
    ] = Path("output"),
    count: Annotated[int | None, typer.Option("--count", "-c")] = None,
    difficulty: Annotated[str | None, typer.Option("--difficulty", "-d")] = None,
    type: Annotated[str | None, typer.Option("--type", "-t")] = None,
    topic: Annotated[str | None, typer.Option(
        "--topic", "-T",
        help="Human-readable lesson topic label stored in Supabase for filtering "
             "(e.g. 'MQTT Protocol'). Defaults to the filename stem in title case."
    )] = None,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
    json_events: Annotated[bool, typer.Option(
        "--json-events",
        help="Emit newline-delimited JSON pipeline events to stdout (for the GUI "
             "sidecar) instead of human-readable Rich output.",
    )] = False,
) -> None:
    """
    Run the full MCQ generation pipeline.

    Outputs three files per run:
      <run_id>_accepted.json       — questions that passed all quality gates
      <run_id>_rejected.json       — rejected questions with critique
      <run_id>_source_quality.json — linter + concept-density report
    """
    if json_events:
        _configure_json_logging()
    else:
        _configure_logging(verbose)
    try:
        settings: Settings = _resolve_settings(load_config(config), to_stderr=json_events)

        mcq_kwargs = settings.model_dump(include={
            "num_questions", "difficulty", "question_type", "num_options",
            "include_explanations", "topic_filter", "over_generation_factor",
            "max_regeneration_attempts", "temperature",
        })
        mcq_kwargs["model"] = settings.resolved_model()
        if count is not None:
            mcq_kwargs["num_questions"] = count
        if difficulty is not None:
            mcq_kwargs["difficulty"] = Difficulty(difficulty)
        if type is not None:
            mcq_kwargs["question_type"] = QuestionType(type)

        mcq_config = MCQConfig.model_validate(mcq_kwargs)
        client = _build_client(settings)

        # Derive topic from filename stem if not provided by the operator
        if topic is None:
            topic = input.stem.replace("_", " ").replace("-", " ").title()

        db_path = Path(settings.log_db_path)
        storage.init_db(db_path)

        # Show stage routing (suppressed in JSON-events mode — stdout is NDJSON)
        if not json_events:
            console.print("\n[bold]MCQ Pipeline — Stage Configuration[/bold]")
            console.print(
                f"  Analyzer  : [cyan]{settings.resolved_analyzer_provider().value}[/cyan] / "
                f"[cyan]{settings.resolved_analyzer_model()}[/cyan]  "
                f"[dim](premium — cached after first run)[/dim]"
            )
            console.print(
                f"  Generator : [cyan]{settings.resolved_generator_provider().value}[/cyan] / "
                f"[cyan]{settings.resolved_generator_model()}[/cyan]"
            )
            console.print(
                f"  Critic    : [cyan]{settings.resolved_critic_provider().value}[/cyan] / "
                f"[cyan]{settings.resolved_critic_model()}[/cyan]"
            )
            console.print(
                f"  Input     : {input}\n"
                f"  Topic     : [cyan]{topic}[/cyan]\n"
                f"  Target    : [cyan]{mcq_config.num_questions}[/cyan] accepted questions\n"
            )

        run = pipeline_mod.run_pipeline(
            input_file=input,
            config=mcq_config,
            settings=settings,
            llm_client=client,
            output_dir=output_dir,
            topic=topic,
        )

        # Reconstruct label from run (same formula as pipeline)
        run_number = storage.list_recent_runs(Path(settings.log_db_path), limit=1)
        # Derive label from the output files already written
        import re as _re
        found = list(output_dir.glob(f"*_accepted.json"))
        run_label = found[-1].stem.replace("_accepted", "") if found else run.run_id[:8]

        accepted_file  = output_dir / f"{run_label}_accepted.json"
        rejected_file  = output_dir / f"{run_label}_rejected.json"
        quality_file   = output_dir / f"{run_label}_source_quality.json"
        config_file    = output_dir / f"{run_label}_run_config.json"
        metrics_file   = output_dir / f"{run_label}_metrics.json"

        if json_events:
            _emit({
                "event": "run_complete",
                "run_id": run.run_id,
                "run_label": run_label,
                "generated": run.generated_count,
                "accepted": run.passed_count,
                "salvaged": run.salvaged_count,
                "rejected": len(run.rejected_mcqs),
                "requested": mcq_config.num_questions,
                "cost_usd": round_cost(run.total_cost_usd),
                "cost_breakdown": {
                    "analyzer": round_cost(run.analyzer_cost_usd),
                    "generator": round_cost(run.generator_cost_usd),
                    "critic": round_cost(run.critic_cost_usd),
                    "reframer": round_cost(run.reframe_cost_usd),
                },
                "output_files": {
                    "accepted": str(accepted_file),
                    "rejected": str(rejected_file),
                    "quality": str(quality_file),
                    "run_config": str(config_file),
                    "metrics": str(metrics_file),
                },
            })
            return

        console.print(f"[green]Done.[/green]  Run ID: [bold]{run.run_id}[/bold]\n")
        console.print(
            f"  Generated  : {run.generated_count}\n"
            f"  Accepted   : [green]{run.passed_count}[/green]\n"
            f"  Salvaged   : [cyan]{run.salvaged_count}[/cyan]  (reframed from rejected)\n"
            f"  Rejected   : [yellow]{len(run.rejected_mcqs)}[/yellow]\n"
        )
        console.print(
            f"  Cost breakdown:\n"
            f"    Analyzer  : [dim]{format_cost(run.analyzer_cost_usd)}[/dim]"
            + (" [dim](cached)[/dim]" if run.analyzer_cost_usd == 0.0 else "") + "\n"
            f"    Generator : [dim]{format_cost(run.generator_cost_usd)}[/dim]\n"
            f"    Critic    : [dim]{format_cost(run.critic_cost_usd)}[/dim]\n"
            f"    Reframer  : [dim]{format_cost(run.reframe_cost_usd)}[/dim]\n"
            f"    -------------------------\n"
            f"    Total     : [cyan]{format_cost(run.total_cost_usd)}[/cyan]"
            f"  ({run.total_tokens_used:,} tokens)\n"
        )
        console.print(
            f"  Output files:\n"
            f"    accepted   → {accepted_file}\n"
            f"    rejected   → {rejected_file}\n"
            f"    quality    → {quality_file}\n"
            f"    run config → [bold]{config_file}[/bold]\n"
            f"    metrics    → {metrics_file}"
        )

        if run.passed_count < mcq_config.num_questions:
            console.print(
                f"\n[yellow]Note: only {run.passed_count}/{mcq_config.num_questions} "
                f"accepted after exhausting retries.[/yellow]"
            )

    except Exception as exc:
        if json_events:
            _emit({"event": "error", "stage": "pipeline",
                   "message": str(exc), "retryable": False})
            raise typer.Exit(code=1)
        err_console.print(f"\n[bold red]Error:[/bold red] {exc}")
        err_console.print(
            "[dim]Token usage and estimated cost for this failed/partial run "
            "are logged above as [pipeline_partial_cost_report]. "
            "Run with --verbose to see the full breakdown.[/dim]"
        )
        raise typer.Exit(code=1)


@app.command()
def lint(
    input: Annotated[Path, typer.Option("--input", "-i", help="Path to source .md file")],
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
    json_output: Annotated[bool, typer.Option(
        "--json", help="Emit the Layer-1 SourceQualityReport as JSON to stdout "
                       "(for the GUI Run-tab source-quality card)."
    )] = False,
) -> None:
    """
    Run the Layer-1 static source linter only — no API calls, no cost.

    Checks word count, section count, thin sections, code blocks, and term
    density against the linter_* thresholds in config.yaml.
    """
    try:
        settings = load_config(config)
        document = parse_markdown(input)
        report = run_static_linter(document, settings, str(input), run_id="lint")

        if json_output:
            sys.stdout.write(json.dumps(report.to_dict()))
            sys.stdout.flush()
            return

        color = {"PASS": "green", "WARN": "yellow", "FAIL": "red"}
        console.print(
            f"\n[bold]Source Quality — {input.name}[/bold]  →  "
            f"[{color.get(report.overall_status, 'white')}]{report.overall_status}[/]"
        )
        for c in report.checks:
            console.print(f"  [{color.get(c.status, 'white')}]{c.status}[/] {c.name}: {c.message}")
        console.print(f"\n[dim]{report.recommendation}[/dim]")
    except Exception as exc:
        if json_output:
            sys.stdout.write(json.dumps({"error": str(exc)}))
            sys.stdout.flush()
            raise typer.Exit(code=1)
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1)


@app.command()
def evaluate(
    files: Annotated[list[Path], typer.Argument(
        help="JSON files containing lists of MCQs (e.g. output/*_accepted.json)")],
    source: Annotated[list[Path] | None, typer.Option(
        "--source", "-s", help="Source .md file(s); enables the source-grounding check")] = None,
    out: Annotated[Path | None, typer.Option(
        "--out", "-o", help="Write the full JSON report here")] = None,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """
    Score a question set with deterministic checks only — no API calls, no cost.

    Reports the deterministic pass rate, near-duplicates, answer-position
    balance and failures by check. Use it to compare runs and pipeline changes.
    """
    from .evaluation import evaluate as run_evaluation, load_questions

    try:
        settings = load_config(config)
        questions = load_questions(files)
        sources = [parse_markdown(p) for p in (source or [])]
        report = run_evaluation(
            questions,
            sources=sources,
            num_options=settings.num_options,
            grounding_threshold=settings.source_grounding_threshold,
            duplicate_rules=settings.duplicate_detection,
        )
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1)

    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")

    console.print(f"\n[bold]Evaluation[/bold] — {report['total_questions']} questions")
    console.print(f"  Deterministic pass rate : [cyan]{report['deterministic_pass_rate']}[/cyan]")
    console.print(f"  Near-duplicates         : {report['duplicates']}")
    console.print(f"  Answer positions        : {report['answer_positions']} "
                  f"(max share {report['answer_position_max_share']})")
    table = Table(title="Failures by check")
    table.add_column("Check")
    table.add_column("Failures", justify="right")
    for name in report["checks_run"]:
        table.add_row(name, str(report["failures_by_check"].get(name, 0)))
    console.print(table)
    for q in report["questions"]:
        if not q["passes"]:
            reasons = list(q["failures"].values())
            if q["duplicate_of"]:
                reasons.append(f"duplicate of {q['duplicate_of']}")
            console.print(f"  [yellow]✗[/yellow] {q['ref']}: {'; '.join(reasons)}")
    if out is not None:
        console.print(f"\n  Full report → {out}")


@app.command(name="analyze")
def analyze_command(
    rm: Annotated[Path, typer.Option("--rm", help="Reading Material (.md or .docx) — required")],
    ppt: Annotated[Path | None, typer.Option("--ppt", help="Optional PPT (.pptx)")] = None,
    spec: Annotated[Path | None, typer.Option(
        "--spec", help="Assessment spec (default: spec_file in config)")] = None,
    unit: Annotated[str | None, typer.Option(
        "--unit", help="Assign all source content to this configured unit")] = None,
    scope_only: Annotated[bool, typer.Option(
        "--scope-only", help="Ingest and resolve scope only — no API calls")] = False,
    out: Annotated[Path | None, typer.Option(
        "--out", "-o", help="Write the analysis artifact JSON here")] = None,
    objectives_out: Annotated[Path | None, typer.Option(
        "--objectives-out", help="Write blueprint-ready objectives JSON (for `plan --objectives`)")] = None,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """
    Ingest sources, resolve scope and extract learning objectives (Phase 3).

    Reading Material is required (.md or .docx); a PPT (.pptx) is optional and,
    when given, defines the teaching scope. Prints the source mode, scope per
    unit and segment, exclusions, chunks, and the compact artifact's size.
    """
    from . import objectives as objectives_mod
    from .sources import load_bundle
    from .spec import load_spec

    try:
        settings = load_config(config)
        spec_path = spec or (Path(settings.spec_file) if settings.spec_file else None)
        if spec_path is None:
            raise ValueError("no assessment spec: pass --spec or set spec_file in config")
        assessment = load_spec(spec_path)
        bundle = load_bundle(rm, ppt, include_speaker_notes=assessment.sources.include_speaker_notes)
        if not scope_only:
            settings = _resolve_settings(settings)
        client = None if scope_only else _build_client(settings)
        artifact = objectives_mod.analyze_sources(
            bundle, assessment, settings, client, Path(settings.log_db_path),
            unit_override=unit, scope_only=scope_only)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1)

    scope = artifact.scope
    console.print(f"\n[bold]Sources[/bold]  mode=[cyan]{artifact.source_mode}[/cyan]  "
                  f"ppt_supplied={artifact.ppt_supplied}")
    for file, sha in artifact.files.items():
        console.print(f"  {file}  ({sha[:12]})")
    in_scope = scope.in_scope_ids()
    console.print(f"  Sections: {len(scope.sections)}  in scope: {len(in_scope)}")
    table = Table(title="Scope by unit")
    for column in ("Unit", "Assigned by", "In-scope sections", "Segments"):
        table.add_column(column)
    for resolution in scope.units:
        segments = ", ".join(f"{sid}: {seg.method} ({len(seg.section_ids)})"
                             for sid, seg in resolution.segments.items())
        table.add_row(f"{resolution.unit} {resolution.title}", ", ".join(resolution.methods),
                      str(len(resolution.section_ids)), segments)
    console.print(table)
    for section in scope.sections:
        if not section.in_scope:
            console.print(f"  [dim]out of scope[/dim] {section.section_id} "
                          f"'{section.title[:50]}' — {section.reason}")
    if not scope_only:
        cached = sum(c.cached for c in artifact.chunks)
        console.print(f"\n  Chunks: {len(artifact.chunks)} ({cached} from cache)  "
                      f"Concepts: {len(artifact.concepts)}  Objectives: {len(artifact.objectives)}")
        source_chars = sum(len(s.render()) for s in bundle.sections)
        artifact_chars = len(artifact.to_json(indent=None))
        console.print(f"  Source {source_chars:,} chars → artifact {artifact_chars:,} chars  "
                      f"| API calls {artifact.usage['api_calls']:.0f}, "
                      f"tokens {artifact.usage['input_tokens'] + artifact.usage['output_tokens']:,}, "
                      f"{format_cost(artifact.usage['cost_usd'], 4)}")
    for warning in artifact.warnings:
        console.print(f"  [yellow]warning[/yellow] {warning}")
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(artifact.to_json(), encoding="utf-8")
        console.print(f"  Artifact → {out}")
    if objectives_out is not None:
        objectives_out.parent.mkdir(parents=True, exist_ok=True)
        objectives_out.write_text(json.dumps(
            [o.model_dump() for o in artifact.to_blueprint_objectives()], indent=2),
            encoding="utf-8")
        console.print(f"  Objectives → {objectives_out}")


@app.command(name="plan")
def plan_command(
    spec: Annotated[Path, typer.Option("--spec", help="Assessment spec (YAML)")] = Path(
        "specs/applied_iot.yaml"),
    analysis: Annotated[Path | None, typer.Option(
        "--analysis", help="Phase 3 analysis artifact (from `analyze -o`): scope + objectives. "
                           "Enables objective allocation and scope/provenance checks.")] = None,
    objectives: Annotated[Path | None, typer.Option(
        "--objectives", help="JSON list of learning objectives (no scope checks)")] = None,
    show: Annotated[str | None, typer.Option(
        "--show", help="Print the generator-ready record of this family id")] = None,
    out: Annotated[Path | None, typer.Option(
        "--out", "-o", help="Write the blueprint JSON here")] = None,
) -> None:
    """
    Build and validate the assessment blueprint — no API calls.

    Without --analysis/--objectives: the structural blueprint (pools, families,
    difficulty, versions). With them: each family also gets exactly one in-scope
    learning objective that supports its difficulty, plus provenance. Any
    allocation or validation problem is listed; errors make the exit code 1.
    """
    from . import blueprint as blueprint_mod
    from .spec import load_spec

    try:
        assessment = load_spec(spec)
        if analysis and objectives:
            raise ValueError("pass --analysis or --objectives, not both")
        scope_artifact = None
        objective_list = None
        if analysis:
            from .objectives import AnalysisArtifact
            artifact = AnalysisArtifact.model_validate_json(analysis.read_text(encoding="utf-8"))
            scope_artifact = artifact.scope
            objective_list = artifact.to_blueprint_objectives()
        elif objectives:
            objective_list = [blueprint_mod.Objective.model_validate(o)
                              for o in json.loads(objectives.read_text(encoding="utf-8"))]
        plan_result = blueprint_mod.plan(assessment, objective_list, scope_artifact)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1)

    if show is not None:
        record = next((r for r in plan_result.generator_records(assessment)
                       if r["family_id"] == show), None)
        if record is None:
            err_console.print(f"[bold red]Error:[/bold red] no family '{show}'")
            raise typer.Exit(code=1)
        sys.stdout.write(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
        return

    summary = plan_result.summary()
    table = Table(title=f"Blueprint — {assessment.subject} / {assessment.module} "
                        f"({plan_result.fingerprint})")
    for column in ("Pool", "Scope", "Instances", "Families", "Versions", "Questions",
                   "Difficulty", "Units", "Objectives", "Reused"):
        table.add_column(column)
    plans = {p.tag: p for p in plan_result.pools}
    for pool in assessment.question_pools:
        if not pool.enabled:
            table.add_row(pool.tag, "[dim]disabled[/dim]", *[""] * 8)
            continue
        entry = summary.get(pool.tag, {"instances": [], "families": 0, "questions": 0,
                                       "difficulty": {}, "units": {}, "reused_families": 0})
        table.add_row(pool.tag, plans[pool.tag].scope, ", ".join(entry["instances"]),
                      str(entry["families"]), str(pool.variants), str(entry["questions"]),
                      " / ".join(f"{k} {v}" for k, v in entry["difficulty"].items()),
                      " / ".join(f"{k} {v}" for k, v in entry["units"].items()),
                      str(plans[pool.tag].objectives_used) if objective_list is not None else "-",
                      str(entry["reused_families"]))
    console.print(table)
    console.print(f"  Total: {len(plan_result.families)} families, "
                  f"{sum(len(s.variants) for s in plan_result.families)} questions. "
                  f"Source mode: {plan_result.source_mode or '-'}. "
                  f"Tags: {', '.join(col for _name, col in assessment.export_columns())}")
    errors = [i for i in plan_result.issues if i.severity == "error"]
    for issue in plan_result.issues:
        colour = "red" if issue.severity == "error" else "yellow"
        console.print(f"  [{colour}]{issue.severity}[/{colour}] {issue.code}: {issue.message}")
    if plan_result.capacity:
        uses = plan_result.capacity
        constrained = [u for u in uses if u.requested_families > u.capacity]
        console.print(
            f"  Objective capacity: {len(uses)} objectives, capacities "
            f"{dict(sorted(Counter(u.capacity for u in uses).items()))}; "
            f"{len(constrained)} constrained (requested > capacity, "
            f"{sum(u.requested_families - u.allocated_families for u in constrained)} "
            f"families redistributed); at capacity: "
            f"{sum(u.allocated_families == u.capacity for u in uses)}; violations: "
            f"{sum(u.allocated_families > u.capacity for u in uses)}")
    for applied in plan_result.overrides:
        console.print(f"  Override {applied.objective_id}: {applied.before} → {applied.after} "
                      f"[dim]({applied.provenance})[/dim]")
    if objective_list is not None:
        known = sum(o.variant_feasibility is not None for o in objective_list)
        multi = [f for f in plan_result.families if len(f.variants) > 1]
        infeasible = sum(i.code == "variant_infeasible" for i in plan_result.issues)
        console.print(f"  Variant feasibility: known for {known}/{len(objective_list)} objectives; "
                      f"{len(multi)} multi-version families; infeasible requirements: {infeasible}")
    console.print(f"  Validation: {'[green]valid[/green]' if not errors else f'[red]{len(errors)} error(s)[/red]'}")
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(plan_result.model_dump_json(indent=2, exclude_none=True), encoding="utf-8")
        console.print(f"  Blueprint → {out}")
    if errors:
        raise typer.Exit(code=1)


@app.command(name="author")
def author_command(
    analysis: Annotated[Path, typer.Option(
        "--analysis", help="Phase 3 analysis artifact (from `analyze -o`)")],
    spec: Annotated[Path, typer.Option("--spec", help="Assessment spec (YAML)")] = Path(
        "specs/applied_iot.yaml"),
    blueprint: Annotated[Path | None, typer.Option(
        "--blueprint", help="Frozen blueprint JSON (default: plan it now from spec + analysis)")] = None,
    families: Annotated[int | None, typer.Option(
        "--families", "-n", help="Author a deterministic sample of N families (all if omitted)")] = None,
    family: Annotated[list[str] | None, typer.Option(
        "--family", help="Author only this family id (repeatable)")] = None,
    out: Annotated[Path, typer.Option(
        "--out", "-o", help="Write the question dataset JSON here")] = Path("output/dataset.json"),
    review: Annotated[Path | None, typer.Option(
        "--review", help="Also write a human review sheet here")] = None,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """
    Author questions for blueprint families (Phase 5).

    Every slot goes through generation, deterministic checks, variant and
    duplicate checks and the Critic; failures are repaired or regenerated
    within the configured budgets, and slots that still fail are reported —
    never silently replaced. Writes the accepted dataset with metrics.
    """
    from . import authoring
    from . import blueprint as blueprint_mod
    from .objectives import AnalysisArtifact
    from .spec import load_spec

    _configure_logging(verbose)
    try:
        settings = load_config(config)
        assessment = load_spec(spec)
        artifact = AnalysisArtifact.model_validate_json(analysis.read_text(encoding="utf-8"))
        planned = blueprint_mod.plan(assessment, artifact.to_blueprint_objectives(), artifact.scope)
        if blueprint is not None:
            frozen = blueprint_mod.Blueprint.model_validate_json(blueprint.read_text(encoding="utf-8"))
            if frozen.fingerprint != planned.fingerprint:
                raise ValueError("blueprint is stale: its fingerprint does not match the spec and "
                                 "analysis — re-run `mcq-agent plan`")
            planned = frozen
        if not planned.valid:
            raise ValueError("blueprint has errors — run `mcq-agent plan --analysis` to see them")
        selected = planned.families
        if family:
            unknown = set(family) - {f.family_id for f in selected}
            if unknown:
                raise ValueError(f"unknown family id(s): {', '.join(sorted(unknown))}")
            selected = [f for f in selected if f.family_id in set(family)]
        if families is not None:
            selected = authoring.select_families(blueprint_mod.Blueprint.model_validate(
                planned.model_dump() | {"families": selected}), families)
        bundle = authoring.load_bundle_for(
            artifact.files, include_speaker_notes=assessment.sources.include_speaker_notes)
        settings = _resolve_settings(settings)
        client = _build_client(settings)
        dataset = authoring.author_blueprint(planned, assessment, settings, client, bundle,
                                             artifact.scope, families=selected,
                                             objectives=artifact.objectives)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1)

    authoring.write_json(out, dataset)
    m = dataset.metrics
    table = Table(title=f"Authoring — {assessment.subject} / {assessment.module}")
    for column in ("Pool", "Accepted", "Failed", "Answer positions"):
        table.add_column(column)
    for pool in sorted({q.pool for q in dataset.questions} | {f.pool for f in dataset.failed_slots}):
        table.add_row(pool, str(sum(q.pool == pool for q in dataset.questions)),
                      str(sum(f.pool == pool for f in dataset.failed_slots)),
                      " ".join(f"{k}:{v}" for k, v in dataset.answer_positions.get(pool, {}).items()))
    console.print(table)
    rates = m["rates"]
    console.print(f"  Slots {m['slots_requested']}  accepted {m['accepted']}  failed {m['failed_slots']}"
                  f"  (first pass {m['accepted_first_pass']}, after repair "
                  f"{m['accepted_after_repair']}, after regeneration "
                  f"{m['accepted_after_regeneration']})")
    console.print(f"  Critic failure rate {rates['critic_failure']}  deterministic failure rate "
                  f"{rates['deterministic_failure']}  duplicate rate {rates['duplicate']}")
    per_accepted = ("cost unknown" if m["cost_usd"] is None
                    else format_cost(m["cost_per_accepted_usd"] or 0, 4))
    console.print(f"  API calls {m['api_calls']}  tokens {m['total_tokens']:,}  "
                  f"{format_cost(m['cost_usd'], 4)}  per accepted {per_accepted}  "
                  f"runtime {m['runtime_seconds']}s")
    for failed in dataset.failed_slots:
        console.print(f"  [yellow]failed[/yellow] {failed.question_id}: {failed.reason} "
                      f"{failed.last_failure_codes or ''}")
    console.print(f"  Dataset → {out}")
    if review is not None:
        authoring.write_json(review, authoring.review_artifact(dataset, bundle))
        console.print(f"  Review sheet → {review}")


@app.command(name="review-score")
def review_score_command(
    review: Annotated[Path, typer.Argument(help="A filled review sheet (from `author --review`)")],
) -> None:
    """Score a filled human review sheet: quality rate and defect categories."""
    from . import authoring

    try:
        result = authoring.score_review(json.loads(review.read_text(encoding="utf-8")))
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1)
    sys.stdout.write(json.dumps(result, indent=2) + "\n")


@app.command(name="config-dump")
def config_dump(
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
    defaults: Annotated[bool, typer.Option(
        "--defaults", help="Dump pipeline defaults instead of the file's values."
    )] = False,
) -> None:
    """
    Print the fully-resolved Settings as JSON (for the GUI Model tab).

    With --defaults, dumps the pipeline's built-in defaults (used by the Model
    tab's "Reset to Defaults") rather than the values in config.yaml.
    """
    try:
        settings = Settings() if defaults else load_config(config)
        sys.stdout.write(json.dumps(settings.model_dump(mode="json")))
        sys.stdout.flush()
    except Exception as exc:
        sys.stdout.write(json.dumps({"error": str(exc)}))
        sys.stdout.flush()
        raise typer.Exit(code=1)


@app.command(name="list-runs")
def list_runs(
    limit: Annotated[int, typer.Option("--limit", "-n")] = 10,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Show a table of recent pipeline runs."""
    try:
        settings = load_config(config)
        db_path = Path(settings.log_db_path)
        rows = storage.list_recent_runs(db_path, limit=limit)

        if not rows:
            console.print("[yellow]No runs found.[/yellow]")
            return

        table = Table(title="Recent Runs", show_lines=True)
        table.add_column("Run ID", style="cyan", no_wrap=True)
        table.add_column("Timestamp")
        table.add_column("Input File")
        table.add_column("Accepted / Generated")
        table.add_column("Cost (USD)", justify="right")

        for row in rows:
            table.add_row(
                str(row["run_id"])[:8],
                str(row["timestamp"])[:19],
                str(row["input_file"]),
                f"{row['passed_count']} / {row['generated_count']}",
                format_cost(row['cost_usd']),
            )
        console.print(table)

    except Exception as exc:
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1)


@app.command(name="show-run")
def show_run(
    run_id: Annotated[str, typer.Argument(help="Run UUID to display")],
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Display full details of a single pipeline run."""
    try:
        settings = load_config(config)
        db_path = Path(settings.log_db_path)
        run = storage.get_run(run_id, db_path)

        if run is None:
            err_console.print(f"[bold red]Run not found:[/bold red] {run_id}")
            raise typer.Exit(code=1)

        console.print(f"\n[bold]Run:[/bold] {run.run_id}")
        console.print(f"  Timestamp   : {run.timestamp.isoformat()}")
        console.print(f"  Input file  : {run.input_file}")
        console.print(f"  Difficulty  : {run.config.difficulty.value}")
        console.print(f"  Generated   : {run.generated_count}")
        console.print(f"  Accepted    : {run.passed_count}")
        console.print(f"  Salvaged    : {run.salvaged_count}  (reframed from rejected)")
        console.print(f"  Rejected    : {len(run.rejected_mcqs)}")
        console.print(f"  Total tokens: {run.total_tokens_used:,}")
        console.print(f"  Cost breakdown:")
        console.print(f"    Analyzer  : {format_cost(run.analyzer_cost_usd)}" + (" (cached)" if run.analyzer_cost_usd == 0.0 else ""))
        console.print(f"    Generator : {format_cost(run.generator_cost_usd)}")
        console.print(f"    Critic    : {format_cost(run.critic_cost_usd)}")
        console.print(f"    Reframer  : {format_cost(run.reframe_cost_usd)}")
        console.print(f"    Total     : {format_cost(run.total_cost_usd)}")

        if run.final_mcqs:
            console.print(f"\n[green bold]Accepted MCQs ({len(run.final_mcqs)})[/green bold]")
            for idx, mcq in enumerate(run.final_mcqs, start=1):
                console.print(f"\n  [bold]{idx}.[/bold] {mcq.question}")
                for opt in mcq.options:
                    marker = "[green]✓[/green]" if opt.is_correct else " "
                    console.print(f"     {marker} {opt.label}. {opt.text}")

        if run.rejected_mcqs:
            console.print(f"\n[yellow bold]Rejected MCQs ({len(run.rejected_mcqs)})[/yellow bold]")
            for idx, (mcq, critique) in enumerate(run.rejected_mcqs, start=1):
                console.print(f"\n  [bold]{idx}.[/bold] {mcq.question}")
                for issue in critique.issues:
                    console.print(f"     [red]✗[/red] {issue}")

    except typer.Exit:
        raise
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1)


@app.command(name="push-supabase")
def push_supabase(
    run_id: Annotated[str | None, typer.Option(
        "--run-id", help="Run UUID to push. Defaults to the most recent run."
    )] = None,
    dry_run: Annotated[bool, typer.Option(
        "--dry-run", help="Compute the dedup preview without writing to Supabase."
    )] = False,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
    json_events: Annotated[bool, typer.Option(
        "--json-events", help="Emit NDJSON events to stdout (for the GUI)."
    )] = False,
) -> None:
    """
    Push a run's accepted MCQs to Supabase through the similarity dedup gate.

    Reuses the same `supabase_gate` used by the live pipeline, so dedup behaviour
    is identical. With --dry-run, runs the read-only preview (fetch + filter) and
    reports how many questions would be pushed vs skipped as duplicates, without
    writing anything. Drives the Files-tab "Push to Supabase" panel (GUI §5.7).
    """
    from . import supabase_gate

    def emit_or_print(payload: dict) -> None:
        if json_events:
            _emit(payload)

    try:
        settings = load_config(config)

        if not settings.enable_supabase:
            msg = "Supabase is disabled (enable_supabase: false in config.yaml)."
            if json_events:
                _emit({"event": "push_done", "ok": False, "disabled": True, "message": msg})
            else:
                console.print(f"[yellow]{msg}[/yellow]")
            raise typer.Exit(code=0)

        db_path = Path(settings.log_db_path)

        # Resolve the run: explicit --run-id, else the most recent.
        if run_id is None:
            recent = storage.list_recent_runs(db_path, limit=1)
            if not recent:
                raise RuntimeError("No runs found in the database.")
            run_id = str(recent[0]["run_id"])

        run = storage.get_run(run_id, db_path)
        if run is None:
            raise RuntimeError(f"Run not found: {run_id}")

        threshold = settings.supabase_similarity_threshold
        emit_or_print({
            "event": "push_start",
            "run_id": run.run_id,
            "dry_run": dry_run,
            "submitted": len(run.final_mcqs),
            "threshold": threshold,
        })

        if dry_run:
            result = supabase_gate.preview_sync(run, threshold=threshold)
        else:
            result = supabase_gate.filter_and_sync(run, threshold=threshold)

        # Compact the flagged duplicates for the GUI preview.
        skipped = [
            {
                "question": str(item["question"].get("question", ""))[:160],
                "score": round(float(item["score"]), 1),
                "source": item.get("source", ""),
            }
            for item in result.flagged
        ]

        if json_events:
            _emit({
                "event": "push_preview" if dry_run else "push_pushed",
                "would_push": result.pushed,
                "would_skip": skipped,
                "submitted": result.submitted,
                "filtered": result.filtered,
            })
            _emit({
                "event": "push_done",
                "ok": True,
                "dry_run": dry_run,
                "pushed": result.pushed,
                "filtered": result.filtered,
                "first_question_number": result.first_question_number,
                "last_question_number": result.last_question_number,
            })
        else:
            verb = "Would push" if dry_run else "Pushed"
            console.print(
                f"[green]{verb}[/green] {result.pushed} question(s); "
                f"{result.filtered} skipped as duplicates "
                f"(threshold {threshold})."
            )
            if dry_run and skipped:
                console.print("\n[yellow]Duplicates that would be skipped:[/yellow]")
                for s in skipped:
                    console.print(f"  [{s['score']}] ({s['source']}) {s['question']}")

    except typer.Exit:
        raise
    except Exception as exc:
        if json_events:
            _emit({"event": "push_done", "ok": False, "message": str(exc)})
        else:
            err_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1)

if __name__ == "__main__":
    app()
