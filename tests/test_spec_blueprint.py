"""Assessment spec, configurable question pools and the deterministic blueprint planner."""

import copy
from collections import Counter

import pytest
import yaml
from pydantic import ValidationError

from mcq_agent.blueprint import Objective, largest_remainder, plan
from mcq_agent.spec import AssessmentSpec, load_spec

from tests.fakes import REPO_ROOT

APPLIED_IOT = REPO_ROOT / "specs" / "applied_iot.yaml"


@pytest.fixture
def spec_data():
    return yaml.safe_load(APPLIED_IOT.read_text(encoding="utf-8"))


def _pool(data, tag):
    return next(p for p in data["question_pools"] if p["tag"] == tag)


# ---------------------------------------------------------------------------
# The Applied IoT configuration
# ---------------------------------------------------------------------------

def test_applied_iot_spec_plans_the_manual_workflow():
    blueprint = plan(load_spec(APPLIED_IOT))
    summary = blueprint.summary()

    assert {pool: entry["questions"] for pool, entry in summary.items()} == {
        "classroom_a": 5, "classroom_b": 5, "daily_practice": 60, "module_quiz": 90}
    assert summary["daily_practice"]["difficulty"] == {"easy": 6, "medium": 8, "hard": 6}
    assert summary["module_quiz"]["difficulty"] == {"easy": 9, "medium": 12, "hard": 9}
    assert summary["daily_practice"]["families"] == 20
    assert summary["module_quiz"]["families"] == 30


def test_family_ids_tags_and_versions_follow_the_spec():
    blueprint = plan(load_spec(APPLIED_IOT))
    slot = next(s for s in blueprint.slots if s.pool == "daily_practice" and s.index == 14)

    assert slot.family_id == "DP_U1_F014"
    assert [v.question_id for v in slot.variants] == [
        "DP_U1_F014_primary", "DP_U1_F014_v2", "DP_U1_F014_v3"]
    assert slot.tags == {"subject": "Applied_IoT", "pool": "daily_practice", "unit": "U1",
                         "topic": None, "family": "DP_U1_F014", "version": None,
                         "difficulty": "medium", "bloom": None}


def test_export_columns_come_from_metadata_fields():
    columns = [column for _name, column in load_spec(APPLIED_IOT).export_columns()]
    assert columns == ["SUB TOPIC", "POOL", "UNIT", "TOPIC", "FAMILY", "VERSION",
                       "DIFFICULTY", "BLOOM"]


# ---------------------------------------------------------------------------
# Pools are configuration
# ---------------------------------------------------------------------------

def test_new_pool_needs_only_configuration(spec_data):
    spec_data["question_pools"].append({
        "tag": "revision_quiz", "code": "RQ", "families": 10, "variants": 2,
        "scope": {"per": "unit"}, "difficulty": {"easy": 0.3, "medium": 0.4, "hard": 0.3},
    })
    blueprint = plan(AssessmentSpec.model_validate(spec_data))
    entry = blueprint.summary()["revision_quiz"]

    assert entry["families"] == 10 and entry["questions"] == 20
    assert entry["difficulty"] == {"easy": 3, "medium": 4, "hard": 3}


def test_disabled_pool_is_not_planned(spec_data):
    _pool(spec_data, "module_quiz")["enabled"] = False
    blueprint = plan(AssessmentSpec.model_validate(spec_data))
    assert "module_quiz" not in blueprint.summary()


def test_new_tag_needs_only_configuration(spec_data):
    spec_data["metadata_fields"]["term"] = {"source": "spec", "value": "2026-T3"}
    blueprint = plan(AssessmentSpec.model_validate(spec_data))
    assert {s.tags["term"] for s in blueprint.slots} == {"2026-T3"}


def test_engine_code_contains_no_pool_names():
    tags = [p["tag"] for p in yaml.safe_load(APPLIED_IOT.read_text())["question_pools"]]
    for module in ("blueprint", "spec", "pipeline", "generator", "reframer", "validators"):
        source = (REPO_ROOT / "mcq_agent" / f"{module}.py").read_text(encoding="utf-8")
        assert not [t for t in tags + ["classroom", "Applied_IoT"] if t in source], module


# ---------------------------------------------------------------------------
# Family reuse
# ---------------------------------------------------------------------------

def test_families_are_not_reused_across_pools_by_default():
    blueprint = plan(load_spec(APPLIED_IOT))
    owners: dict[str, set[str]] = {}
    for slot in blueprint.slots:
        owners.setdefault(slot.family_id, set()).add(slot.pool)
        assert slot.reused_from_pool is None
    assert all(len(pools) == 1 for pools in owners.values())


def test_family_reuse_can_be_enabled_explicitly(spec_data):
    _pool(spec_data, "module_quiz")["family_reuse"] = {"allowed": True,
                                                        "source_pools": ["daily_practice"]}
    blueprint = plan(AssessmentSpec.model_validate(spec_data))
    dp = {s.family_id: s for s in blueprint.slots if s.pool == "daily_practice"}
    mq = [s for s in blueprint.slots if s.pool == "module_quiz"]
    reused = [s for s in mq if s.reused_from_pool == "daily_practice"]

    assert len(reused) == 20                       # every DP family, once
    assert all(s.family_id in dp and s.difficulty == dp[s.family_id].difficulty for s in reused)
    assert len({s.family_id for s in reused}) == 20
    assert all(s.family_id.startswith("MQ_") for s in mq if s.reused_from_pool is None)
    assert Counter(s.difficulty for s in mq) == {"easy": 9, "medium": 12, "hard": 9}


# ---------------------------------------------------------------------------
# Validation — a bad spec fails before any API call
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mutate, message", [
    (lambda d: _pool(d, "daily_practice")["difficulty"].update(easy=7), "sum to 21"),
    (lambda d: _pool(d, "daily_practice")["difficulty"].update(expert=0), "unknown difficulty"),
    (lambda d: _pool(d, "classroom_a").update(families=5), "exactly one of questions / families"),
    (lambda d: _pool(d, "daily_practice").update(variants=4), "labels"),
    (lambda d: _pool(d, "daily_practice")["rules"].append("nope"), "unknown rule 'nope'"),
    (lambda d: d["rules"].update(bad={"description": "x", "validator": "nope"}),
     "unknown validator"),
    (lambda d: _pool(d, "module_quiz").update(dedup={"against_pools": ["ghost"]}),
     "unknown pool 'ghost'"),
    (lambda d: _pool(d, "module_quiz").update(
        family_reuse={"allowed": True, "source_pools": ["module_quiz"]}), "the pool itself"),
    (lambda d: _pool(d, "module_quiz").update(family_reuse={"allowed": True}),
     "requires source_pools"),
    (lambda d: _pool(d, "classroom_b").update(tag="classroom_a"), "duplicate pool tag"),
    (lambda d: _pool(d, "classroom_b")["scope"].update(segment=3), "no segment 3"),
    (lambda d: _pool(d, "classroom_a").update(variants=2), "not divisible by 2 variants"),
    (lambda d: d["metadata_fields"].pop("family"), "must declare 'family'"),
])
def test_invalid_specs_are_rejected(spec_data, mutate, message):
    data = copy.deepcopy(spec_data)
    mutate(data)
    with pytest.raises(ValidationError, match=message):
        AssessmentSpec.model_validate(data)


# ---------------------------------------------------------------------------
# Allocation
# ---------------------------------------------------------------------------

def test_largest_remainder_is_exact_and_deterministic():
    assert largest_remainder(7, {"easy": 1, "medium": 1, "hard": 1}) == {
        "easy": 3, "medium": 2, "hard": 2}
    assert sum(largest_remainder(30, {"a": 0.3, "b": 0.45, "c": 0.25}).values()) == 30


def test_objectives_spread_evenly_within_scope():
    objectives = [Objective(id=f"O{i}", unit="U1", text=f"objective {i}") for i in range(3)]
    blueprint = plan(load_spec(APPLIED_IOT), objectives)
    dp = Counter(s.objective_id for s in blueprint.slots if s.pool == "daily_practice")
    assert sorted(dp.values()) == [6, 7, 7]


def test_weighted_objectives(spec_data):
    _pool(spec_data, "daily_practice")["objective_distribution"] = "weighted"
    objectives = [Objective(id="O1", unit="U1", text="a", weight=3),
                  Objective(id="O2", unit="U1", text="b", weight=1)]
    blueprint = plan(AssessmentSpec.model_validate(spec_data), objectives)
    dp = Counter(s.objective_id for s in blueprint.slots if s.pool == "daily_practice")
    assert dp == {"O1": 15, "O2": 5}


def test_segment_pools_use_segment_objectives():
    objectives = [Objective(id="A", unit="U1", text="a", segment="S1"),
                  Objective(id="B", unit="U1", text="b", segment="S2")]
    blueprint = plan(load_spec(APPLIED_IOT), objectives)
    assert {s.objective_id for s in blueprint.slots if s.pool == "classroom_a"} == {"A"}
    assert {s.objective_id for s in blueprint.slots if s.pool == "classroom_b"} == {"B"}


def test_plan_is_deterministic(spec_data):
    spec = load_spec(APPLIED_IOT)
    first, second = plan(spec), plan(spec)
    assert first.model_dump() == second.model_dump()
    _pool(spec_data, "daily_practice")["difficulty"] = {"easy": 5, "medium": 9, "hard": 6}
    assert plan(AssessmentSpec.model_validate(spec_data)).fingerprint != first.fingerprint
