"""
Build equivalent .md / .docx / .pptx test sources from one block description,
so no binary fixtures live in the repository.

Blocks:  ("h", level, text) ("p", text) ("bullet", text) ("number", text)
         ("code", text) ("table", rows) ("image", alt) ("caption", text)
"""

from __future__ import annotations

import base64
from pathlib import Path

# 1×1 transparent PNG
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")

# A non-IoT subject: two units, each with explicit headings.
BIOLOGY = [
    ("h", 1, "Cell Structure"),
    ("h", 2, "The Cell Membrane"),
    ("p", "The cell membrane is a phospholipid bilayer that controls what enters and leaves "
          "the cell. It is selectively permeable, so small uncharged molecules cross easily."),
    ("bullet", "Membrane proteins act as channels for ions."),
    ("bullet", "Cholesterol keeps the bilayer fluid at low temperatures."),
    ("h", 2, "The Nucleus"),
    ("p", "The nucleus stores the genome as chromatin and directs transcription. Nuclear "
          "pores regulate traffic between nucleus and cytoplasm."),
    ("number", "Transcription copies a gene into messenger RNA."),
    ("number", "Messenger RNA leaves through a nuclear pore."),
    ("table", [["Organelle", "Function"], ["Nucleus", "Stores the genome"],
               ["Ribosome", "Synthesises proteins"]]),
    ("h", 1, "Photosynthesis"),
    ("h", 2, "Light Reactions"),
    ("p", "Light reactions in the thylakoid membranes capture light energy and produce ATP "
          "and NADPH, releasing oxygen from split water molecules."),
    ("code", "6CO2 + 6H2O -> C6H12O6 + 6O2"),
    ("image", "Diagram of a chloroplast"),
    ("h", 2, "The Calvin Cycle"),
    ("p", "The Calvin cycle in the stroma fixes carbon dioxide into sugar using the ATP and "
          "NADPH made by the light reactions. Rubisco catalyses carbon fixation."),
    ("h", 2, "References"),
    ("p", "Campbell Biology, 12th edition."),
]


def write_md(blocks, path: Path) -> Path:
    lines: list[str] = []
    number = 0
    for block in blocks:
        kind = block[0]
        if kind != "number":
            number = 0
        if kind == "h":
            lines += ["#" * block[1] + " " + block[2], ""]
        elif kind == "p":
            lines += [block[1], ""]
        elif kind == "bullet":
            lines += [f"- {block[1]}"]
        elif kind == "number":
            number += 1
            lines += [f"{number}. {block[1]}"]
        elif kind == "code":
            lines += ["", "```", block[1], "```", ""]
        elif kind == "table":
            rows = block[1]
            lines += ["", "| " + " | ".join(rows[0]) + " |",
                      "|" + "---|" * len(rows[0])]
            lines += ["| " + " | ".join(r) + " |" for r in rows[1:]] + [""]
        elif kind == "image":
            lines += [f"![{block[1]}](figure.png)", ""]
        elif kind == "caption":
            lines += [block[1], ""]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_docx(blocks, path: Path) -> Path:
    import docx
    from docx.shared import Inches

    document = docx.Document()
    image = path.with_suffix(".png")
    image.write_bytes(_PNG)
    for block in blocks:
        kind = block[0]
        if kind == "h":
            document.add_heading(block[2], level=block[1])
        elif kind == "p":
            document.add_paragraph(block[1])
        elif kind == "bullet":
            document.add_paragraph(block[1], style="List Bullet")
        elif kind == "number":
            document.add_paragraph(block[1], style="List Number")
        elif kind == "code":
            for line in block[1].split("\n"):
                run = document.add_paragraph().add_run(line)
                run.font.name = "Courier New"
        elif kind == "table":
            rows = block[1]
            table = document.add_table(rows=len(rows), cols=len(rows[0]))
            for r, row in enumerate(rows):
                for c, value in enumerate(row):
                    table.cell(r, c).text = value
        elif kind == "image":
            document.add_picture(str(image), width=Inches(0.2))
            doc_pr = document.paragraphs[-1]._p.xpath(".//wp:docPr")[0]
            doc_pr.set("descr", block[1])
        elif kind == "caption":
            document.add_paragraph(block[1], style="Caption")
    document.save(str(path))
    return path


def write_pptx(slides, path: Path, notes: dict[int, str] | None = None) -> Path:
    """slides: list of (title, [bullet, ...]) or (title, [bullets], table_rows)."""
    from pptx import Presentation
    from pptx.util import Inches

    presentation = Presentation()
    for index, slide_spec in enumerate(slides, start=1):
        title, bullets = slide_spec[0], slide_spec[1]
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        slide.shapes.title.text = title
        body = slide.placeholders[1].text_frame
        for i, bullet in enumerate(bullets):
            paragraph = body.paragraphs[0] if i == 0 else body.add_paragraph()
            paragraph.text = bullet
        if len(slide_spec) > 2:
            rows = slide_spec[2]
            shape = slide.shapes.add_table(len(rows), len(rows[0]), Inches(1), Inches(4),
                                           Inches(6), Inches(1))
            for r, row in enumerate(rows):
                for c, value in enumerate(row):
                    shape.table.cell(r, c).text = value
        if notes and index in notes:
            slide.notes_slide.notes_text_frame.text = notes[index]
    presentation.save(str(path))
    return path


# Slides covering the membrane and the light reactions — not the nucleus or the
# Calvin cycle.
BIOLOGY_SLIDES = [
    ("The Cell Membrane", ["Phospholipid bilayer", "Selectively permeable",
                           "Channel proteins carry ions"]),
    ("Light Reactions", ["Thylakoid membranes capture light energy",
                         "Produce ATP and NADPH", "Oxygen released from water"]),
]


def biology_spec_data(segment_headings: bool = True) -> dict:
    """A complete, valid assessment spec for a non-IoT subject."""
    return {
        "subject": "Biology_101",
        "module": "Biology_101",
        "units": [
            {"id": "B1", "title": "Cell Structure", "headings": ["Cell Structure"],
             "segments": [{"id": "S1", "headings": ["The Cell Membrane"] if segment_headings else []},
                          {"id": "S2", "headings": ["The Nucleus"] if segment_headings else []}]},
            {"id": "B2", "title": "Photosynthesis", "headings": ["Photosynthesis"]},
        ],
        "sources": {"excluded_heading_patterns": ["(?i)^references?$"]},
        "difficulty_levels": [{"id": "easy", "description": "recall"},
                              {"id": "hard", "description": "multi-step reasoning"}],
        "metadata_fields": {
            "pool": {"source": "pool"}, "unit": {"source": "blueprint"},
            "family": {"source": "blueprint", "id_template": "{pool_code}_{unit}_F{n:03}"},
            "version": {"source": "blueprint", "labels": ["primary"]},
            "difficulty": {"source": "blueprint"}},
        "question_pools": [{"tag": "quiz", "code": "QZ", "questions": 4,
                            "scope": {"per": "unit"}, "difficulty": {"easy": 2, "hard": 2}}],
    }
