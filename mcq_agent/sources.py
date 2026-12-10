"""
Module: sources.py
Source ingestion: adapters for every supported input, producing one common model.

    Reading Material (.md or .docx)  ──┐
                                       ├──▶ SourceBundle (common source model)
    optional PPT (.pptx)             ──┘

Supported combinations: RM only (.md or .docx) and RM + PPT (.md/.docx + .pptx).
A PPT is never required. Downstream code only sees SourceSection objects and
never needs to know which format they came from.

Each heading (Reading Material) or slide (PPT) starts one section, whose
content runs to the next heading / slide. Section ids are stable for the same
file content: ``rm:section-N`` in document order, ``ppt:slide-N`` by slide number.
Every section keeps its provenance: file, locator, heading path.

Adapters extract only what is present — no content is inferred or generated.
Images become figure placeholders (alt text / caption when the file has one),
so later stages never write questions about pictures they cannot see.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, computed_field

SourceType = Literal["reading_material", "ppt"]
SourceMode = Literal["rm_only", "rm_with_ppt"]


# ---------------------------------------------------------------------------
# Common source model
# ---------------------------------------------------------------------------


class SourceTable(BaseModel):
    rows: list[list[str]]
    caption: str | None = None


class SourceFigure(BaseModel):
    """Placeholder for an image: only its alt text / caption, never its content."""
    alt_text: str | None = None
    caption: str | None = None


class SourceSection(BaseModel):
    id: str                       # rm:section-12 | ppt:slide-7
    source_type: SourceType
    file: str
    locator: str                  # "lines 40-58" | "body elements 12-30" | "slide 7"
    heading_path: list[str]       # titles from the top-level heading down to this one
    level: int                    # heading level (0 = text before the first heading)
    title: str
    text: str = ""                # prose and list items, one block per line
    code: list[str] = []
    tables: list[SourceTable] = []
    figures: list[SourceFigure] = []
    notes: str | None = None      # PPT speaker notes (only when configured)
    order: int

    @computed_field
    @property
    def word_count(self) -> int:
        words = " ".join([self.text, *self.code,
                          *(" ".join(c for row in t.rows for c in row) for t in self.tables)])
        return len(words.split())

    @property
    def has_content(self) -> bool:
        return bool(self.text.strip() or self.code or self.tables)

    def render(self, include_notes: bool = False) -> str:
        """Plain-text rendering with the section id as a provenance marker."""
        heading = " > ".join(self.heading_path) or "(untitled)"
        parts = [f"[{self.id}] {heading}"]
        if self.text:
            parts.append(self.text)
        for block in self.code:
            parts.append(f"```\n{block}\n```")
        for table in self.tables:
            rows = [" | ".join(row) for row in table.rows]
            if table.caption:
                rows.insert(0, f"Table: {table.caption}")
            parts.append("\n".join(rows))
        for figure in self.figures:
            label = figure.caption or figure.alt_text
            parts.append(f"[Figure{': ' + label if label else ''} — image not available]")
        if include_notes and self.notes:
            parts.append(f"Speaker notes: {self.notes}")
        return "\n".join(parts)


class SourceDocument(BaseModel):
    file: str
    source_type: SourceType
    format: Literal["md", "docx", "pptx"]
    sha256: str
    sections: list[SourceSection]


class SourceBundle(BaseModel):
    """Reading Material (required) + optional PPT, as the common source model."""
    reading_material: SourceDocument
    ppt: SourceDocument | None = None

    @computed_field
    @property
    def source_mode(self) -> SourceMode:
        return "rm_with_ppt" if self.ppt is not None else "rm_only"

    @computed_field
    @property
    def ppt_supplied(self) -> bool:
        return self.ppt is not None

    @property
    def sections(self) -> list[SourceSection]:
        return self.reading_material.sections + (self.ppt.sections if self.ppt else [])

    def section(self, section_id: str) -> SourceSection:
        for section in self.sections:
            if section.id == section_id:
                return section
        raise KeyError(section_id)


# ---------------------------------------------------------------------------
# Building sections (shared by the Reading Material adapters)
# ---------------------------------------------------------------------------


class _SectionBuilder:
    """Accumulates blocks into sections, one per heading, in document order."""

    def __init__(self, file: str, source_type: SourceType, prefix: str, unit: str) -> None:
        self.file, self.source_type, self.prefix, self.unit = file, source_type, prefix, unit
        self.sections: list[SourceSection] = []
        self._path: list[tuple[int, str]] = []        # (level, title) stack
        self._current: dict | None = None
        self._start(level=0, title="", position=1)     # preamble before any heading

    def _start(self, level: int, title: str, position: int) -> None:
        self._flush()
        if level > 0:
            while self._path and self._path[-1][0] >= level:
                self._path.pop()
            self._path.append((level, title))
        self._current = {"level": level, "title": title, "start": position, "end": position,
                         "path": [t for _l, t in self._path], "text": [], "code": [],
                         "tables": [], "figures": []}

    def heading(self, level: int, title: str, position: int) -> None:
        self._start(level, title.strip(), position)

    def text(self, line: str, position: int) -> None:
        if line.strip():
            self._current["text"].append(line.rstrip())
            self._current["end"] = position

    def code(self, block: str, position: int) -> None:
        if block.strip():
            self._current["code"].append(block.rstrip("\n"))
            self._current["end"] = position

    def table(self, rows: list[list[str]], position: int) -> None:
        if rows:
            self._current["tables"].append(SourceTable(rows=rows))
            self._current["end"] = position

    def figure(self, alt_text: str | None, position: int) -> None:
        self._current["figures"].append(SourceFigure(alt_text=alt_text or None))
        self._current["end"] = position

    def caption(self, text: str, position: int) -> None:
        """Attach a caption to the latest uncaptioned table/figure, else keep it as text."""
        for item in reversed(self._current["figures"] + self._current["tables"]):
            if item.caption is None:
                item.caption = text.strip()
                return
        self.text(text, position)

    def _flush(self) -> None:
        current = self._current
        if current is None:
            return
        empty = not (current["text"] or current["code"] or current["tables"] or current["figures"])
        if current["level"] == 0 and empty:
            return                                     # no preamble
        self.sections.append(SourceSection(
            id=f"{self.prefix}-{len(self.sections) + 1}",
            source_type=self.source_type, file=self.file,
            locator=f"{self.unit} {current['start']}-{current['end']}",
            heading_path=current["path"], level=current["level"], title=current["title"],
            text="\n".join(current["text"]), code=current["code"],
            tables=current["tables"], figures=current["figures"],
            order=len(self.sections) + 1,
        ))

    def finish(self) -> list[SourceSection]:
        self._flush()
        self._current = None
        return self.sections


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Markdown adapter
# ---------------------------------------------------------------------------


def _md_inline(token) -> tuple[str, list[str]]:
    """Plain text of an inline token (formatting markers dropped) + image alt texts."""
    out: list[str] = []
    images: list[str] = []
    for child in token.children or []:
        if child.type in ("text", "code_inline"):
            out.append(child.content)
        elif child.type == "softbreak":
            out.append(" ")
        elif child.type == "hardbreak":
            out.append("\n")
        elif child.type == "image":
            images.append("".join(c.content for c in (child.children or [])) or "")
    return "".join(out).strip(), images


def load_markdown(path: Path) -> SourceDocument:
    """Reading Material from Markdown (headings, lists, tables, code, images)."""
    from markdown_it import MarkdownIt

    text = path.read_text(encoding="utf-8")
    tokens = MarkdownIt("commonmark").enable("table").parse(text)
    builder = _SectionBuilder(str(path), "reading_material", "rm:section", "lines")
    lists: list[list] = []                             # stack of [ordered, counter]
    row: list[str] | None = None
    rows: list[list[str]] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        line = (token.map[0] + 1) if token.map else builder._current["end"]
        if token.type == "heading_open":
            title, _images = _md_inline(tokens[i + 1])
            builder.heading(int(token.tag[1]), title, line)
            i += 3
            continue
        if token.type in ("bullet_list_open", "ordered_list_open"):
            start = int(token.attrGet("start") or 1)
            lists.append([token.type == "ordered_list_open", start - 1])
        elif token.type in ("bullet_list_close", "ordered_list_close"):
            lists.pop()
        elif token.type == "list_item_open" and lists:
            lists[-1][1] += 1
        elif token.type == "inline" and row is None:
            content, images = _md_inline(token)
            for alt in images:
                builder.figure(alt, line)
            if content:
                if lists:
                    ordered, counter = lists[-1]
                    marker = f"{counter}." if ordered else "-"
                    content = f"{'  ' * (len(lists) - 1)}{marker} {content}"
                builder.text(content, line)
        elif token.type in ("fence", "code_block"):
            builder.code(token.content, line)
        elif token.type == "table_open":
            rows = []
        elif token.type == "tr_open":
            row = []
        elif token.type == "inline" and row is not None:
            row.append(_md_inline(token)[0])
        elif token.type == "tr_close":
            rows.append(row)
            row = None
        elif token.type == "table_close":
            builder.table(rows, line)
        i += 1
    return SourceDocument(file=str(path), source_type="reading_material", format="md",
                          sha256=_sha256(path), sections=builder.finish())


# ---------------------------------------------------------------------------
# DOCX adapter
# ---------------------------------------------------------------------------

_CODE_STYLES = re.compile(r"code|preformatted|macro text|source", re.IGNORECASE)
_MONOSPACE = {"courier new", "courier", "consolas", "menlo", "monaco", "lucida console",
              "source code pro", "cascadia code", "cascadia mono", "fira code", "dejavu sans mono"}
_HEADING_STYLE = re.compile(r"^heading\s*(\d)$", re.IGNORECASE)


def _docx_is_code(paragraph) -> bool:
    if _CODE_STYLES.search(paragraph.style.name or ""):
        return True
    runs = [r for r in paragraph.runs if r.text.strip()]
    return bool(runs) and all((r.font.name or "").lower() in _MONOSPACE for r in runs)


def _docx_images(paragraph) -> list[str | None]:
    alts = []
    for doc_pr in paragraph._p.xpath(".//wp:docPr"):
        alts.append(doc_pr.get("descr") or doc_pr.get("title") or None)
    return alts


def load_docx(path: Path) -> SourceDocument:
    """Reading Material from Word (.docx): headings, lists, tables, code, figures, captions."""
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = docx.Document(str(path))
    builder = _SectionBuilder(str(path), "reading_material", "rm:section", "body elements")
    code_lines: list[str] = []
    numbered = 0

    def flush_code(position: int) -> None:
        if code_lines:
            builder.code("\n".join(code_lines), position)
            code_lines.clear()

    for position, element in enumerate(document.element.body.iterchildren(), start=1):
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "tbl":
            flush_code(position)
            table = Table(element, document)
            builder.table([[cell.text.strip() for cell in row.cells] for row in table.rows],
                          position)
            continue
        if tag != "p":
            continue
        paragraph = Paragraph(element, document)
        style = paragraph.style.name or ""
        for alt in _docx_images(paragraph):
            flush_code(position)
            builder.figure(alt, position)
        if _docx_is_code(paragraph) and paragraph.text.strip():
            code_lines.append(paragraph.text)
            continue
        flush_code(position)
        text = paragraph.text.strip()
        if not text:
            continue
        heading = _HEADING_STYLE.match(style)
        if heading or style.lower() == "title":
            builder.heading(int(heading.group(1)) if heading else 1, text, position)
            numbered = 0
        elif style.lower() == "caption":
            builder.caption(text, position)
        elif style.lower().startswith("list number"):
            numbered += 1
            builder.text(f"{_list_indent(style)}{numbered}. {text}", position)
        elif style.lower().startswith("list bullet") or paragraph._p.pPr is not None \
                and paragraph._p.pPr.numPr is not None:
            builder.text(f"{_list_indent(style)}- {text}", position)
        else:
            numbered = 0
            builder.text(text, position)
    flush_code(position + 1 if document.element.body is not None else 0)
    return SourceDocument(file=str(path), source_type="reading_material", format="docx",
                          sha256=_sha256(path), sections=builder.finish())


def _list_indent(style: str) -> str:
    depth = re.search(r"(\d)\s*$", style)
    return "  " * (int(depth.group(1)) - 1) if depth else ""


# ---------------------------------------------------------------------------
# PPTX adapter
# ---------------------------------------------------------------------------


def _pptx_shapes(shapes):
    """Shapes in reading order, descending into groups."""
    for shape in shapes:
        if shape.shape_type is not None and getattr(shape, "shapes", None) is not None \
                and shape.shape_type == 6:                     # MSO_SHAPE_TYPE.GROUP
            yield from _pptx_shapes(shape.shapes)
        else:
            yield shape


def load_pptx(path: Path, include_notes: bool = False) -> SourceDocument:
    """PPT slides: one section per slide (title, body, tables, figures, optional notes)."""
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    presentation = Presentation(str(path))
    sections: list[SourceSection] = []
    for number, slide in enumerate(presentation.slides, start=1):
        title_shape = slide.shapes.title
        title = title_shape.text_frame.text.strip() if title_shape is not None \
            and title_shape.has_text_frame else ""
        lines: list[str] = []
        tables: list[SourceTable] = []
        figures: list[SourceFigure] = []
        for shape in _pptx_shapes(slide.shapes):
            if title_shape is not None and shape.shape_id == title_shape.shape_id:
                continue
            if shape.has_text_frame:
                for paragraph in shape.text_frame.paragraphs:
                    text = "".join(run.text for run in paragraph.runs).strip()
                    if text:
                        lines.append(f"{'  ' * paragraph.level}- {text}")
            if getattr(shape, "has_table", False) and shape.has_table:
                tables.append(SourceTable(rows=[[cell.text.strip() for cell in row.cells]
                                                for row in shape.table.rows]))
            if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                c_nv_pr = shape._element.xpath(".//p:cNvPr")
                alt = (c_nv_pr[0].get("descr") or None) if c_nv_pr else None
                figures.append(SourceFigure(alt_text=alt))
        if not title and lines:
            title = lines.pop(0).lstrip("- ").strip()
        notes = None
        if include_notes and slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip() or None
        sections.append(SourceSection(
            id=f"ppt:slide-{number}", source_type="ppt", file=str(path),
            locator=f"slide {number}", heading_path=[title] if title else [], level=1,
            title=title, text="\n".join(lines), tables=tables, figures=figures,
            notes=notes, order=number,
        ))
    return SourceDocument(file=str(path), source_type="ppt", format="pptx",
                          sha256=_sha256(path), sections=sections)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

_RM_LOADERS = {".md": load_markdown, ".markdown": load_markdown, ".docx": load_docx}


def load_bundle(reading_material: Path, ppt: Path | None = None,
                include_speaker_notes: bool = False) -> SourceBundle:
    """
    Load Reading Material (.md or .docx, required) and an optional PPT (.pptx).

    The PPT is optional in every case; without it the bundle is ``rm_only``.
    """
    if not reading_material.exists():
        raise FileNotFoundError(f"Reading Material not found: {reading_material}")
    loader = _RM_LOADERS.get(reading_material.suffix.lower())
    if loader is None:
        raise ValueError(f"Unsupported Reading Material format '{reading_material.suffix}' "
                         f"(supported: {sorted(_RM_LOADERS)})")
    rm = loader(reading_material)
    deck = None
    if ppt is not None:
        if not ppt.exists():
            raise FileNotFoundError(f"PPT not found: {ppt}")
        if ppt.suffix.lower() != ".pptx":
            raise ValueError(f"Unsupported PPT format '{ppt.suffix}' (supported: .pptx)")
        deck = load_pptx(ppt, include_notes=include_speaker_notes)
    return SourceBundle(reading_material=rm, ppt=deck)
