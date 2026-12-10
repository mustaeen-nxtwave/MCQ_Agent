"""
Module: spec.py
The assessment specification — everything subject- or course-specific, as data.

The engine never branches on a subject, module or pool name. A spec (YAML,
see specs/applied_iot.yaml) declares:

  subject / module / units     — what is assessed, and the unit boundaries
  sources                      — Reading Material (required) + optional PPT policy
  difficulty_levels            — the difficulty scale and what each level means
  metadata_fields              — the tags every question carries, and where each
                                 value comes from (spec, pool, blueprint, analysis,
                                 generation); export columns are generated from it
  question_pools               — Classroom / Daily Practice / Module Quiz / anything:
                                 counts, variants, scope, difficulty split, ordering,
                                 dedup and family-reuse policy, pool-specific rules
  rules                        — named rule registry (prompt text and/or a built-in
                                 validator) referenced by pools
  writing / distractor / variant / scope rules — prompt guidance
  prompt_examples              — subject-specific examples injected into prompts

load_spec() validates all cross-references, so a bad spec fails before any API
call. blueprint.plan() turns a spec into the per-family slot plan.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .validators import VALIDATOR_NAMES


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Course structure and sources
# ---------------------------------------------------------------------------


class Segment(_Strict):
    """A teaching segment of a unit (e.g. the first part of a class).

    headings lists the source headings that belong to the segment (a section
    belongs when any heading on its path matches, case-insensitively). With no
    headings, the spec's segment_fallback decides (scope.py); with no fallback
    the segment is reported as unresolved — never guessed.
    """
    id: str
    headings: list[str] = []


class Unit(_Strict):
    """A configured unit. headings, when given, are its explicit source boundaries
    (a section belongs when any heading on its path matches, case-insensitively)."""
    id: str
    title: str
    headings: list[str] = []
    segments: list[Segment] = []


class SourceRole(_Strict):
    required: bool
    formats: list[str]
    role: Literal["scope_and_depth", "depth", "scope"]


class SourcePolicy(_Strict):
    """Reading Material is the required, default source; a PPT is optional.

    With a PPT, the PPT bounds scope and the Reading Material supplies depth only
    for concepts the PPT covers. Without one, the Reading Material is both.
    """
    reading_material: SourceRole = SourceRole(required=True, formats=["docx", "md"],
                                              role="scope_and_depth")
    ppt: SourceRole = SourceRole(required=False, formats=["pptx"], role="scope")
    include_speaker_notes: bool = False
    # When a PPT is supplied: hide Reading Material outside PPT scope entirely.
    hide_out_of_scope_reading_material: bool = True
    # Headings never tested in either mode (references, previews, …), as regexes.
    excluded_heading_patterns: list[str] = []
    # RM + PPT: a Reading Material section matches a slide when the deterministic
    # score (title similarity / content-word overlap, 0-1) is at least
    # ppt_match_threshold; below ppt_reject_threshold it does not match; in
    # between it is ambiguous and, when allowed, an LLM decides.
    ppt_match_threshold: float = Field(default=0.5, ge=0, le=1)
    ppt_reject_threshold: float = Field(default=0.2, ge=0, le=1)
    llm_for_ambiguous_matches: bool = True

    @field_validator("excluded_heading_patterns")
    @classmethod
    def _valid_regexes(cls, patterns: list[str]) -> list[str]:
        for pattern in patterns:
            re.compile(pattern)
        return patterns


# ---------------------------------------------------------------------------
# Difficulty, metadata, rules
# ---------------------------------------------------------------------------


class DifficultyLevel(_Strict):
    id: str
    description: str
    bloom_levels: list[str] = []


MetadataSource = Literal["spec", "pool", "blueprint", "analysis", "generation"]


class MetadataField(_Strict):
    """
    One tag carried by every question.

    source: spec (constant `value`), pool (the pool tag), blueprint (unit,
    family, version, difficulty — assigned by the planner), analysis (e.g. topic
    from the learning objective), generation (e.g. Bloom level the model reports).
    """
    source: MetadataSource
    value: str | None = None
    id_template: str | None = None       # blueprint family ids, e.g. "{pool_code}_{unit}_F{n:03}"
    labels: list[str] = []               # blueprint version labels, e.g. [primary, v2, v3]
    optional: bool = False
    export_column: str | None = None     # defaults to the field name upper-cased

    @model_validator(mode="after")
    def _source_needs(self) -> "MetadataField":
        if self.source == "spec" and self.value is None:
            raise ValueError("a metadata field with source 'spec' needs a value")
        return self


class Rule(_Strict):
    """A named rule pools can reference: prompt guidance and/or a built-in validator."""
    description: str
    prompt: str | None = None
    validator: str | None = None

    @field_validator("validator")
    @classmethod
    def _known_validator(cls, name: str | None) -> str | None:
        if name is not None and name not in VALIDATOR_NAMES:
            raise ValueError(f"unknown validator '{name}' (known: {sorted(VALIDATOR_NAMES)})")
        return name


# ---------------------------------------------------------------------------
# Question pools
# ---------------------------------------------------------------------------


class PoolScope(_Strict):
    """Which part of the course one blueprint instance of the pool covers.

    per: unit → one instance per unit; module → one for the whole module;
    segment → one per unit, restricted to segment `segment` (1-based).
    units: restrict to these unit ids (default: all units).
    """
    per: Literal["unit", "module", "segment"]
    segment: int | None = Field(default=None, ge=1)
    units: list[str] | None = None

    @model_validator(mode="after")
    def _segment_given(self) -> "PoolScope":
        if (self.per == "segment") != (self.segment is not None):
            raise ValueError("scope.segment is required exactly when per is 'segment'")
        return self


class FamilyReuse(_Strict):
    """By default a pool generates its own families; reuse must be opted into."""
    allowed: bool = False
    source_pools: list[str] = []

    @model_validator(mode="after")
    def _sources_when_allowed(self) -> "FamilyReuse":
        if self.allowed and not self.source_pools:
            raise ValueError("family_reuse.allowed requires source_pools")
        if not self.allowed and self.source_pools:
            raise ValueError("family_reuse.source_pools given but allowed is false")
        return self


class DedupPolicy(_Strict):
    within_pool: bool = True
    against_pools: list[str] | Literal["all", "none"] = "all"


def exact_counts(total: int, values: dict[str, float], what: str) -> dict[str, int]:
    """
    Resolve a distribution to whole counts summing to *total*, never rounding.

    Integer values summing to *total* are counts; values summing to 1.0 are
    ratios and must each give a whole number of *total* — otherwise the
    distribution is rejected rather than silently altered.
    """
    if not values or any(v < 0 for v in values.values()):
        raise ValueError(f"{what}: needs non-negative values")
    if all(float(v).is_integer() for v in values.values()) and sum(values.values()) == total:
        return {k: int(v) for k, v in values.items()}
    if abs(sum(values.values()) - 1.0) > 1e-6:
        raise ValueError(f"{what}: counts sum to {sum(values.values()):g}, expected {total} "
                         "(or ratios summing to 1.0)")
    counts = {k: total * v for k, v in values.items()}
    inexact = {k: round(c, 3) for k, c in counts.items() if abs(c - round(c)) > 1e-6}
    if inexact:
        raise ValueError(f"{what}: ratios do not give whole counts of {total} ({inexact}) — "
                         "give explicit counts instead")
    return {k: int(round(c)) for k, c in counts.items()}


class QuestionPool(_Strict):
    tag: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    code: str = Field(pattern=r"^[A-Z][A-Z0-9]*$")
    enabled: bool = True
    # Either families, or questions (= families × variants, so it must divide evenly).
    questions: int | None = Field(default=None, ge=1)
    families: int | None = Field(default=None, ge=1)
    variants: int = Field(default=1, ge=1)
    scope: PoolScope
    # Counts (summing to families) or ratios (summing to 1.0, giving whole counts),
    # keyed by difficulty id.
    difficulty: dict[str, float]
    # Module-scope pools only: families per unit, as counts or exact ratios.
    # Unset: families are spread over all eligible objectives of the module
    # (so units are represented in proportion to their objectives).
    unit_distribution: dict[str, float] | None = None
    objective_distribution: Literal["even", "weighted"] = "even"
    # Cap on families sharing one learning objective within one scope instance.
    # Unset: repeats are allowed only when the eligible objectives are fewer
    # than the families, are spread evenly, and are reported as warnings.
    max_families_per_objective: int | None = Field(default=None, ge=1)
    ordering: Literal["source_order", "difficulty_ascending", "shuffle"] = "source_order"
    dedup: DedupPolicy = DedupPolicy()
    family_reuse: FamilyReuse = FamilyReuse()
    rules: list[str] = []

    @model_validator(mode="after")
    def _counts(self) -> "QuestionPool":
        if (self.questions is None) == (self.families is None):
            raise ValueError(f"pool '{self.tag}': give exactly one of questions / families")
        if self.questions is not None:
            if self.questions % self.variants:
                raise ValueError(f"pool '{self.tag}': {self.questions} questions is not "
                                 f"divisible by {self.variants} variants")
            self.families, self.questions = self.questions // self.variants, None
        exact_counts(self.families, self.difficulty, f"pool '{self.tag}' difficulty")
        if self.unit_distribution is not None:
            if self.scope.per != "module":
                raise ValueError(f"pool '{self.tag}': unit_distribution needs scope per: module")
            exact_counts(self.families, self.unit_distribution,
                         f"pool '{self.tag}' unit_distribution")
        return self

    @property
    def difficulty_counts(self) -> dict[str, int]:
        return exact_counts(self.families, self.difficulty, f"pool '{self.tag}' difficulty")

    @property
    def unit_counts(self) -> dict[str, int] | None:
        if self.unit_distribution is None:
            return None
        return exact_counts(self.families, self.unit_distribution,
                            f"pool '{self.tag}' unit_distribution")

    @property
    def family_count(self) -> int:
        return self.families  # normalised in _counts

    @property
    def total_questions_per_instance(self) -> int:
        return self.families * self.variants


class VariantPolicy(_Strict):
    """What every version of a question family keeps, and how versions must differ.

    Recorded in the blueprint for each multi-version pool so later stages can
    enforce it; the defaults are subject-neutral.
    """
    preserve: list[str] = ["learning objective", "concept / topic", "difficulty",
                           "scope and source references"]
    vary_one_of: list[str] = ["situation or scenario", "angle on the concept",
                              "code or worked example", "reasoning path"]
    insufficient: list[str] = ["changing only numbers", "changing only names or components",
                               "reordering options", "rewording only",
                               "a superficial change of context"]


class PromptExamples(_Strict):
    """Subject-specific text injected into the Generator prompt (generator.txt)."""
    difficulty_rubric: str
    anti_patterns: str
    code_example: str
    ordering_rationale_example: str


class ObjectiveOverride(_Strict):
    """
    A reviewed, auditable correction of one analysed objective's difficulty eligibility.

    Applied by the planner (blueprint.apply_objective_overrides) — saved analysis
    artifacts are never edited. Two ways to name the objective:

      * source_section (durable): the objective that cites this source section.
        section_heading_contains must match the section's title (guards against a
        renumbered document), and exactly one objective may match (optionally
        narrowed by objective_contains) — a missing section, a heading mismatch, or
        an ambiguous match is reported and the override is NOT applied.
      * objective_id: one analysis' objective id; objective_contains guards against
        the id meaning a different objective after a re-analysis.
    """
    objective_id: str | None = None
    source_section: str | None = None
    section_heading_contains: str | None = None
    objective_contains: str | None = None
    allowed_difficulty: list[str] = Field(min_length=1)
    reason: str = Field(min_length=10)
    provenance: str = Field(min_length=5)      # who/when/what evidence approved it

    @model_validator(mode="after")
    def _one_target(self) -> "ObjectiveOverride":
        if (self.objective_id is None) == (self.source_section is None):
            raise ValueError("objective override needs exactly one of objective_id / source_section")
        if self.objective_id is not None and len(self.objective_contains or "") < 3:
            raise ValueError("an objective_id override needs objective_contains (≥ 3 characters)")
        if self.source_section is not None and len(self.section_heading_contains or "") < 3:
            raise ValueError("a source_section override needs section_heading_contains "
                             "(≥ 3 characters)")
        return self

    @property
    def target(self) -> str:
        return self.objective_id or f"section {self.source_section}"


# ---------------------------------------------------------------------------
# The spec
# ---------------------------------------------------------------------------


class AssessmentSpec(_Strict):
    spec_version: Literal[1] = 1
    subject: str
    module: str
    units: list[Unit] = Field(min_length=1)
    # How to form a unit's segments when a segment lists no headings:
    #   none        — report the segment as unresolved (default; never guess)
    #   split_even  — split the unit's in-scope sections, in source order, into
    #                 contiguous parts of roughly equal word count
    segment_fallback: Literal["none", "split_even"] = "none"
    sources: SourcePolicy = SourcePolicy()
    difficulty_levels: list[DifficultyLevel] = Field(min_length=1)
    metadata_fields: dict[str, MetadataField]
    question_pools: list[QuestionPool] = Field(min_length=1)
    rules: dict[str, Rule] = {}
    writing_rules: list[str] = []
    distractor_rules: list[str] = []
    variant_rules: list[str] = []
    variant_policy: VariantPolicy = VariantPolicy()
    scope_rules: list[str] = []
    # Extra course-memory framing patterns (regex, case-insensitive) rejected in
    # stems and options, on top of the engine's generic list (authoring.py).
    course_memory_patterns: list[str] = []
    # Reviewed corrections of analysed objectives (planning input; see ObjectiveOverride).
    objective_overrides: list[ObjectiveOverride] = []

    @field_validator("course_memory_patterns")
    @classmethod
    def _valid_patterns(cls, patterns: list[str]) -> list[str]:
        for pattern in patterns:
            re.compile(pattern)
        return patterns
    prompt_examples: PromptExamples | None = None

    @model_validator(mode="after")
    def _cross_references(self) -> "AssessmentSpec":
        errors: list[str] = []
        unit_ids = [u.id for u in self.units]
        levels = {d.id for d in self.difficulty_levels}
        tags = [p.tag for p in self.question_pools]
        codes = [p.code for p in self.question_pools]

        for label, values in (("unit id", unit_ids), ("pool tag", tags), ("pool code", codes),
                              ("difficulty id", [d.id for d in self.difficulty_levels])):
            dupes = sorted({v for v in values if values.count(v) > 1})
            if dupes:
                errors.append(f"duplicate {label}(s): {dupes}")

        for name in ("pool", "unit", "family", "version", "difficulty"):
            if name not in self.metadata_fields:
                errors.append(f"metadata_fields must declare '{name}'")
        family = self.metadata_fields.get("family")
        if family is not None and not family.id_template:
            errors.append("metadata_fields.family needs an id_template")
        version = self.metadata_fields.get("version")
        max_variants = max(p.variants for p in self.question_pools)
        if version is not None and len(version.labels) < max_variants:
            errors.append(f"metadata_fields.version.labels has {len(version.labels)} labels "
                          f"but a pool needs {max_variants}")

        for pool in self.question_pools:
            where = f"pool '{pool.tag}'"
            unknown = set(pool.difficulty) - levels
            if unknown:
                errors.append(f"{where}: unknown difficulty level(s) {sorted(unknown)}")
            for unit in pool.scope.units or []:
                if unit not in unit_ids:
                    errors.append(f"{where}: unknown unit '{unit}'")
            for unit in pool.unit_distribution or {}:
                if unit not in unit_ids:
                    errors.append(f"{where}: unit_distribution names unknown unit '{unit}'")
                elif pool.scope.units is not None and unit not in pool.scope.units:
                    errors.append(f"{where}: unit_distribution names unit '{unit}' outside "
                                  "scope.units")
            if pool.scope.per == "segment":
                for unit in self.units:
                    if (pool.scope.units is None or unit.id in pool.scope.units) \
                            and unit.segments and pool.scope.segment > len(unit.segments):
                        errors.append(f"{where}: unit '{unit.id}' has no segment "
                                      f"{pool.scope.segment}")
            for rule in pool.rules:
                if rule not in self.rules:
                    errors.append(f"{where}: unknown rule '{rule}'")
            if isinstance(pool.dedup.against_pools, list):
                for other in pool.dedup.against_pools:
                    if other not in tags:
                        errors.append(f"{where}: dedup.against_pools names unknown pool '{other}'")
            for source in pool.family_reuse.source_pools:
                if source == pool.tag:
                    errors.append(f"{where}: family_reuse cannot name the pool itself")
                elif source not in tags:
                    errors.append(f"{where}: family_reuse names unknown pool '{source}'")

        override_ids = [o.target for o in self.objective_overrides]
        for oid in sorted({i for i in override_ids if override_ids.count(i) > 1}):
            errors.append(f"objective_overrides: '{oid}' is overridden twice")
        for override in self.objective_overrides:
            unknown = set(override.allowed_difficulty) - levels
            if unknown:
                errors.append(f"objective_overrides '{override.target}': unknown "
                              f"difficulty level(s) {sorted(unknown)}")

        if errors:
            raise ValueError("invalid assessment spec:\n  - " + "\n  - ".join(errors))
        return self

    # -- helpers -------------------------------------------------------------

    @property
    def enabled_pools(self) -> list[QuestionPool]:
        return [p for p in self.question_pools if p.enabled]

    def pool(self, tag: str) -> QuestionPool:
        return next(p for p in self.question_pools if p.tag == tag)

    def export_columns(self) -> list[tuple[str, str]]:
        """(metadata field name, column header) in declaration order."""
        return [(name, f.export_column or name.upper())
                for name, f in self.metadata_fields.items()]


def load_spec(path: Path) -> AssessmentSpec:
    """Load and fully validate a spec file (YAML)."""
    if not path.exists():
        raise FileNotFoundError(f"Assessment spec not found: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return AssessmentSpec.model_validate(data)
