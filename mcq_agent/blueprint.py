"""
Module: blueprint.py
Deterministic assessment blueprint: question families, versions, difficulty.

    AssessmentSpec + (Phase 3) scope + learning objectives
        ──▶ plan() ──▶ Blueprint (pools, families, issues) ──▶ generator_records()

For every enabled pool and every scope instance of it (each unit, each unit's
segment, or the module — optionally split across units by unit_distribution)
the planner:

  1. resolves the family count and the difficulty split (exact counts only —
     ratios that do not give whole numbers are rejected by the spec);
  2. picks the eligible learning objectives: in scope, of the instance's unit
     and segment (no fallback to the whole unit), and supporting the family's
     difficulty (objective.difficulty_levels; empty = any level);
  3. assigns exactly one objective per family — scarcest difficulty first,
     least-used objective first, deterministic tie-breaks — so objectives are
     spread instead of repeated, and never exceed max_families_per_objective;
  4. names each family from the spec's family id_template, adds one version
     slot per variant, and fills every metadata tag it can (spec, pool,
     blueprint, and analysis fields from the objective, e.g. topic).

Without objectives the planner still produces the structural blueprint
(families, difficulty, versions) with no objective assignment — the Phase 2
behaviour. With objectives, anything that cannot be allocated as configured —
an unresolved segment, no eligible objective, no objective supporting a
difficulty — is recorded in Blueprint.issues and never silently filled.
validate_blueprint() re-checks counts, uniqueness, scope, difficulty and
provenance; Blueprint.valid is False when any error remains.

No LLM calls, no randomness, and no pool or subject names in this module:
everything that differs between pools is a value in the spec. Same spec +
objectives + scope ⇒ an identical blueprint.

Objective capacity: an objective with a capacity (Phase 3's estimate of its
distinct assessment points) carries at most that many distinct families across
ALL pools. Versions of a family share one assessment point and never consume
capacity; a reused family (same family id) counts once. Pools are planned in
order; each instance's matching may use only an objective's remaining capacity,
so slots are redistributed to other eligible objectives, and a slot no eligible
objective can take is reported (difficulty_unsupported), never filled.
Blueprint.capacity reports capacity, requested families (from the same plan
without capacities), allocated families and utilisation per objective.

Objective overrides (spec.objective_overrides) are reviewed corrections of an
analysed objective's difficulty eligibility. They are applied here, before
allocation — never by editing analysis artifacts — and every application (or
mismatch) is recorded in Blueprint.overrides and Blueprint.issues.

Variant feasibility: a family with V versions needs V genuinely different
instances of one assessment point. An objective with a variant_feasibility
estimate (Phase 3: source-grounded distinct cases per difficulty) is eligible
for a V-version family at a difficulty only if it supports at least V there;
otherwise the slot goes to another eligible objective, or is reported
(difficulty_unsupported / variant_infeasible) — versions are never reduced.
This is separate from objective capacity (distinct families).

Family reuse across pools is off by default — each pool gets fresh family ids.
A pool with family_reuse.allowed takes families (with their objective and
question ids) from its source_pools — same unit and difficulty, each source
family at most once — and records reused_from_pool; it creates new families
only when none are left.

Default policies (documented, used when the spec leaves them unset):
  • module pools without unit_distribution: one instance over all eligible
    objectives, so units appear in proportion to their objectives;
  • objective repeats: only when eligible objectives are fewer than families
    (or difficulty constraints force it), spread evenly, reported as warnings;
  • family numbering ({n}): 1..families within each scope instance, so ids stay
    unique even when the id_template omits the unit.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from .spec import AssessmentSpec, QuestionPool

if TYPE_CHECKING:
    from .scope import ScopeArtifact

BLUEPRINT_VERSION = 2
MODULE_SCOPE = "MOD"


class Objective(BaseModel):
    """A learning objective in scope for planning (objectives.AnalysisArtifact
    produces these via to_blueprint_objectives())."""
    id: str
    unit: str
    text: str
    weight: float = 1.0
    segment: str | None = None
    topic: str | None = None
    source_refs: list[str] = []            # source sections supporting the objective
    scope_refs: list[str] = []             # what establishes its scope (slides / sections)
    difficulty_levels: list[str] = []      # spec difficulty ids it can support (empty = any)
    capacity: int | None = None            # max distinct families, all pools (None = unbounded)
    # difficulty → genuinely distinct versions the source supports (None = not estimated)
    variant_feasibility: dict[str, int] | None = None

    def supports(self, difficulty: str) -> bool:
        return not self.difficulty_levels or difficulty in self.difficulty_levels

    def supports_versions(self, difficulty: str, versions: int) -> bool:
        """Can this objective carry a family of *versions* distinct versions at *difficulty*?"""
        if versions <= 1 or self.variant_feasibility is None:
            return True
        return self.variant_feasibility.get(difficulty, 0) >= versions


class AllocationIssue(BaseModel):
    severity: Literal["error", "warning"]
    code: str
    message: str
    pool: str | None = None
    instance: str | None = None


class VariantSlot(BaseModel):
    question_id: str
    version: str


class FamilySlot(BaseModel):
    """One question family: one objective, one difficulty, one or more versions."""
    family_id: str
    pool: str
    pool_code: str
    instance: str                  # unit id, MOD, or "<unit>-<segment>"
    unit: str
    segment: str | None = None
    index: int                     # 1-based within the instance ({n} in the id template)
    difficulty: str
    objective_id: str | None = None
    objective: str | None = None
    topic: str | None = None
    source_refs: list[str] = []
    scope_refs: list[str] = []
    variants: list[VariantSlot]
    reused_from_pool: str | None = None
    rules: list[str] = []
    ordering: str
    tags: dict[str, str | None]

    @property
    def versions(self) -> list[str]:
        return [v.version for v in self.variants]


class VariantRequirements(BaseModel):
    """What all versions of a family keep, and how they must differ (spec.variant_policy)."""
    versions: list[str]
    preserve: list[str]
    vary_one_of: list[str]
    insufficient: list[str]
    rules: list[str] = []          # the spec's free-text variant_rules


class PoolPlan(BaseModel):
    tag: str
    code: str
    scope: str
    instances: list[str]
    families: int
    variants: int
    questions: int
    difficulty: dict[str, int]
    units: dict[str, int]
    objectives_used: int
    rules: list[str]
    variant_requirements: VariantRequirements | None = None


class CapacityUse(BaseModel):
    objective_id: str
    capacity: int
    requested_families: int        # families the plan would give it without capacities
    allocated_families: int        # distinct families it carries in this blueprint
    utilization: float             # allocated / capacity


class AppliedOverride(BaseModel):
    objective_id: str
    objective: str
    matched_by: str = "objective_id"   # objective_id | source_section
    source_section: str | None = None
    before: list[str]              # difficulty levels from the analysis
    after: list[str]               # levels the planner used
    reason: str
    provenance: str


class Blueprint(BaseModel):
    blueprint_version: int = BLUEPRINT_VERSION
    spec_version: int
    subject: str
    module: str
    source_mode: str | None = None
    fingerprint: str
    pools: list[PoolPlan] = []
    families: list[FamilySlot]
    issues: list[AllocationIssue] = []
    capacity: list[CapacityUse] = []
    overrides: list[AppliedOverride] = []

    @property
    def slots(self) -> list[FamilySlot]:
        """Phase 2 name for families (kept for compatibility)."""
        return self.families

    @property
    def valid(self) -> bool:
        return not any(i.severity == "error" for i in self.issues)

    def family(self, family_id: str, pool: str | None = None) -> FamilySlot:
        return next(f for f in self.families
                    if f.family_id == family_id and (pool is None or f.pool == pool))

    def summary(self) -> dict[str, Any]:
        """Per pool: instances, families, questions, difficulty, units, reuse."""
        out: dict[str, Any] = {}
        for family in self.families:
            entry = out.setdefault(family.pool, {"instances": set(), "families": 0,
                                                 "questions": 0, "difficulty": defaultdict(int),
                                                 "units": defaultdict(int),
                                                 "reused_families": 0})
            entry["instances"].add(family.instance)
            entry["families"] += 1
            entry["questions"] += len(family.variants)
            entry["difficulty"][family.difficulty] += 1
            entry["units"][family.unit] += 1
            entry["reused_families"] += family.reused_from_pool is not None
        for entry in out.values():
            entry["instances"] = sorted(entry["instances"])
            entry["difficulty"] = dict(entry["difficulty"])
            entry["units"] = dict(entry["units"])
        return out

    def generator_records(self, spec: AssessmentSpec) -> list[dict[str, Any]]:
        """
        Everything a generator needs to author each family, with no design decisions
        left to it: objective, difficulty (and what it means), unit/segment, provenance,
        pool rules (resolved), per-version ids and tags, and the variant requirements.
        """
        levels = {d.id: d.description for d in spec.difficulty_levels}
        pools = {p.tag: p for p in self.pools}
        records = []
        for family in self.families:
            records.append({
                "family_id": family.family_id, "pool": family.pool,
                "pool_code": family.pool_code, "unit": family.unit, "segment": family.segment,
                "difficulty": family.difficulty,
                "difficulty_description": levels.get(family.difficulty),
                "objective_id": family.objective_id, "objective": family.objective,
                "topic": family.topic, "source_refs": family.source_refs,
                "scope_refs": family.scope_refs,
                "rules": [{"name": r, **spec.rules[r].model_dump(exclude_none=True)}
                          for r in family.rules],
                "reused_from_pool": family.reused_from_pool,
                "versions": [{"question_id": v.question_id, "version": v.version,
                              "tags": {**family.tags, "version": v.version}}
                             for v in family.variants],
                "variant_requirements": (pools[family.pool].variant_requirements.model_dump()
                                         if pools[family.pool].variant_requirements else None),
            })
        return records


# ---------------------------------------------------------------------------
# Allocation helpers (pure)
# ---------------------------------------------------------------------------


def largest_remainder(total: int, weights: dict[str, float]) -> dict[str, int]:
    """Split *total* in proportion to *weights*; ties go to earlier keys."""
    weight_sum = sum(weights.values())
    if total <= 0 or weight_sum <= 0:
        return {key: 0 for key in weights}
    exact = {key: total * w / weight_sum for key, w in weights.items()}
    alloc = {key: math.floor(v) for key, v in exact.items()}
    order = sorted(weights, key=lambda k: (-(exact[k] - alloc[k]), list(weights).index(k)))
    for key in order[: total - sum(alloc.values())]:
        alloc[key] += 1
    return alloc


def difficulty_plan(pool: QuestionPool, level_order: list[str]) -> list[str]:
    """One difficulty id per family, grouped in the spec's level order (exact counts)."""
    counts = pool.difficulty_counts
    return [level for level in level_order for _ in range(counts.get(level, 0))]


def joint_difficulty_plan(unit_counts: dict[str, int], difficulty: dict[str, int],
                          level_order: list[str]) -> dict[str, list[str]]:
    """
    Split difficulty counts across units so both totals stay exact: each unit
    takes its share in proportion to the difficulty still unassigned, and the
    last unit takes exactly what remains.
    """
    remaining = {level: difficulty.get(level, 0) for level in level_order}
    plan: dict[str, list[str]] = {}
    units = list(unit_counts)
    for i, unit in enumerate(units):
        if i == len(units) - 1:
            share = dict(remaining)
        else:
            share = largest_remainder(unit_counts[unit],
                                      {lvl: c for lvl, c in remaining.items() if c > 0})
        plan[unit] = [lvl for lvl in level_order for _ in range(share.get(lvl, 0))]
        for lvl in level_order:
            remaining[lvl] -= share.get(lvl, 0)
    return plan


def objective_plan(n: int, objectives: list[Objective], mode: str) -> list[str | None]:
    """n objective ids spread over *objectives* ignoring difficulty (Phase 2 helper)."""
    picked = allocate_objectives(["any"] * n, objectives, mode)
    return [o.id if o else None for o in picked]


def allocate_objectives(difficulties: list[str], eligible: list[Objective], mode: str,
                        cap: int | None = None,
                        limits: dict[str, int] | None = None,
                        versions: int = 1) -> list[Objective | None]:
    """
    One objective per family slot, compatible with the slot's difficulty.

    Bipartite matching (slots ↔ objectives) with per-objective capacities:
    each objective may take at most its fair share — ⌈n / k⌉ for "even",
    ⌈n · weight / Σweight⌉ for "weighted" — never more than *cap*
    (max_families_per_objective). Shares grow by one only when no complete
    allocation fits, so objectives are spread as evenly as the difficulty
    constraints allow, and a complete allocation is found whenever one exists.
    *limits* (objective id → families it may still take, i.e. its remaining
    objective capacity) bounds each objective further. Slots no allocation can
    fill get None. With *versions* > 1 an objective is a candidate only if its
    variant feasibility supports that many versions at the slot's difficulty.
    Deterministic: slots are matched scarcest-difficulty first and
    objectives tried least-used first, then most remaining capacity, then by
    fewest supported levels, then by id.
    """
    n = len(difficulties)
    ordered = sorted(eligible, key=lambda o: o.id)
    if n == 0 or not ordered:
        return [None] * n
    weights = {o.id: (max(o.weight, 1e-9) if mode == "weighted" else 1.0) for o in ordered}
    total = sum(weights.values())
    share = {oid: math.ceil(n * w / total - 1e-9) for oid, w in weights.items()}
    hard_cap = cap if cap is not None else n
    limit = {oid: min(hard_cap, (limits or {}).get(oid, hard_cap)) for oid in share}
    scarcity = {d: sum(o.supports(d) and o.supports_versions(d, versions) and limit[o.id] > 0
                       for o in ordered) for d in set(difficulties)}
    slot_order = sorted(range(n), key=lambda i: (scarcity[difficulties[i]], i))
    room = {oid: (limits or {}).get(oid, n) for oid in share}

    best: list[Objective | None] = [None] * n
    for extra in range(n + 1):
        capacity = {oid: min(s + extra, limit[oid]) for oid, s in share.items()}
        result = _match(difficulties, ordered, capacity, slot_order, room, versions)
        if sum(r is not None for r in result) > sum(b is not None for b in best):
            best = result
        if all(r is not None for r in result) or all(
                capacity[oid] >= limit[oid] for oid in capacity):
            break
    return best


def _match(difficulties: list[str], objectives: list[Objective], capacity: dict[str, int],
           slot_order: list[int], room: dict[str, int] | None = None,
           versions: int = 1) -> list[Objective | None]:
    """Capacitated bipartite matching by augmenting paths (Kuhn), deterministic order."""
    assigned: dict[str, list[int]] = {o.id: [] for o in objectives}
    result: list[Objective | None] = [None] * len(difficulties)

    def augment(slot: int, visited: set[str]) -> bool:
        candidates = sorted((o for o in objectives if o.supports(difficulties[slot])
                             and o.supports_versions(difficulties[slot], versions)),
                            key=lambda o: (len(assigned[o.id]),
                                           -(room or {}).get(o.id, 0) + len(assigned[o.id]),
                                           len(o.difficulty_levels) or 99, o.id))
        for objective in candidates:
            if objective.id in visited:
                continue
            visited.add(objective.id)
            if len(assigned[objective.id]) < capacity[objective.id]:
                assigned[objective.id].append(slot)
                result[slot] = objective
                return True
            for other in list(assigned[objective.id]):
                if augment(other, visited):                     # re-route a holder
                    assigned[objective.id].remove(other)
                    assigned[objective.id].append(slot)
                    result[slot] = objective
                    return True
        return False

    for slot in slot_order:
        augment(slot, set())
    return result


# ---------------------------------------------------------------------------
# Scope instances
# ---------------------------------------------------------------------------


class _Instance(BaseModel):
    label: str               # instance label (unit, MOD, unit-segment)
    id_unit: str             # {unit} in the family id template
    unit: str | None         # unit every family belongs to (None: the objective's unit)
    objective_units: list[str] | None   # units objectives may come from (None: all)
    segment: str | None
    difficulties: list[str]


def _instances(spec: AssessmentSpec, pool: QuestionPool, level_order: list[str]) -> list[_Instance]:
    units = [u for u in spec.units if pool.scope.units is None or u.id in pool.scope.units]
    difficulties = difficulty_plan(pool, level_order)
    if pool.scope.per == "unit":
        return [_Instance(label=u.id, id_unit=u.id, unit=u.id, objective_units=[u.id],
                          segment=None, difficulties=difficulties) for u in units]
    if pool.scope.per == "segment":
        out = []
        for unit in units:
            index = pool.scope.segment
            segment = unit.segments[index - 1].id if len(unit.segments) >= index else f"S{index}"
            out.append(_Instance(label=f"{unit.id}-{segment}", id_unit=unit.id, unit=unit.id,
                                 objective_units=[unit.id], segment=segment,
                                 difficulties=difficulties))
        return out
    if pool.unit_counts is None:
        return [_Instance(label=MODULE_SCOPE, id_unit=MODULE_SCOPE, unit=None,
                          objective_units=[u.id for u in units], segment=None,
                          difficulties=difficulties)]
    per_unit = joint_difficulty_plan(pool.unit_counts, pool.difficulty_counts, level_order)
    return [_Instance(label=MODULE_SCOPE, id_unit=unit, unit=unit, objective_units=[unit],
                      segment=None, difficulties=per_unit[unit])
            for unit in pool.unit_counts if pool.unit_counts[unit] > 0]


def _pool_order(spec: AssessmentSpec) -> list[QuestionPool]:
    """Enabled pools, with reuse sources planned before the pools that reuse them."""
    pools = {p.tag: p for p in spec.enabled_pools}
    ordered: list[QuestionPool] = []
    visiting: set[str] = set()

    def visit(tag: str) -> None:
        if tag in (p.tag for p in ordered) or tag not in pools:
            return
        if tag in visiting:
            raise ValueError(f"family_reuse cycle involving pool '{tag}'")
        visiting.add(tag)
        for source in pools[tag].family_reuse.source_pools if pools[tag].family_reuse.allowed else []:
            visit(source)
        visiting.discard(tag)
        ordered.append(pools[tag])

    for pool in spec.enabled_pools:
        visit(pool.tag)
    return ordered


# ---------------------------------------------------------------------------
# Objective eligibility
# ---------------------------------------------------------------------------


def _usable_objectives(spec: AssessmentSpec, objectives: list[Objective],
                       scope: ScopeArtifact | None,
                       issues: list[AllocationIssue]) -> list[Objective]:
    """Objectives that may be allocated at all: known unit, unique id, in scope."""
    unit_ids = {u.id for u in spec.units}
    level_ids = {d.id for d in spec.difficulty_levels}
    in_scope = set(scope.in_scope_ids()) if scope is not None else None
    usable, seen = [], set()
    for objective in sorted(objectives, key=lambda o: o.id):
        problem = None
        if objective.id in seen:
            problem = ("duplicate_objective_id", f"objective id {objective.id} appears twice")
        elif objective.unit not in unit_ids:
            problem = ("objective_unknown_unit",
                       f"objective {objective.id} names unknown unit '{objective.unit}'")
        elif set(objective.difficulty_levels) - level_ids:
            problem = ("objective_unknown_difficulty",
                       f"objective {objective.id} names unknown difficulty level(s) "
                       f"{sorted(set(objective.difficulty_levels) - level_ids)}")
        elif in_scope is not None:
            outside = [r for r in objective.source_refs if r not in in_scope]
            if not objective.source_refs:
                problem = ("objective_without_provenance",
                           f"objective {objective.id} has no source_refs")
            elif outside:
                problem = ("objective_out_of_scope",
                           f"objective {objective.id} cites out-of-scope section(s) {outside}")
            elif any(scope.section(r).unit != objective.unit for r in objective.source_refs):
                problem = ("objective_unit_mismatch",
                           f"objective {objective.id} (unit {objective.unit}) cites sections "
                           "of another unit")
        seen.add(objective.id)
        if problem:
            issues.append(AllocationIssue(severity="error", code=problem[0], message=problem[1]))
        else:
            usable.append(objective)
    return usable


def _segment_problem(scope: ScopeArtifact | None, spec: AssessmentSpec, unit: str,
                     segment: str) -> str | None:
    """Why segment *segment* of *unit* cannot be used, or None."""
    configured = next(u for u in spec.units if u.id == unit)
    if segment not in [s.id for s in configured.segments]:
        return f"unit {unit} has no configured segment {segment}"
    if scope is None:
        return None
    resolution = next((u for u in scope.units if u.unit == unit), None)
    seg = resolution.segments.get(segment) if resolution else None
    if seg is None or seg.method == "unresolved":
        return (f"segment {segment} of unit {unit} is unresolved in the scope artifact "
                "(list its headings or configure segment_fallback)")
    if not seg.section_ids:
        return f"segment {segment} of unit {unit} has no in-scope source content"
    return None


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def plan(spec: AssessmentSpec, objectives: list[Objective] | None = None,
         scope: ScopeArtifact | None = None, source_mode: str | None = None) -> Blueprint:
    """
    Build the blueprint for every enabled pool of *spec*.

    objectives: Phase 3 learning objectives (None: structural blueprint only).
    scope: the Phase 3 scope artifact the objectives came from — enables the
    scope, provenance and segment-resolution checks.
    """
    level_order = [d.id for d in spec.difficulty_levels]
    family_field = spec.metadata_fields["family"]
    version_labels = spec.metadata_fields["version"].labels
    issues: list[AllocationIssue] = []
    allocating = objectives is not None
    applied: list[AppliedOverride] = []
    if allocating:
        objectives, applied = apply_objective_overrides(spec, objectives, issues, scope)
    usable = _usable_objectives(spec, objectives, scope, issues) if allocating else []
    families: list[FamilySlot] = []
    planned: dict[str, list[FamilySlot]] = {}       # pool tag → its families
    capacity = {o.id: o.capacity for o in usable if o.capacity is not None}
    carried: dict[str, set[str]] = defaultdict(set)  # objective → distinct family ids

    for pool in _pool_order(spec):
        pool_families: list[FamilySlot] = []
        reusable = _reusable_families(pool, planned)
        counters: Counter[str] = Counter()          # {n} per instance label
        for instance in _instances(spec, pool, level_order):
            where = dict(pool=pool.tag, instance=instance.label)
            chosen: list[Objective | None] = [None] * len(instance.difficulties)
            if instance.segment is not None and allocating:
                problem = _segment_problem(scope, spec, instance.unit, instance.segment)
                if problem:
                    issues.append(AllocationIssue(severity="error", code="segment_unresolved",
                                                  message=problem, **where))
                    continue
            if allocating:
                eligible = [o for o in usable
                            if (instance.objective_units is None
                                or o.unit in instance.objective_units)
                            and (instance.segment is None or o.segment == instance.segment)]
                if not eligible:
                    issues.append(AllocationIssue(
                        severity="error", code="no_eligible_objectives",
                        message=f"no in-scope objective for {pool.tag} {instance.label}"
                                + (f" segment {instance.segment}" if instance.segment else ""),
                        **where))
                    continue
                remaining = {oid: max(0, cap - len(carried[oid]))
                             for oid, cap in capacity.items()}
                chosen = allocate_objectives(instance.difficulties, eligible,
                                             pool.objective_distribution,
                                             pool.max_families_per_objective, remaining,
                                             versions=pool.variants)
                _report_allocation(instance, eligible, chosen, pool, issues, where, remaining)

            for difficulty, objective in zip(instance.difficulties, chosen):
                counters[instance.label] += 1
                n = counters[instance.label]
                source = _take_reusable(reusable, instance, difficulty)
                if source is not None:
                    family = source.model_copy(update={
                        "pool": pool.tag, "pool_code": pool.code, "instance": instance.label,
                        "index": n, "variants": source.variants[: pool.variants],
                        "reused_from_pool": source.pool, "rules": list(pool.rules),
                        "ordering": pool.ordering})
                else:
                    family_id = family_field.id_template.format(
                        pool=pool.tag, pool_code=pool.code, unit=instance.id_unit,
                        segment=instance.segment or "", instance=instance.label, n=n)
                    family = FamilySlot(
                        family_id=family_id, pool=pool.tag, pool_code=pool.code,
                        instance=instance.label,
                        unit=instance.unit or (objective.unit if objective else MODULE_SCOPE),
                        segment=instance.segment, index=n, difficulty=difficulty,
                        objective_id=objective.id if objective else None,
                        objective=objective.text if objective else None,
                        topic=objective.topic if objective else None,
                        source_refs=list(objective.source_refs) if objective else [],
                        scope_refs=list(objective.scope_refs) if objective else [],
                        variants=[VariantSlot(question_id=f"{family_id}_{label}", version=label)
                                  for label in version_labels[: pool.variants]],
                        rules=list(pool.rules), ordering=pool.ordering, tags={})
                family.tags = _family_tags(spec, pool, family, objective
                                           if source is None else _objective_of(source, usable))
                if family.objective_id:
                    carried[family.objective_id].add(family.family_id)
                pool_families.append(family)
        planned[pool.tag] = pool_families
        families.extend(pool_families)

    blueprint = Blueprint(
        spec_version=spec.spec_version, subject=spec.subject, module=spec.module,
        source_mode=source_mode or (scope.source_mode if scope is not None else None),
        fingerprint=_fingerprint(spec, objectives, scope),
        pools=_pool_plans(spec, families), families=families, issues=issues, overrides=applied)
    if capacity:
        blueprint.capacity = _capacity_report(spec, objectives or [], scope, source_mode, carried)
    blueprint.issues += validate_blueprint(blueprint, spec, objectives, scope)
    return blueprint


def _override_target(override, objectives: list[Objective], scope: ScopeArtifact | None
                     ) -> tuple[Objective | None, str | None, str]:
    """→ (objective, None, '') when the override matches exactly one objective, or
    (None, issue code, message) explaining why it is not applied."""
    if override.objective_id is not None:
        objective = next((o for o in objectives if o.id == override.objective_id), None)
        if objective is None:
            return None, "objective_override_unmatched", "no such objective"
        if override.objective_contains.lower() not in objective.text.lower():
            return None, "objective_override_mismatch", (
                f"its text does not contain '{override.objective_contains}' (re-analysed?)")
        return objective, None, ""
    section_id = override.source_section
    if scope is None:
        return None, "objective_override_unverifiable", (
            "a source_section override needs the scope artifact (plan with --analysis)")
    section = next((s for s in scope.sections if s.section_id == section_id), None)
    if section is None:
        return None, "objective_override_section_missing", f"section {section_id} does not exist"
    if override.section_heading_contains.lower() not in section.title.lower():
        return None, "objective_override_section_mismatch", (
            f"section {section_id} is '{section.title}', not "
            f"'{override.section_heading_contains}' (document changed?)")
    candidates = [o for o in objectives if section_id in o.source_refs
                  and (override.objective_contains is None
                       or override.objective_contains.lower() in o.text.lower())]
    if not candidates:
        return None, "objective_override_unmatched", f"no objective cites {section_id}"
    if len(candidates) > 1:
        return None, "objective_override_ambiguous", (
            f"{len(candidates)} objectives cite {section_id} "
            f"({', '.join(sorted(o.id for o in candidates))}); narrow it with objective_contains")
    return candidates[0], None, ""


def apply_objective_overrides(spec: AssessmentSpec, objectives: list[Objective],
                              issues: list[AllocationIssue],
                              scope: ScopeArtifact | None = None
                              ) -> tuple[list[Objective], list[AppliedOverride]]:
    """Apply spec.objective_overrides to (copies of) the objectives and record each one.
    An override that does not match exactly one objective is reported and not applied."""
    if not spec.objective_overrides:
        return objectives, []
    level_order = [d.id for d in spec.difficulty_levels]
    replaced: dict[str, Objective | None] = {}
    applied: list[AppliedOverride] = []
    for override in spec.objective_overrides:
        objective, code, why = _override_target(override, objectives, scope)
        if objective is None:
            issues.append(AllocationIssue(
                severity="warning", code=code,
                message=f"override for {override.target} not applied: {why}"))
            continue
        before = objective.difficulty_levels or level_order
        after = [lvl for lvl in before if lvl in override.allowed_difficulty]
        applied.append(AppliedOverride(objective_id=objective.id, objective=objective.text,
                                       matched_by="source_section" if override.source_section
                                       else "objective_id",
                                       source_section=override.source_section,
                                       before=list(before), after=after, reason=override.reason,
                                       provenance=override.provenance))
        issues.append(AllocationIssue(
            severity="warning", code="objective_override_applied",
            message=f"{objective.id}: difficulty {before} → {after} ({override.reason})"))
        replaced[objective.id] = (objective.model_copy(update={"difficulty_levels": after})
                                  if after else None)
        if not after:
            issues.append(AllocationIssue(
                severity="warning", code="objective_override_excludes",
                message=f"{objective.id}: no difficulty level left after the override; "
                        "objective not used"))
    adjusted = [replaced.get(o.id, o) if o.id in replaced else o for o in objectives]
    return [o for o in adjusted if o is not None], applied


def _capacity_report(spec: AssessmentSpec, objectives: list[Objective],
                     scope: ScopeArtifact | None, source_mode: str | None,
                     carried: dict[str, set[str]]) -> list[CapacityUse]:
    """Per capacity-bounded objective: requested (planned without capacities) vs allocated."""
    unbounded = plan(spec, [o.model_copy(update={"capacity": None}) for o in objectives],
                     scope, source_mode)
    requested: dict[str, set[str]] = defaultdict(set)
    for family in unbounded.families:
        if family.objective_id:
            requested[family.objective_id].add(family.family_id)
    return [CapacityUse(objective_id=o.id, capacity=o.capacity,
                        requested_families=len(requested[o.id]),
                        allocated_families=len(carried[o.id]),
                        utilization=round(len(carried[o.id]) / o.capacity, 3))
            for o in sorted(objectives, key=lambda o: o.id) if o.capacity is not None]


def _report_allocation(instance: _Instance, eligible: list[Objective],
                       chosen: list[Objective | None], pool: QuestionPool,
                       issues: list[AllocationIssue], where: dict,
                       remaining: dict[str, int] | None = None) -> None:
    missing = Counter(d for d, o in zip(instance.difficulties, chosen) if o is None)
    for difficulty, count in sorted(missing.items()):
        supporting = sum(o.supports(difficulty) for o in eligible)
        used = Counter(o.id for o in chosen if o is not None)
        full = sum(o.supports(difficulty) and o.id in (remaining or {})      # after this instance
                   and remaining[o.id] - used[o.id] <= 0 for o in eligible)
        too_narrow = sum(o.supports(difficulty) and not o.supports_versions(difficulty,
                                                                            pool.variants)
                         for o in eligible)
        if supporting and too_narrow == supporting:
            issues.append(AllocationIssue(
                severity="error", code="variant_infeasible",
                message=f"{count} {difficulty} famil{'y' if count == 1 else 'ies'} with "
                        f"{pool.variants} versions in {pool.tag} {instance.label} cannot be "
                        f"allocated: none of the {supporting} supporting objective(s) supports "
                        f"{pool.variants} genuinely distinct versions at {difficulty} "
                        "(variant feasibility)", **where))
            continue
        if supporting == 0:
            reason = "no eligible objective supports it"
        else:
            # Name every binding constraint: variant feasibility, objective capacity,
            # max_families_per_objective (only when configured).
            causes = []
            if too_narrow:
                causes.append(f"{too_narrow} support fewer than {pool.variants} genuinely "
                              f"distinct versions at {difficulty} (variant feasibility)")
            if full:
                causes.append(f"{full} reached their objective capacity")
            if pool.max_families_per_objective is not None:
                causes.append(f"the rest reached max_families_per_objective="
                              f"{pool.max_families_per_objective}")
            reason = (f"of its {supporting} supporting objective(s), " + "; ".join(causes)
                      if causes else f"its {supporting} supporting objective(s) are fully used")
        issues.append(AllocationIssue(
            severity="error", code="variant_infeasible" if too_narrow else "difficulty_unsupported",
            message=f"{count} {difficulty} famil{'y' if count == 1 else 'ies'}"
                    + (f" with {pool.variants} versions" if too_narrow else "")
                    + f" in {pool.tag} {instance.label} cannot be allocated: {reason}", **where))
    uses = Counter(o.id for o in chosen if o is not None)
    repeated = {oid: n for oid, n in uses.items() if n > 1}
    if repeated:
        why = (f"{len(eligible)} eligible objectives for {len(chosen)} families"
               if len(chosen) > len(eligible) else "difficulty constraints")
        issues.append(AllocationIssue(
            severity="warning", code="objective_repeated",
            message=f"{pool.tag} {instance.label}: {len(repeated)} objective(s) assessed by "
                    f"more than one family ({why}); max {max(repeated.values())} per objective",
            **where))


def _objective_of(family: FamilySlot, usable: list[Objective]) -> Objective | None:
    return next((o for o in usable if o.id == family.objective_id), None)


def _reusable_families(pool: QuestionPool,
                       planned: dict[str, list[FamilySlot]]) -> list[FamilySlot]:
    if not pool.family_reuse.allowed:
        return []
    return [f for source in pool.family_reuse.source_pools
            for f in planned.get(source, []) if f.reused_from_pool is None]


def _take_reusable(reusable: list[FamilySlot], instance: _Instance,
                   difficulty: str) -> FamilySlot | None:
    for i, family in enumerate(reusable):
        same_unit = instance.unit is None or family.unit == instance.unit
        same_segment = instance.segment is None or family.segment == instance.segment
        if family.difficulty == difficulty and same_unit and same_segment:
            return reusable.pop(i)
    return None


def _family_tags(spec: AssessmentSpec, pool: QuestionPool, family: FamilySlot,
                 objective: Objective | None) -> dict[str, str | None]:
    """Family-level metadata; 'version' is per variant (family.variants)."""
    blueprint_values = {"pool": pool.tag, "unit": family.unit, "family": family.family_id,
                        "difficulty": family.difficulty, "segment": family.segment,
                        "objective": family.objective_id, "version": None}
    tags: dict[str, str | None] = {}
    for name, field in spec.metadata_fields.items():
        if field.source == "spec":
            tags[name] = field.value
        elif field.source == "pool":
            tags[name] = pool.tag
        elif field.source == "blueprint":
            tags[name] = blueprint_values.get(name)
        elif field.source == "analysis" and objective is not None:
            value = getattr(objective, name, None)
            tags[name] = value if isinstance(value, str) else None
        else:                                  # generation (or no objective): filled later
            tags[name] = None
    return tags


def _pool_plans(spec: AssessmentSpec, families: list[FamilySlot]) -> list[PoolPlan]:
    policy = spec.variant_policy
    plans = []
    for pool in spec.enabled_pools:
        mine = [f for f in families if f.pool == pool.tag]
        labels = spec.metadata_fields["version"].labels[: pool.variants]
        plans.append(PoolPlan(
            tag=pool.tag, code=pool.code,
            scope=pool.scope.per + (f" {pool.scope.segment}" if pool.scope.segment else ""),
            instances=sorted({f.instance for f in mine}), families=len(mine),
            variants=pool.variants, questions=sum(len(f.variants) for f in mine),
            difficulty=dict(Counter(f.difficulty for f in mine)),
            units=dict(Counter(f.unit for f in mine)),
            objectives_used=len({f.objective_id for f in mine if f.objective_id}),
            rules=list(pool.rules),
            variant_requirements=VariantRequirements(
                versions=labels, preserve=policy.preserve, vary_one_of=policy.vary_one_of,
                insufficient=policy.insufficient, rules=list(spec.variant_rules))
            if pool.variants > 1 else None,
        ))
    return plans


def _fingerprint(spec: AssessmentSpec, objectives: list[Objective] | None,
                 scope: ScopeArtifact | None) -> str:
    # Generation-only settings (not planning inputs) stay out so they never invalidate plans.
    # objective_overrides enter through the adjusted objectives they produce, so an
    # override that does not apply leaves an existing plan's fingerprint unchanged.
    payload = {"spec": spec.model_dump(mode="json", exclude={"course_memory_patterns",
                                                             "objective_overrides"}),
               "objectives": [o.model_dump(exclude={k for k in ("capacity", "variant_feasibility")
                                                    if getattr(o, k) is None})
                              for o in sorted(objectives or [], key=lambda o: o.id)],
               "scope": scope.model_dump(mode="json") if scope is not None else None,
               "blueprint_version": BLUEPRINT_VERSION}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_blueprint(blueprint: Blueprint, spec: AssessmentSpec,
                       objectives: list[Objective] | None = None,
                       scope: ScopeArtifact | None = None) -> list[AllocationIssue]:
    """
    Deterministic checks of a blueprint against its spec (and objectives/scope):
    counts (families, versions, questions, difficulty and unit totals per
    instance), uniqueness (family ids across pools, version and question ids),
    configuration (known pools/units/segments), and — when objectives are given —
    that every family has exactly one in-scope objective of its unit and segment
    that supports its difficulty, with source provenance.
    """
    issues: list[AllocationIssue] = []

    def error(code: str, message: str, **where) -> None:
        issues.append(AllocationIssue(severity="error", code=code, message=message, **where))

    level_order = [d.id for d in spec.difficulty_levels]
    pools = {p.tag: p for p in spec.enabled_pools}
    units = {u.id: u for u in spec.units}
    by_pool: dict[str, list[FamilySlot]] = defaultdict(list)
    for family in blueprint.families:
        if family.pool not in pools:
            error("unknown_pool", f"family {family.family_id} belongs to unknown or disabled "
                                  f"pool '{family.pool}'")
            continue
        by_pool[family.pool].append(family)
        if family.unit not in units and family.unit != MODULE_SCOPE:
            error("unknown_unit", f"family {family.family_id} has unknown unit '{family.unit}'")
        elif family.segment is not None and family.segment not in [
                s.id for s in units[family.unit].segments]:
            error("unknown_segment", f"family {family.family_id} has unknown segment "
                                     f"'{family.segment}'")

    # -- counts ---------------------------------------------------------------
    for tag, pool in pools.items():
        expected = _instances(spec, pool, level_order)
        mine = by_pool.get(tag, [])
        want = sum(len(i.difficulties) for i in expected)
        if len(mine) != want:
            error("family_count", f"{tag}: {len(mine)} families planned, configuration "
                                  f"requires {want}", pool=tag)
        for instance in expected:
            got = Counter(f.difficulty for f in mine if f.instance == instance.label
                          and (instance.unit is None or f.unit == instance.unit))
            if got and got != Counter(instance.difficulties):
                error("difficulty_totals", f"{tag} {instance.label}: difficulty "
                      f"{dict(got)} ≠ configured {dict(Counter(instance.difficulties))}",
                      pool=tag, instance=instance.label)
        for family in mine:
            if len(family.variants) != pool.variants:
                error("version_count", f"{family.family_id}: {len(family.variants)} versions, "
                                       f"pool requires {pool.variants}", pool=tag)
        if pool.unit_counts is not None and mine:
            got_units = Counter(f.unit for f in mine)
            want_units = Counter({u: c for u, c in pool.unit_counts.items() if c})
            if got_units != want_units and len(mine) == want:
                error("unit_totals", f"{tag}: units {dict(got_units)} ≠ configured "
                                     f"{dict(want_units)}", pool=tag)

    # -- uniqueness -----------------------------------------------------------
    owner: dict[str, str] = {}
    for family in blueprint.families:
        first = owner.setdefault(family.family_id, family.pool)
        if first != family.pool and family.reused_from_pool != first:
            error("family_id_collision", f"family id {family.family_id} used by '{first}' and "
                  f"'{family.pool}' without explicit family reuse", pool=family.pool)
        versions = [v.version for v in family.variants]
        if len(set(versions)) != len(versions):
            error("version_id_duplicate", f"{family.family_id}: repeated version labels "
                                          f"{versions}", pool=family.pool)
    for tag, mine in by_pool.items():
        ids = [v.question_id for f in mine for v in f.variants]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            error("question_id_duplicate", f"{tag}: duplicate question ids {dupes[:5]}", pool=tag)
        within = [f.family_id for f in mine]
        if len(set(within)) != len(within):
            error("family_id_duplicate", f"{tag}: a family id appears twice in the pool", pool=tag)

    # -- objectives, scope, difficulty, provenance ----------------------------
    if objectives is not None:
        known = {o.id: o for o in objectives}
        in_scope = set(scope.in_scope_ids()) if scope is not None else None
        for family in blueprint.families:
            where = dict(pool=family.pool, instance=family.instance)
            objective = known.get(family.objective_id) if family.objective_id else None
            if objective is None:
                if family.objective_id is not None:
                    error("unknown_objective", f"{family.family_id}: objective "
                          f"{family.objective_id} is not in the objective set", **where)
                else:
                    error("family_without_objective",
                          f"{family.family_id}: no learning objective allocated", **where)
                continue
            if family.unit != objective.unit:
                error("objective_wrong_unit", f"{family.family_id}: objective "
                      f"{objective.id} is from unit {objective.unit}, family is {family.unit}",
                      **where)
            if family.segment is not None and objective.segment != family.segment:
                error("objective_wrong_segment", f"{family.family_id}: objective "
                      f"{objective.id} is not in segment {family.segment}", **where)
            if not objective.supports(family.difficulty):
                error("difficulty_not_allowed", f"{family.family_id}: objective "
                      f"{objective.id} does not support {family.difficulty}", **where)
            if not family.source_refs:
                issues.append(AllocationIssue(
                    severity="error" if scope is not None else "warning",
                    code="missing_provenance",
                    message=f"{family.family_id}: no source references", **where))
            elif in_scope is not None and not set(family.source_refs) <= in_scope:
                error("out_of_scope_reference", f"{family.family_id}: cites out-of-scope "
                      f"section(s) {sorted(set(family.source_refs) - in_scope)}", **where)
        carried: dict[str, set[str]] = defaultdict(set)
        for family in blueprint.families:
            if family.objective_id in known:
                carried[family.objective_id].add(family.family_id)
        for oid, ids in sorted(carried.items()):
            cap = known[oid].capacity
            if cap is not None and len(ids) > cap:
                error("objective_capacity_exceeded", f"objective {oid} carries {len(ids)} "
                      f"distinct families across pools; its capacity is {cap}")
        for family in blueprint.families:
            objective = known.get(family.objective_id) if family.objective_id else None
            if objective is not None and not objective.supports_versions(
                    family.difficulty, len(family.variants)):
                error("variant_infeasible", f"{family.family_id}: objective {objective.id} "
                      f"supports {(objective.variant_feasibility or {}).get(family.difficulty, 0)}"
                      f" distinct version(s) at {family.difficulty}, family has "
                      f"{len(family.variants)}", pool=family.pool, instance=family.instance)
    return issues
