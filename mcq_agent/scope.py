"""
Module: scope.py
Scope resolution: which source sections may become question material, for which
configured unit and segment, and on what authority.

    SourceBundle + AssessmentSpec ──▶ resolve_scope() ──▶ ScopeArtifact

Steps (all deterministic unless stated):

1. Exclusions — a section whose heading path matches one of the spec's
   sources.excluded_heading_patterns is out of scope (and so are its
   subsections). Nothing else is excluded; heading-only sections with no
   content are simply marked "no_content".
2. Units — sections map to the spec's configured units, in priority order:
   an explicit unit override (one unit for the whole bundle) → the units'
   configured headings → the only configured unit → a unit whose title matches
   the section's top-level heading. A section none of these place is reported
   as unassigned — never guessed — and cannot become question material.
3. Source mode —
     rm_only:     the Reading Material defines scope and depth.
     rm_with_ppt: in-scope slides define the scope. Each Reading Material
                  section is matched to slides by a deterministic score (title
                  similarity / weighted content-word overlap); ambiguous scores
                  go to an LLM matcher when one is supplied and allowed;
                  unmatched sections are out of scope ("not_in_ppt_scope").
4. Segments — per unit: the segments' configured headings → the spec's
   segment_fallback (split_even) → "unresolved". The method used is recorded.

generation_sections() is the only gateway from a bundle to question-generation
material, and it returns in-scope sections only: out-of-scope Reading Material
never reaches a prompt, not even as background for distractors.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Callable

from pydantic import BaseModel
from rapidfuzz import fuzz

from .similarity import _STOP_WORDS, _SUFFIX
from .sources import SourceBundle, SourceMode, SourceSection
from .spec import AssessmentSpec, Unit

UNIT_TITLE_MATCH = 85            # token_set_ratio for unit title ↔ top-level heading
SLIDE_TITLE_MATCH = 85           # token_set_ratio for slide title ↔ section title


class SectionScope(BaseModel):
    section_id: str
    source_type: str
    title: str
    unit: str | None = None
    unit_method: str | None = None
    segment: str | None = None
    in_scope: bool
    reason: str | None = None            # why not in scope
    scope_refs: list[str] = []           # what establishes the scope (slides, or itself)
    match_method: str | None = None      # rm_with_ppt: deterministic | llm
    match_score: float | None = None


class SegmentResolution(BaseModel):
    method: str                           # explicit_headings | split_even | unresolved
    section_ids: list[str]


class UnitResolution(BaseModel):
    unit: str
    title: str
    methods: list[str]                    # how its sections were assigned
    section_ids: list[str]                # in-scope sections
    segments: dict[str, SegmentResolution] = {}


class ScopeItem(BaseModel):
    """rm_with_ppt only: one slide that establishes scope, with the Reading
    Material sections that give it depth. In rm_only mode each in-scope section
    is its own scope (ScopeArtifact.sections) and no items are built."""
    id: str
    title: str
    unit: str
    segment: str | None = None
    scope_refs: list[str]                 # the slide or section establishing it
    depth_refs: list[str]                 # Reading Material sections giving depth
    ppt_only: bool = False                # rm_with_ppt: no Reading Material matched


class ScopeArtifact(BaseModel):
    source_mode: SourceMode
    ppt_supplied: bool
    files: dict[str, str]                 # file → sha256
    units: list[UnitResolution]
    sections: list[SectionScope]
    items: list[ScopeItem]
    warnings: list[str] = []

    def section(self, section_id: str) -> SectionScope:
        return next(s for s in self.sections if s.section_id == section_id)

    def in_scope_ids(self, unit: str | None = None, segment: str | None = None) -> list[str]:
        return [s.section_id for s in self.sections if s.in_scope
                and (unit is None or s.unit == unit)
                and (segment is None or s.segment == segment)]


# A matcher decides ambiguous RM-section ↔ slide matches: (section, candidate
# slides) → ids of the slides the section gives depth for (possibly none).
ScopeMatcher = Callable[[SourceSection, list[SourceSection]], list[str]]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def _words(text: str) -> set[str]:
    words = re.findall(r"[a-z][a-z\-]{2,}", text.lower())
    return {_SUFFIX.sub("", w) for w in words if w not in _STOP_WORDS}


def _section_words(section: SourceSection) -> set[str]:
    table_text = " ".join(c for t in section.tables for row in t.rows for c in row)
    return _words(" ".join([section.title, section.text, table_text]))


def _excluded(section: SourceSection, patterns: list[re.Pattern]) -> str | None:
    for heading in section.heading_path:
        for pattern in patterns:
            if pattern.search(heading.strip()):
                return pattern.pattern
    return None


def _heading_match(section: SourceSection, headings: list[str]) -> bool:
    wanted = {_norm(h) for h in headings}
    return any(_norm(h) in wanted for h in section.heading_path)


# ---------------------------------------------------------------------------
# Units
# ---------------------------------------------------------------------------


def _assign_unit(section: SourceSection, spec: AssessmentSpec,
                 unit_override: str | None) -> tuple[str | None, str | None]:
    if unit_override is not None:
        return unit_override, "assigned"
    explicit = [u for u in spec.units if u.headings and _heading_match(section, u.headings)]
    if explicit:
        return explicit[0].id, "explicit_headings"
    unconfigured = [u for u in spec.units if not u.headings]
    if len(spec.units) == 1 and unconfigured:
        return spec.units[0].id, "single_unit"
    top = section.heading_path[0] if section.heading_path else ""
    if top:
        for unit in unconfigured:
            if fuzz.token_set_ratio(_norm(unit.title), _norm(top)) >= UNIT_TITLE_MATCH:
                return unit.id, "title_match"
    return None, None


# ---------------------------------------------------------------------------
# RM ↔ PPT matching
# ---------------------------------------------------------------------------


def _match_scores(rm_sections: list[SourceSection],
                  slides: list[SourceSection]) -> dict[str, dict[str, float]]:
    """section id → slide id → score (0-1): max(title similarity, weighted overlap).

    Overlap is the share of a slide's distinctive words (weighted by inverse
    frequency across Reading Material sections) that the section contains, so
    words every section uses carry little weight.
    """
    rm_words = {s.id: _section_words(s) for s in rm_sections}
    document_freq = Counter(w for words in rm_words.values() for w in words)
    n = max(len(rm_sections), 1)

    def idf(word: str) -> float:
        return math.log((n + 1) / (document_freq.get(word, 0) + 1)) + 1

    scores: dict[str, dict[str, float]] = {}
    for section in rm_sections:
        scores[section.id] = {}
        for slide in slides:
            slide_words = _section_words(slide)
            total = sum(idf(w) for w in slide_words) or 1.0
            overlap = sum(idf(w) for w in slide_words & rm_words[section.id]) / total
            title = 0.0
            if slide.title and section.title:
                ratio = fuzz.token_set_ratio(_norm(slide.title), _norm(section.title))
                title = ratio / 100 if ratio >= SLIDE_TITLE_MATCH else 0.0
            scores[section.id][slide.id] = round(max(title, overlap), 3)
    return scores


# ---------------------------------------------------------------------------
# Segments
# ---------------------------------------------------------------------------


def _split_even(ordered: list[SourceSection], parts: int) -> list[list[str]]:
    """Contiguous split of *ordered* into *parts* groups of roughly equal word count."""
    total = sum(max(s.word_count, 1) for s in ordered)
    groups: list[list[str]] = [[] for _ in range(parts)]
    running = 0
    for section in ordered:
        index = min(int(running * parts / total), parts - 1) if total else 0
        groups[index].append(section.id)
        running += max(section.word_count, 1)
    return groups


def _resolve_segments(unit: Unit, scopes: dict[str, SectionScope],
                      bundle: SourceBundle, spec: AssessmentSpec,
                      warnings: list[str]) -> dict[str, SegmentResolution]:
    if not unit.segments:
        return {}
    members = [bundle.section(s.section_id) for s in scopes.values()
               if s.in_scope and s.unit == unit.id]
    resolution: dict[str, SegmentResolution] = {}

    if any(seg.headings for seg in unit.segments):
        for seg in unit.segments:
            ids = [s.id for s in members if seg.headings and _heading_match(s, seg.headings)]
            for section_id in ids:
                scopes[section_id].segment = seg.id
            resolution[seg.id] = SegmentResolution(method="explicit_headings", section_ids=ids)
            if not ids:
                warnings.append(f"unit {unit.id}: segment {seg.id} matched no in-scope section "
                                "(check its headings)")
        orphans = [s.id for s in members if scopes[s.id].segment is None]
        if orphans:
            warnings.append(f"unit {unit.id}: {len(orphans)} in-scope section(s) belong to no "
                            f"configured segment: {orphans}")
        return resolution

    if spec.segment_fallback == "split_even":
        # rm_with_ppt: slides carry the teaching order; RM sections follow their slide.
        anchors = [s for s in members if s.source_type == "ppt"] or members
        groups = _split_even(sorted(anchors, key=lambda s: s.order), len(unit.segments))
        slide_segment = {}
        for seg, ids in zip(unit.segments, groups):
            for section_id in ids:
                scopes[section_id].segment = seg.id
                slide_segment[section_id] = seg.id
        for section in members:
            scope = scopes[section.id]
            if scope.segment is None and scope.scope_refs:
                scope.segment = next((slide_segment[r] for r in scope.scope_refs
                                      if r in slide_segment), None)
        for seg in unit.segments:
            resolution[seg.id] = SegmentResolution(
                method="split_even",
                section_ids=[s.id for s in members if scopes[s.id].segment == seg.id])
        return resolution

    warnings.append(f"unit {unit.id}: segments {[s.id for s in unit.segments]} list no headings "
                    "and segment_fallback is 'none' — segments unresolved")
    return {seg.id: SegmentResolution(method="unresolved", section_ids=[])
            for seg in unit.segments}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def resolve_scope(
    bundle: SourceBundle,
    spec: AssessmentSpec,
    *,
    unit_override: str | None = None,
    matcher: ScopeMatcher | None = None,
) -> ScopeArtifact:
    """Resolve what is in scope, for which unit and segment. See the module docstring."""
    if unit_override is not None and unit_override not in {u.id for u in spec.units}:
        raise ValueError(f"unknown unit '{unit_override}' (configured: "
                         f"{[u.id for u in spec.units]})")
    policy = spec.sources
    patterns = [re.compile(p) for p in policy.excluded_heading_patterns]
    warnings: list[str] = []
    scopes: dict[str, SectionScope] = {}

    for section in bundle.sections:
        unit, method = _assign_unit(section, spec, unit_override)
        scope = SectionScope(section_id=section.id, source_type=section.source_type,
                             title=section.title, unit=unit, unit_method=method,
                             in_scope=False)
        excluded = _excluded(section, patterns)
        if excluded:
            scope.reason = f"excluded_heading: {excluded}"
        elif not section.has_content:
            scope.reason = "no_content"
        elif unit is None:
            scope.reason = "unassigned_unit"
        else:
            scope.in_scope = True
            scope.scope_refs = [section.id]
        scopes[section.id] = scope

    rm_sections = [s for s in bundle.reading_material.sections if scopes[s.id].in_scope]
    items: list[ScopeItem] = []

    if bundle.ppt is not None:
        # rm_only needs no items: each in-scope section is its own scope and depth,
        # which `sections` already records — repeating it would only bloat the artifact.
        # Slides the unit rules could not place are still matched; they then take
        # the unit of the Reading Material sections they match (below).
        slides = [s for s in bundle.ppt.sections
                  if scopes[s.id].in_scope or scopes[s.id].reason == "unassigned_unit"]
        scores = _match_scores(rm_sections, slides)
        allow_llm = matcher is not None and policy.llm_for_ambiguous_matches
        for section in rm_sections:
            scope = scopes[section.id]
            ranked = sorted(scores[section.id].items(), key=lambda kv: -kv[1])
            matched = [sid for sid, score in ranked if score >= policy.ppt_match_threshold]
            best = ranked[0][1] if ranked else 0.0
            scope.match_score = best
            if matched:
                scope.scope_refs, scope.match_method = matched, "deterministic"
            elif best >= policy.ppt_reject_threshold and allow_llm:
                candidates = [bundle.section(sid) for sid, score in ranked[:3]
                              if score >= policy.ppt_reject_threshold]
                chosen = [sid for sid in matcher(section, candidates)
                          if sid in {c.id for c in candidates}]
                scope.scope_refs, scope.match_method = chosen, "llm"
            else:
                scope.scope_refs = []
            if not scope.scope_refs:
                scope.in_scope = False
                scope.reason = ("not_in_ppt_scope" if best < policy.ppt_reject_threshold
                                or scope.match_method == "llm" else "ambiguous_unresolved")
        ambiguous = [s.section_id for s in scopes.values() if s.reason == "ambiguous_unresolved"]
        if ambiguous:
            warnings.append(f"{len(ambiguous)} Reading Material section(s) matched the PPT only "
                            f"ambiguously and were excluded (no LLM matcher): {ambiguous}")
        for slide in slides:
            slide_scope = scopes[slide.id]
            depth = [s.id for s in rm_sections
                     if scopes[s.id].in_scope and slide.id in scopes[s.id].scope_refs]
            if slide_scope.unit is None:
                units_of_depth = Counter(scopes[d].unit for d in depth)
                if units_of_depth:
                    slide_scope.unit = units_of_depth.most_common(1)[0][0]
                    slide_scope.unit_method = "matched_reading_material"
                    slide_scope.in_scope, slide_scope.reason = True, None
                    slide_scope.scope_refs = [slide.id]
                else:
                    continue                       # stays unassigned (reported below)
            items.append(ScopeItem(id=f"scope:{slide.id}", title=slide.title,
                                   unit=slide_scope.unit, segment=None,
                                   scope_refs=[slide.id], depth_refs=depth,
                                   ppt_only=not depth))

    unassigned = [s.section_id for s in scopes.values() if s.reason == "unassigned_unit"]
    if unassigned:
        warnings.append(f"{len(unassigned)} section(s) could not be mapped to a configured unit "
                        f"and are excluded: {unassigned}. Add unit headings to the spec or "
                        "pass an explicit unit.")

    units: list[UnitResolution] = []
    for unit in spec.units:
        segments = _resolve_segments(unit, scopes, bundle, spec, warnings)
        members = [s for s in scopes.values() if s.in_scope and s.unit == unit.id]
        units.append(UnitResolution(
            unit=unit.id, title=unit.title,
            methods=sorted({s.unit_method for s in members if s.unit_method}),
            section_ids=[s.section_id for s in members], segments=segments))
        if not members:
            warnings.append(f"unit {unit.id} ({unit.title}) has no in-scope source content")
    for item in items:
        item.segment = scopes[item.scope_refs[0]].segment

    files = {bundle.reading_material.file: bundle.reading_material.sha256}
    if bundle.ppt is not None:
        files[bundle.ppt.file] = bundle.ppt.sha256
    return ScopeArtifact(source_mode=bundle.source_mode, ppt_supplied=bundle.ppt_supplied,
                         files=files, units=units, sections=list(scopes.values()),
                         items=items, warnings=warnings)


def generation_sections(bundle: SourceBundle, scope: ScopeArtifact, unit: str | None = None,
                        segment: str | None = None) -> list[SourceSection]:
    """The ONLY way to get question-generation material: in-scope sections only."""
    allowed = set(scope.in_scope_ids(unit=unit, segment=segment))
    return [s for s in bundle.sections if s.id in allowed]


def render_generation_source(bundle: SourceBundle, scope: ScopeArtifact,
                             unit: str | None = None, segment: str | None = None,
                             include_notes: bool = False) -> str:
    """In-scope sections as prompt text, each marked with its section id."""
    return "\n\n".join(s.render(include_notes=include_notes)
                       for s in generation_sections(bundle, scope, unit, segment))
