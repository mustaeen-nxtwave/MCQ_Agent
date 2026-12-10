"""
Phase 3: source ingestion (.md / .docx / .pptx), scope resolution, chunked
analysis, learning objectives, provenance and caching. Uses a non-IoT subject.
"""

import copy
import re
import shutil

import pytest

from mcq_agent import objectives as objectives_mod
from mcq_agent.blueprint import plan
from mcq_agent.config import Settings
from mcq_agent.objectives import ChunkAnalysis, ChunkConcept, ChunkObjective, analyze_sources, build_chunks
from mcq_agent.scope import generation_sections, render_generation_source, resolve_scope
from mcq_agent.sources import load_bundle, load_docx, load_markdown
from mcq_agent.spec import AssessmentSpec, load_spec

from tests.fakes import REPO_ROOT, FakeLLMClient
from tests.source_builders import (
    BIOLOGY,
    BIOLOGY_SLIDES,
    biology_spec_data,
    write_docx,
    write_md,
    write_pptx,
)

NUCLEUS_TEXT = "The nucleus stores the genome"
REFERENCES_TEXT = "Campbell Biology"


@pytest.fixture
def files(tmp_path):
    return {"md": write_md(BIOLOGY, tmp_path / "bio.md"),
            "docx": write_docx(BIOLOGY, tmp_path / "bio.docx"),
            "pptx": write_pptx(BIOLOGY_SLIDES, tmp_path / "bio.pptx",
                               notes={1: "Mention osmosis"})}


@pytest.fixture
def spec():
    return AssessmentSpec.model_validate(biology_spec_data())


def _settings(tmp_path, **overrides):
    values = dict(provider="groq", prompts_dir=str(REPO_ROOT / "prompts"),
                  log_db_path=str(tmp_path / "runs.db"), critic_concurrency=2)
    values.update(overrides)
    return Settings(**values)


def _ids_in(prompt: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"\[((?:rm:section|ppt:slide)-\d+)\]", prompt)))


def claims(*levels: str) -> list:
    from mcq_agent.objectives import DifficultyClaim
    return [DifficultyClaim(level=lvl, evidence=f"the section supports {lvl} questions")
            for lvl in levels]


def capacity(*points: str, confidence: str = "high"):
    from mcq_agent.objectives import CapacityClaim
    return CapacityClaim(assessment_points=list(points), confidence=confidence)


def extras(*cases: str, taught: tuple[str, ...] = (), derived: tuple[str, ...] = ()) -> dict:
    """The Phase 5.5 analysis fields: variation cases (all levels), taught, derived."""
    from mcq_agent.objectives import VariationCase
    return {"variation": [VariationCase(case=c, reasoning=c, levels=[]) for c in cases],
            "taught": list(taught), "derived": list(derived)}


def section_points(body: str, section_id: str, limit: int = 5) -> list[str]:
    """Grounded assessment points for a fake analysis: word pairs from the section's text."""
    parts = re.split(r"(?m)^(?=\[(?:rm:section|ppt:slide)-\d+\] )", body)
    text = next((p.split("\n", 1)[-1] for p in parts if p.startswith(f"[{section_id}]")), "")
    words = re.findall(r"[A-Za-z]{4,}", text)
    return [" ".join(words[i:i + 2]) for i in range(0, min(len(words), 2 * limit), 2)] or [section_id]


def fake_chunk_analyst(prompt: str) -> ChunkAnalysis:
    """One concept + objective per section (named from its heading), plus bad citations."""
    body = prompt.split("<source_sections>")[1]
    headings = dict(re.findall(r"^\[((?:rm:section|ppt:slide)-\d+)\] (.+)$", body, re.MULTILINE))
    ids = _ids_in(body)
    return ChunkAnalysis(
        concepts=[ChunkConcept(name=headings.get(i, i), summary="s", section_ids=[i]) for i in ids],
        objectives=[ChunkObjective(objective=f"Explain what the source teaches about {headings.get(i, i)}",
                                   concept=headings.get(i, i),
                                   section_ids=[i, "rm:section-999"],
                                   cognitive_level="analyze", difficulty_support=claims("easy", "hard", "x"),
                                   capacity=capacity(*section_points(body, i)),
                                   **extras(*section_points(body, i)))
                    for i in ids]
        + [ChunkObjective(objective="Recall something not in the chunk", concept="none",
                          section_ids=["rm:section-999"], cognitive_level="remember",
                          difficulty_support=claims("easy"), capacity=capacity("something"),
                          **extras())],
    )


def _client(**extra):
    return FakeLLMClient({"ChunkAnalysis": fake_chunk_analyst, **extra})


# ---------------------------------------------------------------------------
# Input formats and missing PPT
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("rm, ppt, mode", [
    ("docx", None, "rm_only"), ("md", None, "rm_only"),
    ("docx", "pptx", "rm_with_ppt"), ("md", "pptx", "rm_with_ppt"),
])
def test_all_four_input_combinations(files, spec, rm, ppt, mode):
    bundle = load_bundle(files[rm], files[ppt] if ppt else None)
    scope = resolve_scope(bundle, spec)

    assert bundle.source_mode == mode and bundle.ppt_supplied == (ppt is not None)
    assert bundle.reading_material.format == rm
    assert scope.in_scope_ids()
    assert all(s.id.startswith("rm:section-") for s in bundle.reading_material.sections)
    if ppt:
        assert [s.id for s in bundle.ppt.sections] == ["ppt:slide-1", "ppt:slide-2"]


def test_missing_ppt_is_valid_and_recorded(files, spec, tmp_path):
    artifact = analyze_sources(load_bundle(files["md"]), spec, _settings(tmp_path), _client(),
                               tmp_path / "runs.db")
    assert artifact.source_mode == "rm_only" and artifact.ppt_supplied is False
    assert artifact.objectives


def test_bad_inputs_are_reported(files, tmp_path):
    with pytest.raises(FileNotFoundError):
        load_bundle(files["md"], tmp_path / "missing.pptx")
    with pytest.raises(ValueError, match="Unsupported Reading Material"):
        load_bundle(files["pptx"])
    with pytest.raises(ValueError, match="Unsupported PPT"):
        load_bundle(files["md"], files["docx"])


# ---------------------------------------------------------------------------
# Common source model
# ---------------------------------------------------------------------------

def _content(section):
    return (section.heading_path, section.level, section.text, section.code,
            [t.rows for t in section.tables], [f.alt_text for f in section.figures])


def test_md_and_docx_produce_equivalent_sections(files):
    md, docx = load_markdown(files["md"]), load_docx(files["docx"])
    assert [_content(s) for s in md.sections] == [_content(s) for s in docx.sections]
    assert [s.id for s in md.sections] == [s.id for s in docx.sections]


def test_sections_keep_structure_and_provenance(files):
    sections = {s.title: s for s in load_markdown(files["md"]).sections}
    membrane, nucleus, light = (sections["The Cell Membrane"], sections["The Nucleus"],
                                sections["Light Reactions"])

    assert membrane.heading_path == ["Cell Structure", "The Cell Membrane"] and membrane.level == 2
    assert "- Membrane proteins act as channels for ions." in membrane.text
    assert "1. Transcription copies a gene" in nucleus.text
    assert nucleus.tables[0].rows[1] == ["Nucleus", "Stores the genome"]
    assert light.code == ["6CO2 + 6H2O -> C6H12O6 + 6O2"]
    assert light.figures[0].alt_text == "Diagram of a chloroplast"
    assert "image not available" in light.render()
    assert membrane.file.endswith("bio.md") and membrane.locator.startswith("lines ")


def test_docx_captions_attach_to_figures(tmp_path):
    blocks = [("h", 1, "Topic"), ("p", "Some text here."), ("image", "alt"),
              ("caption", "Figure 1: A diagram")]
    section = load_docx(write_docx(blocks, tmp_path / "c.docx")).sections[0]
    assert section.figures[0].caption == "Figure 1: A diagram"
    assert "Figure 1" not in section.text


def test_pptx_slides_titles_bullets_tables_and_notes(tmp_path, spec):
    deck = write_pptx(BIOLOGY_SLIDES + [("Summary", ["Key facts"], [["A", "B"], ["1", "2"]])],
                      tmp_path / "d.pptx", notes={1: "Mention osmosis"})
    without = load_bundle(write_md(BIOLOGY, tmp_path / "x.md"), deck).ppt.sections
    with_notes = load_bundle(tmp_path / "x.md", deck, include_speaker_notes=True).ppt.sections

    assert without[0].title == "The Cell Membrane" and without[0].locator == "slide 1"
    assert without[0].text.splitlines()[0] == "- Phospholipid bilayer"
    assert without[2].tables[0].rows == [["A", "B"], ["1", "2"]]
    assert without[0].notes is None and with_notes[0].notes == "Mention osmosis"


# ---------------------------------------------------------------------------
# Scope: RM only and RM + PPT
# ---------------------------------------------------------------------------

def test_rm_only_scope_comes_from_the_reading_material(files, spec):
    scope = resolve_scope(load_bundle(files["md"]), spec)
    titles = {s.title: s for s in scope.sections}

    assert titles["The Nucleus"].in_scope and titles["The Calvin Cycle"].in_scope
    assert titles["References"].reason.startswith("excluded_heading")
    assert titles["Cell Structure"].reason == "no_content"
    assert scope.items == []            # each in-scope section is its own scope


def test_ppt_establishes_scope_and_unmatched_rm_is_excluded(files, spec):
    scope = resolve_scope(load_bundle(files["md"], files["pptx"]), spec)
    titles = {s.title: s for s in scope.sections if s.source_type == "reading_material"}

    assert titles["The Cell Membrane"].scope_refs == ["ppt:slide-1"]
    assert titles["Light Reactions"].scope_refs == ["ppt:slide-2"]
    assert titles["The Nucleus"].reason == "not_in_ppt_scope"
    assert titles["The Calvin Cycle"].reason == "ambiguous_unresolved"   # no LLM matcher given
    assert {i.id: i.depth_refs for i in scope.items} == {
        "scope:ppt:slide-1": [titles["The Cell Membrane"].section_id],
        "scope:ppt:slide-2": [titles["Light Reactions"].section_id]}


def test_llm_decides_only_ambiguous_matches(files, spec):
    asked = []

    def matcher(section, candidates):
        asked.append((section.title, [c.id for c in candidates]))
        return ["ppt:slide-2"] if section.title == "The Calvin Cycle" else []

    scope = resolve_scope(load_bundle(files["md"], files["pptx"]), spec, matcher=matcher)
    calvin = next(s for s in scope.sections if s.title == "The Calvin Cycle")

    assert asked == [("The Calvin Cycle", ["ppt:slide-2"])]      # clear cases never asked
    assert calvin.in_scope and calvin.match_method == "llm"
    assert calvin.scope_refs == ["ppt:slide-2"]


def test_llm_matcher_cannot_pull_in_slides_it_was_not_offered(files, spec):
    scope = resolve_scope(load_bundle(files["md"], files["pptx"]), spec,
                          matcher=lambda s, c: ["ppt:slide-99"])
    calvin = next(s for s in scope.sections if s.title == "The Calvin Cycle")
    assert not calvin.in_scope and calvin.reason == "not_in_ppt_scope"


def test_out_of_scope_content_never_reaches_generation(files, spec, tmp_path):
    bundle = load_bundle(files["docx"], files["pptx"])
    client = _client()
    artifact = analyze_sources(bundle, spec, _settings(tmp_path), client, tmp_path / "runs.db")

    rendered = render_generation_source(bundle, artifact.scope)
    chunk_text = " ".join(p for name, p in client.calls if name == "ChunkAnalysis")
    for text in (NUCLEUS_TEXT, REFERENCES_TEXT, "Calvin cycle in the stroma"):
        assert text not in rendered and text not in chunk_text
    out_of_scope = {s.section_id for s in artifact.scope.sections if not s.in_scope}
    assert not out_of_scope & {s.id for s in generation_sections(bundle, artifact.scope)}
    assert not out_of_scope & {r for o in artifact.objectives for r in o.source_refs}


# ---------------------------------------------------------------------------
# Units and segments
# ---------------------------------------------------------------------------

def test_configured_unit_headings_are_respected(files, spec):
    scope = resolve_scope(load_bundle(files["md"]), spec)
    by_unit = {u.unit: {scope.section(i).title for i in u.section_ids} for u in scope.units}
    assert by_unit == {"B1": {"The Cell Membrane", "The Nucleus"},
                       "B2": {"Light Reactions", "The Calvin Cycle"}}
    assert {m for u in scope.units for m in u.methods} == {"explicit_headings"}


def test_units_are_never_guessed(files):
    data = biology_spec_data()
    for unit in data["units"]:
        unit["headings"] = []
    data["units"][0]["title"] = "Genetics"                  # matches no top-level heading
    scope = resolve_scope(load_bundle(files["md"]), AssessmentSpec.model_validate(data))

    cell = [s for s in scope.sections if s.title in ("The Cell Membrane", "The Nucleus")]
    assert all(s.reason == "unassigned_unit" for s in cell)
    assert any("could not be mapped" in w for w in scope.warnings)
    photo = next(s for s in scope.sections if s.title == "Light Reactions")
    assert photo.unit == "B2" and photo.unit_method == "title_match"


def test_explicit_unit_override_and_single_unit(files, spec):
    scope = resolve_scope(load_bundle(files["md"]), spec, unit_override="B2")
    assert {s.unit for s in scope.sections} == {"B2"}
    with pytest.raises(ValueError, match="unknown unit"):
        resolve_scope(load_bundle(files["md"]), spec, unit_override="B9")

    data = biology_spec_data()
    data["units"] = [{"id": "ONLY", "title": "Anything"}]
    single = resolve_scope(load_bundle(files["md"]), AssessmentSpec.model_validate(data))
    assert {u.unit: u.methods for u in single.units} == {"ONLY": ["single_unit"]}


def test_configured_segment_headings_are_respected(files, spec):
    scope = resolve_scope(load_bundle(files["md"]), spec)
    b1 = next(u for u in scope.units if u.unit == "B1")
    assert {k: (v.method, [scope.section(i).title for i in v.section_ids])
            for k, v in b1.segments.items()} == {
        "S1": ("explicit_headings", ["The Cell Membrane"]),
        "S2": ("explicit_headings", ["The Nucleus"])}


def test_segment_fallback_is_configuration_not_code(files):
    data = biology_spec_data(segment_headings=False)
    unresolved = resolve_scope(load_bundle(files["md"]), AssessmentSpec.model_validate(data))
    b1 = next(u for u in unresolved.units if u.unit == "B1")
    assert {v.method for v in b1.segments.values()} == {"unresolved"}
    assert any("segments unresolved" in w for w in unresolved.warnings)

    data["segment_fallback"] = "split_even"
    split = resolve_scope(load_bundle(files["md"]), AssessmentSpec.model_validate(data))
    b1 = next(u for u in split.units if u.unit == "B1")
    assert {k: v.method for k, v in b1.segments.items()} == {"S1": "split_even",
                                                             "S2": "split_even"}
    assert sum(len(v.section_ids) for v in b1.segments.values()) == 2


# ---------------------------------------------------------------------------
# Objectives and provenance
# ---------------------------------------------------------------------------

def test_provenance_survives_source_to_scope_to_objective(files, spec, tmp_path):
    bundle = load_bundle(files["md"], files["pptx"])
    artifact = analyze_sources(bundle, spec, _settings(tmp_path), _client(), tmp_path / "runs.db")

    assert artifact.objectives
    for objective in artifact.objectives:
        for ref in objective.source_refs:
            section = bundle.section(ref)                       # resolves to a real section
            assert artifact.scope.section(ref).in_scope
            assert section.file and section.locator
        assert objective.scope_refs and all(r.startswith("ppt:slide-") for r in objective.scope_refs)
        assert "rm:section-999" not in objective.source_refs   # invalid citation dropped
        assert objective.difficulty_levels == ["easy", "hard"]  # unknown level dropped
        assert objective.unit in {"B1", "B2"}
    assert not any("not in the chunk" in o.objective for o in artifact.objectives)
    assert any("discarded objective" in w for w in artifact.warnings)


def test_cross_chunk_merge_pools_duplicates_but_keeps_distinct_objectives(files, spec):
    from mcq_agent.objectives import Chunk, merge_chunk_results

    scope = resolve_scope(load_bundle(files["md"]), spec)
    membrane, nucleus = [scope.section(i).section_id for i in scope.in_scope_ids(unit="B1")]
    a = Chunk(id="B1:chunk-1", unit="B1", section_ids=[membrane], text="")
    b = Chunk(id="B1:chunk-2", unit="B1", section_ids=[nucleus], text="")

    def objective(text, ref):
        return ChunkObjective(objective=text, concept="c", section_ids=[ref],
                              cognitive_level="remember", difficulty_support=claims("easy"),
                              capacity=capacity(text), **extras())

    results = [
        (a, ChunkAnalysis(concepts=[], objectives=[
            objective("Explain how the membrane controls what enters the cell", membrane),
            objective("Identify the role of nuclear pores in transport", membrane)])),
        (b, ChunkAnalysis(concepts=[], objectives=[
            objective("Explain how the membrane controls what enters the cell.", nucleus),
            objective("Identify the role of membrane pores in transport", nucleus)])),
    ]
    _concepts, merged, _warnings = merge_chunk_results(results, spec, scope, Settings())

    by_text = {o.objective.rstrip("."): o.source_refs for o in merged}
    assert by_text["Explain how the membrane controls what enters the cell"] == [membrane, nucleus]
    assert "Identify the role of nuclear pores in transport" in by_text
    assert "Identify the role of membrane pores in transport" in by_text   # one word apart, kept


def test_objectives_feed_the_blueprint(files, spec, tmp_path):
    artifact = analyze_sources(load_bundle(files["md"]), spec, _settings(tmp_path), _client(),
                               tmp_path / "runs.db")
    objectives = artifact.to_blueprint_objectives()
    blueprint = plan(spec, objectives)
    used = {s.objective_id for s in blueprint.slots}

    assert used and used <= {o.id for o in objectives}
    assert all(o.source_refs and o.topic for o in objectives)
    b1 = [o for o in artifact.objectives if o.unit == "B1"]
    assert {o.segment for o in b1} == {"S1", "S2"}


# ---------------------------------------------------------------------------
# Long documents and caching
# ---------------------------------------------------------------------------

def _long_document(tmp_path, sections=60, words=400):
    blocks = [("h", 1, "Big Unit")]
    for i in range(sections):
        blocks += [("h", 2, f"Topic {i}"),
                   ("p", " ".join(f"term{i}x{j}" for j in range(words)))]
    return write_md(blocks, tmp_path / "long.md")


def test_long_documents_are_chunked_into_a_compact_artifact(tmp_path):
    data = biology_spec_data()
    data["units"] = [{"id": "BIG", "title": "Big Unit"}]
    spec = AssessmentSpec.model_validate(data)
    bundle = load_bundle(_long_document(tmp_path))
    settings = _settings(tmp_path, analysis_chunk_chars=8000)
    client = _client()

    artifact = analyze_sources(bundle, spec, settings, client, tmp_path / "runs.db")

    calls = [p for name, p in client.calls if name == "ChunkAnalysis"]
    assert len(calls) == len(artifact.chunks) > 1
    assert all(c.chars <= 8000 for c in artifact.chunks)
    covered = {i for c in artifact.chunks for i in c.section_ids}
    assert covered == set(artifact.scope.in_scope_ids())
    source_chars = sum(len(s.render()) for s in bundle.sections)
    assert len(artifact.to_json(indent=None)) < source_chars / 3


def test_oversized_section_is_split_but_keeps_its_id(tmp_path):
    data = biology_spec_data()
    data["units"] = [{"id": "BIG", "title": "Big Unit"}]
    bundle = load_bundle(_long_document(tmp_path, sections=1, words=3000))
    scope = resolve_scope(bundle, AssessmentSpec.model_validate(data))
    (section_id,) = scope.in_scope_ids()          # the h1 has no content; the h2 holds it all
    chunks = build_chunks(bundle, scope, max_chars=5000)
    assert len(chunks) > 1 and all(c.section_ids == [section_id] for c in chunks)
    assert all(len(c.text) <= 5000 for c in chunks)
    assert all(c.text.startswith(f"[{section_id}]") for c in chunks)   # id survives every part
    words = " ".join(c.text for c in chunks)
    assert "term0x0 " in words and "term0x2999" in words              # nothing lost


def test_cache_invalidates_on_relevant_changes(files, spec, tmp_path, monkeypatch):
    db = tmp_path / "runs.db"

    def run(bundle, settings, the_spec=spec):
        client = _client()
        artifact = analyze_sources(bundle, the_spec, settings, client, db)
        return client.count("ChunkAnalysis"), artifact

    md = load_bundle(files["md"])
    base = _settings(tmp_path)
    first, _ = run(md, base)
    again, cached = run(md, base)
    assert first > 0 and again == 0 and all(c.cached for c in cached.chunks)

    assert run(md, base.model_copy(update={"analyzer_model": "other-model"}))[0] == first

    prompts = tmp_path / "prompts"
    shutil.copytree(REPO_ROOT / "prompts", prompts)
    (prompts / "objectives.txt").write_text(
        (prompts / "objectives.txt").read_text(encoding="utf-8") + "\nExtra rule.", encoding="utf-8")
    assert run(md, base.model_copy(update={"prompts_dir": str(prompts)}))[0] == first

    assert run(load_bundle(files["md"], files["pptx"]), base)[0] > 0      # source mode change

    data = biology_spec_data()
    data["difficulty_levels"][0]["description"] = "plain recall only"
    assert run(md, base, AssessmentSpec.model_validate(data))[0] == first   # config change

    edited = tmp_path / "edited.md"
    edited.write_text(files["md"].read_text(encoding="utf-8").replace(
        "Rubisco catalyses", "The enzyme rubisco catalyses"), encoding="utf-8")
    changed, artifact = run(load_bundle(edited), base)
    assert 0 < changed < first                              # only the edited unit's chunk
    assert any(c.cached for c in artifact.chunks)

    monkeypatch.setattr(objectives_mod.ChunkAnalysis, "model_json_schema",
                        classmethod(lambda cls, *a, **k: {"changed": True}))
    assert run(md, base)[0] == first                        # schema change


# ---------------------------------------------------------------------------
# Subject agnosticism and compatibility
# ---------------------------------------------------------------------------

def test_new_layer_contains_no_subject_specific_assumptions():
    terms = ["iot", "esp32", "mqtt", "ros 2", "rclpy", "robot", "sensor", "gpio", "applied_iot"]
    paths = [REPO_ROOT / "mcq_agent" / f"{m}.py" for m in ("sources", "scope", "objectives")]
    paths += [REPO_ROOT / "prompts" / f for f in ("objectives.txt", "scope_match.txt")]
    for path in paths:
        text = path.read_text(encoding="utf-8").lower()
        assert not [t for t in terms if re.search(rf"\b{re.escape(t)}\b", text)], path.name


def test_applied_iot_benchmark_source_scope(tmp_path):
    spec = load_spec(REPO_ROOT / "specs" / "applied_iot.yaml")
    bundle = load_bundle(REPO_ROOT / "examples" / "IoT_Foundations_RMA.md")
    scope = resolve_scope(bundle, spec)

    assert len(bundle.reading_material.sections) == 22
    assert {s.title for s in scope.sections if s.reason and s.reason.startswith("excluded")} == {
        "What Comes Next", "References"}
    u1 = scope.units[0]
    assert u1.methods == ["single_unit"]
    assert {v.method for v in u1.segments.values()} == {"split_even"}


def test_analyze_cli_scope_only(files, tmp_path):
    from typer.testing import CliRunner

    from mcq_agent.cli import app

    spec_path = tmp_path / "bio.yaml"
    import yaml
    spec_path.write_text(yaml.safe_dump(biology_spec_data()), encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text(f"log_db_path: {tmp_path / 'runs.db'}\n", encoding="utf-8")
    out = tmp_path / "artifact.json"

    result = CliRunner().invoke(app, ["analyze", "--rm", str(files["docx"]), "--ppt",
                                      str(files["pptx"]), "--spec", str(spec_path), "--scope-only",
                                      "--config", str(config), "-o", str(out)])
    assert result.exit_code == 0, result.output
    assert '"source_mode": "rm_with_ppt"' in out.read_text(encoding="utf-8")
