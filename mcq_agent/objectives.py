"""
Module: objectives.py
Chunked source analysis → compact concepts and learning objectives.

    SourceBundle ─▶ resolve_scope() ─▶ unit/section chunks ─▶ one small structured
    analysis call per chunk (cached) ─▶ validate provenance ─▶ merge ─▶ AnalysisArtifact

Replaces the single whole-document Analyzer call for the new pipeline: each
chunk holds at most settings.analysis_chunk_chars of in-scope source and asks
for at most a handful of concepts and objectives, so a long document becomes
more chunks instead of one oversized output.

Provenance is enforced, not trusted: an objective may only cite section ids
that were in its chunk (and therefore in scope); citations of anything else
are dropped, and an objective left with no valid citation is discarded.
Each objective carries source_refs (supporting sections) and scope_refs (the
slides — or, without a PPT, the sections — that put it in scope).

Difficulty eligibility is enforced, not trusted either: for each objective the
Analyzer reports the highest Bloom level a fair question can reach from the
cited source (cognitive_level) and, for every difficulty level it claims, the
evidence in the source that supports it. A claimed level is kept only when it
has evidence and the cognitive level reaches the level's distinguishing Bloom
level from the spec (eligible_levels); dropped claims are listed as warnings.

Objective capacity is estimated, grounded and kept conservative: the Analyzer
lists the genuinely distinct assessment points the cited sections offer for
each objective. A point survives only if most of its content words occur in
the chunk's source text; near-duplicate points merge; low confidence halves
the count; settings.analysis_max_objective_capacity caps it
(estimate_capacity). Phase 4 uses it as the objective's family capacity
across all pools.

Variant feasibility is estimated separately from capacity: the Analyzer lists
the genuinely different cases, situations or reasoning paths the cited
sections give for assessing the objective, each with the difficulty levels it
serves. Grounded, de-duplicated cases are counted per difficulty
(variant_feasibility) — the most distinct versions of one family the planner
may ask for at that level.

Taught vs derived: the Analyzer separates formulas/relationships the source
states explicitly (taught) from ones that only follow from it (derived, with
their basis). A "taught" claim that cannot be found in the cited text is
relabelled as not stated in the source, with a warning — so a qualitative
statement ("R_total is less than the smallest") is never presented as a taught
formula.

Chunk results are cached in storage.analysis_cache under a key covering the
chunk's source text, unit, source mode, provider/model, prompt, schema and
analysis settings; changing any of them re-analyses only the affected chunks.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from typing import Literal
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import structlog
from pydantic import BaseModel, Field
from rapidfuzz import fuzz

from . import storage
from .blueprint import Objective
from .config import Settings
from .llm_client import LLMClient, TokenUsage, round_cost, sum_usage, usage_from_error
from .scope import ScopeArtifact, ScopeMatcher, generation_sections, resolve_scope
from .sources import SourceBundle, SourceSection
from .spec import AssessmentSpec

log = structlog.get_logger(__name__)

# Bump to invalidate every cached chunk analysis / scope match.
ANALYSIS_VERSION = 5          # 2: difficulty evidence; 3: capacity; 4: variation + taught/derived;
                              # 5: variation reasoning paths, taught/uncertain/unsupported
BLOOM_ORDER = ["remember", "understand", "apply", "analyze", "evaluate", "create"]
Bloom = Literal["remember", "understand", "apply", "analyze", "evaluate", "create"]
# Whole-string similarity (rapidfuzz ratio) at which two concepts/objectives from
# different chunks merge. Deliberately strict: token_set_ratio treats strings
# differing in one token as near-identical and would merge distinct objectives.
_MERGE_SIMILARITY = 92


# ---------------------------------------------------------------------------
# LLM response models
# ---------------------------------------------------------------------------


class ChunkConcept(BaseModel):
    name: str = Field(description="Short concept name, at most 6 words.")
    summary: str = Field(description="One sentence, at most 25 words, in the source's terms.")
    section_ids: list[str] = Field(description="Ids of the sections that teach it.")


class DifficultyClaim(BaseModel):
    level: str = Field(description="A difficulty level id.")
    evidence: str = Field(description="One sentence: what the cited sections provide that a "
                                      "question at this level would require (e.g. which "
                                      "conditions or steps must be combined).")


class CapacityClaim(BaseModel):
    assessment_points: list[str] = Field(
        description="Each GENUINELY DIFFERENT point a question on this objective could assess, "
                    "taken from the cited sections (at most 12 words each). Do not split one "
                    "point into several or list rewordings of the same point.")
    confidence: Literal["low", "medium", "high"] = Field(
        description="How sure you are that these points are really distinct.")


class VariationCase(BaseModel):
    case: str = Field(description="The case, condition, fact or example as the cited sections "
                                  "name it, in the source's own words (at most 15 words).")
    reasoning: str = Field(description="The reasoning a student must carry out for this case, in "
                                       "the source's terms. Cases needing the same reasoning are "
                                       "ONE case: name all their examples in `case`.")
    levels: list[str] = Field(description="Difficulty level ids this case can serve.")


class ChunkObjective(BaseModel):
    objective: str = Field(description="One sentence, at most 25 words, starting with a verb.")
    concept: str = Field(description="The concept name it belongs to.")
    section_ids: list[str] = Field(description="Ids of the sections that support it.")
    cognitive_level: Bloom = Field(description="The HIGHEST Bloom level a fair question on this "
                                               "objective can reach using ONLY the cited sections.")
    difficulty_support: list[DifficultyClaim] = Field(
        description="Each difficulty level this objective can support, with its evidence.")
    capacity: CapacityClaim = Field(
        description="The distinct assessment points the cited sections support (be conservative).")
    variation: list[VariationCase] = Field(
        description="Genuinely different cases, situations or reasoning paths the cited sections "
                    "provide for assessing this objective. Changing numbers, names or wording of "
                    "the same case is NOT a different case. Be conservative.")
    taught: list[str] = Field(
        description="Formulas, rules and relationships the cited sections state EXPLICITLY, "
                    "copied as written.")
    derived: list[str] = Field(
        description="Relationships a question may need that the cited sections do NOT state but "
                    "that follow validly from what they state, each as '<relationship> — derived "
                    "from: <stated facts>'. Empty if none.")


class ChunkAnalysis(BaseModel):
    concepts: list[ChunkConcept]
    objectives: list[ChunkObjective]


class ScopeMatchVerdict(BaseModel):
    slide_ids: list[str] = Field(description="Ids of the slides the section gives depth for.")
    reason: str = Field(description="One short sentence.")


# ---------------------------------------------------------------------------
# Artifact
# ---------------------------------------------------------------------------


class Concept(BaseModel):
    name: str
    unit: str
    summary: str
    source_refs: list[str]


class ObjectiveCapacity(BaseModel):
    """How many distinct question families an objective can carry (all pools together)."""
    max_distinct_assessment_points: int
    evidence: list[str]                          # the grounded, distinct points
    confidence: Literal["low", "medium", "high"]


class LearningObjective(BaseModel):
    objective_id: str
    objective: str
    unit: str
    segment: str | None = None          # omitted from the compact JSON when unset
    topic: str
    source_refs: list[str]
    scope_refs: list[str]
    difficulty_levels: list[str]
    cognitive_level: str | None = None            # None in version-1 artifacts
    difficulty_evidence: dict[str, str] = {}
    capacity: ObjectiveCapacity | None = None     # None before analysis version 3
    # Analysis version 4 (None / empty before):
    variant_feasibility: dict[str, int] | None = None   # difficulty → distinct versions
    variation_evidence: list[dict] = []           # distinct paths: {"reasoning", "cases", "levels"}
    taught: list[str] = []                        # stated explicitly in the cited source
    derived: list[str] = []                       # follows from it (labelled, with basis)
    uncertain: list[str] = []                     # partly supported, or basis missing/ungrounded
    unsupported: list[str] = []                   # claimed as taught, not found in the source


class ChunkRecord(BaseModel):
    id: str
    unit: str
    section_ids: list[str]
    chars: int
    cached: bool


class AnalysisArtifact(BaseModel):
    """Structured Phase 3 output: resolved scope + compact concepts and objectives."""
    subject: str
    module: str
    source_mode: str
    ppt_supplied: bool
    files: dict[str, str]
    scope: ScopeArtifact
    concepts: list[Concept]
    objectives: list[LearningObjective]
    chunks: list[ChunkRecord]
    warnings: list[str] = []
    usage: dict[str, float | str | None] = {}

    def to_json(self, indent: int | None = 2) -> str:
        """Serialised artifact; unset (None) fields are omitted to keep it compact."""
        return self.model_dump_json(indent=indent, exclude_none=True)

    def to_blueprint_objectives(self) -> list[Objective]:
        """Objectives for blueprint.plan() — Phase 4's input."""
        return [Objective(id=o.objective_id, unit=o.unit, text=o.objective, segment=o.segment,
                          topic=o.topic, source_refs=o.source_refs, scope_refs=o.scope_refs,
                          difficulty_levels=o.difficulty_levels,
                          capacity=o.capacity.max_distinct_assessment_points
                          if o.capacity else None,
                          variant_feasibility=o.variant_feasibility)
                for o in self.objectives]


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------


class Chunk(BaseModel):
    id: str
    unit: str
    section_ids: list[str]
    text: str


def _ordered_sections(bundle: SourceBundle, scope: ScopeArtifact, unit: str) -> list[SourceSection]:
    """A unit's in-scope sections in teaching order (slides lead their depth sections)."""
    sections = generation_sections(bundle, scope, unit=unit)
    if bundle.ppt is None:
        return sections
    by_id = {s.id: s for s in sections}
    ordered: list[SourceSection] = []
    for item in scope.items:
        if item.unit != unit:
            continue
        for section_id in item.scope_refs + item.depth_refs:
            if section_id in by_id and by_id[section_id] not in ordered:
                ordered.append(by_id[section_id])
    return ordered + [s for s in sections if s not in ordered]


def _wrap_long_line(line: str, max_chars: int) -> list[str]:
    """Cut a single over-long line at word boundaries (never mid-word unless unavoidable)."""
    if len(line) <= max_chars:
        return [line]
    pieces, current = [], ""
    for word in line.split(" "):
        while len(word) > max_chars:                   # pathological unbroken token
            if current:
                pieces.append(current)
                current = ""
            pieces.append(word[:max_chars])
            word = word[max_chars:]
        if current and len(current) + len(word) + 1 > max_chars:
            pieces.append(current)
            current = ""
        current = f"{current} {word}" if current else word
    if current:
        pieces.append(current)
    return pieces


def _split_oversized(section: SourceSection, max_chars: int) -> list[str]:
    """A section longer than a chunk, cut at line (then word) boundaries; each part keeps its id."""
    rendered = section.render()
    if len(rendered) <= max_chars:
        return [rendered]
    budget = max(max_chars - 80, 200)                  # room for the "(continued …)" marker
    lines = [piece for line in rendered.split("\n") for piece in _wrap_long_line(line, budget)]
    parts, current = [], ""
    for line in lines:
        if current and len(current) + len(line) + 1 > budget:
            parts.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    parts.append(current)
    return [part if i == 0 else f"[{section.id}] (continued, part {i + 1}/{len(parts)})\n{part}"
            for i, part in enumerate(parts)]


def build_chunks(bundle: SourceBundle, scope: ScopeArtifact, max_chars: int) -> list[Chunk]:
    """Pack each unit's in-scope sections into chunks of at most *max_chars*."""
    chunks: list[Chunk] = []
    for unit in scope.units:
        pieces = [(s.id, text) for s in _ordered_sections(bundle, scope, unit.unit)
                  for text in _split_oversized(s, max_chars)]
        current_ids: list[str] = []
        current_text: list[str] = []
        size = 0
        for section_id, text in pieces:
            if current_text and size + len(text) + 2 > max_chars:
                chunks.append(Chunk(id=f"{unit.unit}:chunk-{len(chunks) + 1}", unit=unit.unit,
                                    section_ids=current_ids, text="\n\n".join(current_text)))
                current_ids, current_text, size = [], [], 0
            if section_id not in current_ids:
                current_ids.append(section_id)
            current_text.append(text)
            size += len(text) + 2
        if current_text:
            chunks.append(Chunk(id=f"{unit.unit}:chunk-{len(chunks) + 1}", unit=unit.unit,
                                section_ids=current_ids, text="\n\n".join(current_text)))
    return chunks


# ---------------------------------------------------------------------------
# LLM calls (cached)
# ---------------------------------------------------------------------------


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _prompt(settings: Settings, name: str) -> str:
    return (Path(settings.prompts_dir) / name).read_text(encoding="utf-8")


def chunk_cache_parts(chunk: Chunk, spec: AssessmentSpec, settings: Settings,
                      source_mode: str, template: str) -> dict:
    """Everything that shapes a chunk's analysis — the cache key inputs."""
    return {
        "kind": "chunk_objectives",
        "version": ANALYSIS_VERSION,
        "chunk_sha256": _sha(chunk.text),
        "unit": chunk.unit,
        "unit_title": next(u.title for u in spec.units if u.id == chunk.unit),
        "subject": spec.subject,
        "source_mode": source_mode,
        "provider": settings.resolved_analyzer_provider().value,
        "model": settings.resolved_analyzer_model(),
        "prompt_sha256": _sha(template),
        "schema_sha256": _sha(json.dumps(ChunkAnalysis.model_json_schema(), sort_keys=True)),
        "temperature": settings.analyzer_temperature,
        "max_tokens": settings.analysis_max_tokens,
        "max_concepts": settings.analysis_max_concepts_per_chunk,
        "max_objectives": settings.analysis_max_objectives_per_chunk,
        "difficulty_levels": [[d.id, d.description] for d in spec.difficulty_levels],
    }


def _analyze_chunk(chunk: Chunk, spec: AssessmentSpec, settings: Settings, client: LLMClient,
                   source_mode: str, template: str,
                   db_path: Path | None) -> tuple[ChunkAnalysis, TokenUsage | None, bool]:
    parts = chunk_cache_parts(chunk, spec, settings, source_mode, template)
    key = storage.concept_map_cache_key(parts)
    if db_path is not None:
        cached = storage.get_cached_analysis(key, db_path)
        if cached is not None:
            return ChunkAnalysis.model_validate(cached), None, True
    needed = required_bloom(spec)
    levels = "\n".join(f"     - {d.id}: {d.description}"
                       + (f" (needs cognitive_level {needed[d.id]} or higher)" if needed[d.id] else "")
                       for d in spec.difficulty_levels)
    prompt = (template
              .replace("{subject}", spec.subject)
              .replace("{unit_title}", parts["unit_title"])
              .replace("{sections}", chunk.text)
              .replace("{max_concepts}", str(settings.analysis_max_concepts_per_chunk))
              .replace("{max_objectives}", str(settings.analysis_max_objectives_per_chunk))
              .replace("{difficulty_levels}", levels))
    analysis, usage = client.call(prompt=prompt, response_model=ChunkAnalysis,
                                  temperature=settings.analyzer_temperature,
                                  model=settings.resolved_analyzer_model(),
                                  max_tokens=settings.analysis_max_tokens)
    if db_path is not None:
        storage.save_cached_analysis(key, "chunk_objectives", parts,
                                     analysis.model_dump(), db_path)
    return analysis, usage, False


def make_llm_scope_matcher(client: LLMClient, settings: Settings, db_path: Path | None,
                           usages: list[TokenUsage]) -> ScopeMatcher:
    """LLM decision for Reading Material sections that match the PPT only ambiguously."""
    template = _prompt(settings, "scope_match.txt")

    def matcher(section: SourceSection, slides: list[SourceSection]) -> list[str]:
        slides_text = "\n\n".join(s.render() for s in slides)
        parts = {"kind": "scope_match", "version": ANALYSIS_VERSION,
                 "section_sha256": _sha(section.render()), "slides_sha256": _sha(slides_text),
                 "model": settings.resolved_analyzer_model(), "prompt_sha256": _sha(template)}
        key = storage.concept_map_cache_key(parts)
        if db_path is not None and (cached := storage.get_cached_analysis(key, db_path)):
            return cached["slide_ids"]
        prompt = template.replace("{section}", section.render()).replace("{slides}", slides_text)
        try:
            verdict, usage = client.call(prompt=prompt, response_model=ScopeMatchVerdict,
                                         temperature=0.0, model=settings.resolved_analyzer_model(),
                                         max_tokens=500)
        except Exception as exc:  # noqa: BLE001 — undecided ⇒ out of scope, never a crash
            usages.append(usage_from_error(exc, settings.resolved_analyzer_model()))
            return []
        usages.append(usage)
        if db_path is not None:
            storage.save_cached_analysis(key, "scope_match", parts, verdict.model_dump(), db_path)
        return verdict.slide_ids

    return matcher


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------


def required_bloom(spec: AssessmentSpec) -> dict[str, str | None]:
    """
    The Bloom level each difficulty level needs: its lowest Bloom level that no
    easier level already covers (e.g. easy → remember, medium → apply,
    hard → analyze). None when the spec gives no (known) Bloom levels.
    """
    out: dict[str, str | None] = {}
    covered: set[str] = set()
    for level in spec.difficulty_levels:
        known = [b for b in level.bloom_levels if b in BLOOM_ORDER]
        distinct = [b for b in known if b not in covered] or known
        out[level.id] = min(distinct, key=BLOOM_ORDER.index) if distinct else None
        covered |= set(known)
    return out


def eligible_levels(objective: ChunkObjective, spec: AssessmentSpec
                    ) -> tuple[dict[str, str], list[str]]:
    """Claimed levels that survive the eligibility rules → ({level: evidence}, dropped reasons)."""
    needed = required_bloom(spec)
    reach = BLOOM_ORDER.index(objective.cognitive_level)
    kept: dict[str, str] = {}
    dropped: list[str] = []
    for claim in objective.difficulty_support:
        if claim.level not in needed:
            continue
        if len(claim.evidence.split()) < 3:
            dropped.append(f"{claim.level}: no evidence")
        elif needed[claim.level] and BLOOM_ORDER.index(needed[claim.level]) > reach:
            dropped.append(f"{claim.level}: needs {needed[claim.level]}, objective reaches "
                           f"{objective.cognitive_level}")
        else:
            kept.setdefault(claim.level, claim.evidence.strip())
    return kept, dropped


_CONFIDENCE = ["low", "medium", "high"]
_STEM = re.compile(r"(?:ing|ed|es|s)$")
_SECTION_SPLIT = re.compile(r"(?m)^(?=\[(?:rm:section|ppt:slide)-\d+\] )")


def _content_words(text: str) -> set[str]:
    return {_STEM.sub("", w) for w in re.findall(r"[a-z][a-z0-9\-]{3,}", text.lower())}


def grounded_points(points: list[str], source_text: str) -> tuple[list[str], list[str]]:
    """Points whose content words mostly (≥ half) occur in the source → (kept, dropped);
    near-duplicate points (rapidfuzz token_set ≥ 85) are merged into the first."""
    source = _content_words(source_text)
    kept: list[str] = []
    dropped: list[str] = []
    for point in (p.strip() for p in points):
        words = _content_words(point)
        if not point or not words or len(words & source) / len(words) < 0.5:
            dropped.append(point)
        elif not any(fuzz.token_set_ratio(point.lower(), k.lower()) >= 85 for k in kept):
            kept.append(point)
    return kept, dropped


def _formula_text(text: str) -> str:
    text = re.sub(r"\*\*|__|`", "", text)                 # markdown emphasis / code marks
    text = text.lower().replace("×", "*").replace("·", "*").replace("÷", "/").replace("−", "-")
    return re.sub(r"\s+|…|\.\.\.", "", text.replace("≈", "="))


def equation_stated(equation: str, source_text: str) -> bool:
    """Strictly stated: the whole equation is written in the source — or, as in a table
    whose column header names the quantity, its exact right-hand side is written in a
    window of the source (a row and its header) that also names the left-hand side."""
    if stated_in_source(equation, source_text):
        return True
    lhs, _, rhs = re.split(r"([=≈])", equation, maxsplit=1)
    lhs_norm, rhs_norm = _formula_text(lhs), _formula_text(rhs)
    if not lhs_norm or not rhs_norm or not re.search(r"\d|[*/+-]", rhs_norm):
        return False
    return any(rhs_norm in _formula_text(w) and lhs_norm in _formula_text(w)
               for w in _windows(source_text, size=1))


def stated_in_source(statement: str, source_text: str) -> bool:
    """Is *statement* (a formula or rule) written in the source, allowing spacing and
    operator-symbol differences?"""
    item, source = _formula_text(statement), _formula_text(source_text)
    if not item:
        return False
    return item in source or fuzz.partial_ratio(item, source) >= 92


# -- taught vs derived ------------------------------------------------------

_STOP = {"the", "and", "for", "are", "its", "it's", "with", "that", "this", "from", "into",
         "can", "has", "have", "not", "but", "you", "your", "they", "their", "than", "then",
         "each", "every", "any", "all", "one", "may", "also", "only", "when", "which", "what",
         "will", "would", "could", "should", "been", "being", "was", "were", "does", "did",
         "how", "why", "use", "used", "uses", "using", "there", "these", "those", "such"}
TAUGHT_COVERAGE = 0.75        # content words of a prose claim found in one source window
UNCERTAIN_COVERAGE = 0.5


_TOKEN = re.compile(r"\d+(?:\.\d+)?|[=≈×÷*/+\-−·^²³()]|[A-Za-zΩµμ][A-Za-z0-9_Ωµμ]*|\S")
_OPERATOR = set("=≈×÷*/+-−·^²³()")


def _is_math_token(token: str) -> bool:
    """Numbers, operators and symbol-like names (V, R1, R_total, V_out, LDR, kΩ) — not words."""
    if token in _OPERATOR or re.fullmatch(r"\d+(?:\.\d+)?", token):
        return True
    if not re.fullmatch(r"[A-Za-zΩµμ][A-Za-z0-9_Ωµμ]*", token):
        return False
    return (len(token) <= 2 or "_" in token or any(c.isdigit() for c in token)
            or "Ω" in token or (token.isupper() and len(token) <= 5))


def equations(claim: str) -> list[str]:
    """The equation runs in a claim ('I = V / R' in '… with R close to zero, I = V / R
    becomes very large'): maximal runs of math tokens containing '=' or '≈'."""
    runs, current = [], []
    for token in _TOKEN.findall(claim):
        if _is_math_token(token):
            current.append(token)
            continue
        if any(t in ("=", "≈") for t in current):
            runs.append(current)
        current = []
    if any(t in ("=", "≈") for t in current):
        runs.append(current)
    out = []
    for run in runs:
        while run and run[0] in "=≈×÷*/+-−·^)":         # trim dangling edge symbols
            run = run[1:]
        while run and run[-1] in "=≈×÷*/+-−·^(":
            run = run[:-1]
        if run and run[0] == "(" and run.count("(") > run.count(")"):
            run = run[1:]
        if run and run[-1] == ")" and run.count(")") > run.count("("):
            run = run[:-1]
        if any(t in ("=", "≈") for t in run):
            out.append(" ".join(run))
    return out


def is_formula(claim: str) -> bool:
    """Does the claim state an equation ('R_total = R1 + R2', 'Runtime ≈ capacity ÷ current')?"""
    return bool(equations(claim)) or bool(re.search(r"[A-Za-z_)\]][^=≈]{0,40}[=≈]", claim))


def _claim_words(text: str) -> set[str]:
    words = re.findall(r"[a-z][a-z0-9'\-]{2,}", text.lower())
    return {_STEM.sub("", w) for w in words if w not in _STOP}


def _windows(source_text: str, size: int = 3) -> list[str]:
    """Runs of up to *size* consecutive non-empty lines; a table row also carries its
    table's header line (the first '|' line of its block), so column labels count."""
    lines = [l.strip() for l in source_text.splitlines() if l.strip()]
    windows, header = [], None
    for i, line in enumerate(lines):
        if "|" in line:
            header = header if (i and "|" in lines[i - 1]) else line
        else:
            header = None
        for n in range(1, size + 1):
            if i + n <= len(lines):
                block = lines[i:i + n]
                windows.append(" ".join(([header] if header and header != line else []) + block))
    return windows


def claim_support(claim: str, source_text: str) -> tuple[float, bool]:
    """(best share of the claim's content words found in one source window, whether every
    number in the claim appears in that window)."""
    words = _claim_words(claim)
    numbers = set(re.findall(r"\d+(?:\.\d+)?", claim.replace(",", "")))
    if not words:
        return 0.0, False
    best, best_numbers = 0.0, False
    for window in _windows(source_text):
        share = len(words & _claim_words(window)) / len(words)
        numbers_ok = numbers <= set(re.findall(r"\d+(?:\.\d+)?", window.replace(",", "")))
        if (share, numbers_ok) > (best, best_numbers):
            best, best_numbers = share, numbers_ok
    return best, best_numbers


def classify_claim(claim: str, source_text: str) -> str:
    """'taught' | 'uncertain' | 'unsupported'. Formulas must be written in the source
    (strict); prose and table rows need most of their content words — and every number —
    in one window of the source. Loose overlap is never enough to call a claim taught."""
    found = equations(claim)
    if found:
        # Every equation must be written in the source (strict); the prose around it is
        # then judged like any other prose.
        if not all(equation_stated(eq, source_text) for eq in found):
            return "unsupported"
        prose = claim
        for eq in found:
            prose = prose.replace(eq, " ")
        for token in set(t for eq in found for t in eq.split()):
            prose = re.sub(rf"(?<![\w]){re.escape(token)}(?![\w])", " ", prose)
        if len(_claim_words(prose)) < 3:
            return "taught"
        claim = prose
    elif is_formula(claim):
        return "taught" if stated_in_source(claim, source_text) else "unsupported"
    share, numbers_ok = claim_support(claim, source_text)
    if share >= TAUGHT_COVERAGE and numbers_ok:
        return "taught"
    if share >= UNCERTAIN_COVERAGE:
        return "uncertain"
    return "unsupported"


def split_taught(taught: list[str], derived: list[str], source_text: str) -> dict[str, list[str]]:
    """Sort the Analyzer's claims into taught / derived / uncertain / unsupported.

    A derived claim must name its basis ('… — derived from: <stated facts>') and every
    part of that basis must be supported by the source; otherwise it is uncertain."""
    out: dict[str, list[str]] = {"taught": [], "derived": [], "uncertain": [], "unsupported": []}
    for item in (t.strip() for t in taught if t.strip()):
        verdict = classify_claim(item, source_text)
        out[verdict].append(item if verdict != "uncertain"
                            else f"{item} — only partly found in the source")
    for item in (d.strip() for d in derived if d.strip()):
        if "derived from" not in item.lower():
            out["uncertain"].append(f"{item} — derivation basis not given")
            continue
        basis = item.lower().split("derived from", 1)[1].lstrip(" :")
        parts = [p.strip() for p in re.split(r";|\band\b|,(?![^()]*\))", basis) if p.strip()]
        if parts and all(classify_claim(p, source_text) != "unsupported" for p in parts):
            out["derived"].append(item)
        else:
            out["uncertain"].append(f"{item} — basis not found in the source")
    return out


# -- variant feasibility ----------------------------------------------------

# Generic question formats are not source-provided variation.
_QUESTION_FORMAT = re.compile(
    r"\b(?:from a list|list of (?:options|choices)|multiple[- ]choice|which of the following|"
    r"true or false|fill in the blank|the correct (?:option|answer|choice)|answer options?|"
    r"given a (?:described|description)|a described|question (?:type|format|stem))\b",
    re.IGNORECASE)
SAME_REASONING = 80           # rapidfuzz token_set_ratio at which two reasoning paths are one


def _same_reasoning(a: str, b: str) -> bool:
    return fuzz.token_set_ratio(" ".join(sorted(_claim_words(a))),
                                " ".join(sorted(_claim_words(b)))) >= SAME_REASONING


def grounded_cases(cases: list, source_text: str, levels: list[str]) -> list[dict]:
    """Distinct, source-grounded reasoning paths for an objective. Cases phrased as
    question formats or not grounded in the cited source are dropped; cases needing the
    same reasoning merge into one path that lists all their examples."""
    paths: list[dict] = []
    for case in cases:
        text, reasoning = case.case.strip(), (getattr(case, "reasoning", "") or "").strip()
        if not text or not reasoning or _QUESTION_FORMAT.search(text) \
                or _QUESTION_FORMAT.search(reasoning):
            continue
        if not grounded_points([text], source_text)[0]:
            continue
        case_levels = [lvl for lvl in (case.levels or levels) if lvl in levels]
        if not case_levels:
            continue
        twin = next((p for p in paths if _same_reasoning(p["reasoning"], reasoning)), None)
        if twin is None:
            paths.append({"reasoning": reasoning, "cases": [text], "levels": case_levels})
        else:
            if text not in twin["cases"]:
                twin["cases"].append(text)
            twin["levels"] = [lvl for lvl in levels if lvl in set(twin["levels"]) | set(case_levels)]
    return paths


def variant_feasibility(paths: list[dict], levels: list[str], ceiling: int) -> dict[str, int]:
    """Distinct versions supportable per difficulty: distinct reasoning paths at that level."""
    return {lvl: min(ceiling, sum(lvl in p["levels"] for p in paths)) for lvl in levels}


def estimate_capacity(points: list[str], confidence: str, ceiling: int) -> int:
    """Conservative family capacity: distinct grounded points, halved when confidence
    is low, never above *ceiling*, at least 1."""
    n = len(points)
    if confidence == "low":
        n //= 2
    return max(1, min(n, ceiling))


def _merge_into(items: list[dict], new: dict, text_key: str) -> None:
    for item in items:
        if item["unit"] == new["unit"] and fuzz.ratio(
                " ".join(item[text_key].lower().split()),
                " ".join(new[text_key].lower().split())) >= _MERGE_SIMILARITY:
            item["source_refs"] = list(dict.fromkeys(item["source_refs"] + new["source_refs"]))
            if "difficulty_levels" in item:
                item["difficulty_levels"] = list(dict.fromkeys(
                    item["difficulty_levels"] + new["difficulty_levels"]))
                item["difficulty_evidence"] = new["difficulty_evidence"] | item["difficulty_evidence"]
                item["cognitive_level"] = max(item["cognitive_level"], new["cognitive_level"],
                                              key=BLOOM_ORDER.index)
                for point in new["points"]:
                    if not any(fuzz.token_set_ratio(point.lower(), k.lower()) >= 85
                               for k in item["points"]):
                        item["points"].append(point)
                item["confidence"] = min(item["confidence"], new["confidence"],
                                         key=_CONFIDENCE.index)
                for path in new["cases"]:
                    twin = next((k for k in item["cases"]
                                 if _same_reasoning(k["reasoning"], path["reasoning"])), None)
                    if twin is None:
                        item["cases"].append(path)
                    else:
                        twin["cases"] = list(dict.fromkeys(twin["cases"] + path["cases"]))
                        twin["levels"] = sorted(set(twin["levels"]) | set(path["levels"]))
                for key in ("taught", "derived", "uncertain", "unsupported"):
                    item[key] = list(dict.fromkeys(item[key] + new[key]))
            return
    items.append(new)


def merge_chunk_results(
    results: list[tuple[Chunk, ChunkAnalysis]],
    spec: AssessmentSpec,
    scope: ScopeArtifact,
    settings: Settings,
) -> tuple[list[Concept], list[LearningObjective], list[str]]:
    """Validate citations against each chunk, merge across chunks, assign ids."""
    warnings: list[str] = []
    level_ids = [d.id for d in spec.difficulty_levels]
    order = {s.section_id: i for i, s in enumerate(scope.sections)}
    concepts: list[dict] = []
    objectives: list[dict] = []

    for chunk, analysis in results:
        allowed = set(chunk.section_ids)
        for concept in analysis.concepts[: settings.analysis_max_concepts_per_chunk]:
            refs = [s for s in dict.fromkeys(concept.section_ids) if s in allowed]
            if refs:
                _merge_into(concepts, {"name": concept.name.strip(), "unit": chunk.unit,
                                       "summary": concept.summary.strip(),
                                       "source_refs": refs}, "name")
        for objective in analysis.objectives[: settings.analysis_max_objectives_per_chunk]:
            refs = [s for s in dict.fromkeys(objective.section_ids) if s in allowed]
            dropped = set(objective.section_ids) - allowed
            if dropped:
                warnings.append(f"{chunk.id}: dropped citation(s) outside the chunk "
                                f"{sorted(dropped)} for objective '{objective.objective[:60]}'")
            if not refs:
                warnings.append(f"{chunk.id}: discarded objective with no valid source: "
                                f"'{objective.objective[:60]}'")
                continue
            evidence, dropped_levels = eligible_levels(objective, spec)
            if dropped_levels:
                warnings.append(f"{chunk.id}: difficulty not eligible for "
                                f"'{objective.objective[:60]}': {'; '.join(dropped_levels)}")
            levels = [lvl for lvl in level_ids if lvl in evidence]
            if not levels:
                warnings.append(f"{chunk.id}: discarded objective with no eligible difficulty: "
                                f"'{objective.objective[:60]}'")
                continue
            cited = "\n".join(part for part in _SECTION_SPLIT.split(chunk.text)
                              if any(part.startswith(f"[{r}]") for r in refs)) or chunk.text
            points, ungrounded = grounded_points(objective.capacity.assessment_points, cited)
            if ungrounded:
                warnings.append(f"{chunk.id}: {len(ungrounded)} assessment point(s) not grounded in "
                                f"the cited source for '{objective.objective[:60]}'")
            cases = grounded_cases(objective.variation, cited, levels)
            claims = split_taught(objective.taught, objective.derived, cited)
            if claims["unsupported"]:
                warnings.append(f"{chunk.id}: {len(claims['unsupported'])} claimed-as-taught "
                                f"statement(s) not supported by the cited source for "
                                f"'{objective.objective[:60]}': {claims['unsupported']}")
            if claims["uncertain"]:
                warnings.append(f"{chunk.id}: {len(claims['uncertain'])} uncertain claim(s) for "
                                f"'{objective.objective[:60]}'")
            _merge_into(objectives, {"objective": objective.objective.strip(),
                                     "topic": objective.concept.strip(), "unit": chunk.unit,
                                     "source_refs": refs, "difficulty_levels": levels,
                                     "difficulty_evidence": evidence,
                                     "cognitive_level": objective.cognitive_level,
                                     "points": points,
                                     "confidence": objective.capacity.confidence,
                                     "cases": cases, **claims},
                        "objective")

    final_concepts = [Concept(**c) for c in concepts]
    final_objectives: list[LearningObjective] = []
    per_unit: Counter[str] = Counter()
    for item in sorted(objectives, key=lambda o: (o["unit"], min(order[r] for r in o["source_refs"]))):
        per_unit[item["unit"]] += 1
        refs = sorted(item["source_refs"], key=order.__getitem__)
        segments = Counter(scope.section(r).segment for r in refs if scope.section(r).segment)
        scope_refs = list(dict.fromkeys(r for ref in refs for r in scope.section(ref).scope_refs))
        final_objectives.append(LearningObjective(
            objective_id=f"OBJ-{item['unit']}-{per_unit[item['unit']]:03d}",
            objective=item["objective"], unit=item["unit"],
            segment=segments.most_common(1)[0][0] if segments else None,
            topic=item["topic"], source_refs=refs, scope_refs=scope_refs,
            difficulty_levels=[lvl for lvl in level_ids if lvl in item["difficulty_levels"]],
            cognitive_level=item["cognitive_level"],
            difficulty_evidence=item["difficulty_evidence"],
            capacity=ObjectiveCapacity(
                max_distinct_assessment_points=estimate_capacity(
                    item["points"], item["confidence"], settings.analysis_max_objective_capacity),
                evidence=item["points"], confidence=item["confidence"]),
            variant_feasibility=variant_feasibility(
                item["cases"], [lvl for lvl in level_ids if lvl in item["difficulty_levels"]],
                settings.analysis_max_variant_feasibility),
            variation_evidence=item["cases"], taught=item["taught"], derived=item["derived"],
            uncertain=item["uncertain"], unsupported=item["unsupported"]))
    return final_concepts, final_objectives, warnings


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def analyze_sources(
    bundle: SourceBundle,
    spec: AssessmentSpec,
    settings: Settings,
    client: LLMClient | None,
    db_path: Path | None = None,
    *,
    unit_override: str | None = None,
    scope_only: bool = False,
) -> AnalysisArtifact:
    """
    Source bundle → resolved scope → (unless scope_only) chunked concepts and
    learning objectives. client may be None for scope_only runs; without a
    client, ambiguous RM ↔ PPT matches are excluded rather than LLM-decided.
    """
    usages: list[TokenUsage] = []
    matcher = (make_llm_scope_matcher(client, settings, db_path, usages)
               if client is not None and bundle.ppt is not None else None)
    scope = resolve_scope(bundle, spec, unit_override=unit_override, matcher=matcher)
    warnings = list(scope.warnings)
    concepts: list[Concept] = []
    objectives: list[LearningObjective] = []
    records: list[ChunkRecord] = []

    if not scope_only:
        if client is None:
            raise ValueError("an LLM client is required unless scope_only=True")
        template = _prompt(settings, "objectives.txt")
        chunks = build_chunks(bundle, scope, settings.analysis_chunk_chars)
        log.info("analysis_chunks", chunks=len(chunks),
                 chars=[len(c.text) for c in chunks])
        with ThreadPoolExecutor(max_workers=settings.critic_concurrency) as pool:
            outcomes = list(pool.map(
                lambda c: _analyze_chunk(c, spec, settings, client, bundle.source_mode,
                                         template, db_path), chunks))
        for chunk, (_analysis, usage, cached) in zip(chunks, outcomes):
            if usage is not None:
                usages.append(usage)
            records.append(ChunkRecord(id=chunk.id, unit=chunk.unit,
                                       section_ids=chunk.section_ids, chars=len(chunk.text),
                                       cached=cached))
        concepts, objectives, merge_warnings = merge_chunk_results(
            [(chunk, analysis) for chunk, (analysis, _u, _c) in zip(chunks, outcomes)],
            spec, scope, settings)
        warnings += merge_warnings

    total = sum_usage(usages)
    if total.total_tokens == 0:     # scope-only or fully cached: nothing to price
        cost = 0.0
    else:
        pricing = settings.stage_pricing("analyzer")
        cost = LLMClient.estimate_cost(total, pricing.input_per_million_tokens,
                                       pricing.output_per_million_tokens)
    return AnalysisArtifact(
        subject=spec.subject, module=spec.module, source_mode=bundle.source_mode,
        ppt_supplied=bundle.ppt_supplied, files=scope.files, scope=scope,
        concepts=concepts, objectives=objectives, chunks=records, warnings=warnings,
        usage={"api_calls": total.api_calls, "input_tokens": total.input_tokens,
               "output_tokens": total.output_tokens, "cost_usd": round_cost(cost),
               **({"provider": settings.resolved_analyzer_provider().value,
                   "model": settings.resolved_analyzer_model()} if total.api_calls else {})},
    )
