"""Build an Azure AI Document Intelligence v4.0 (2024-11-30) `analyzeResult` from Nemotron Parse elements.

Mirrors prebuilt-layout's shape: content (markdown or text), pages, paragraphs (with roles), tables (cells),
figures, sections, styles, with boundingRegions polygons (TL, TR, BR, BL) and spans into `content`.
Known differences from Azure, because Nemotron Parse reports element-level boxes only:
- pages[].words is empty, and pages[].lines has one entry per element (element polygon), not per visual line.
- table cells carry no per-cell polygons; the table's polygon is on the table.
- styles is empty: the model has no handwriting class, so isHandwritten can't be reported.
Extra (non-Azure) fields: figures[].elementType = "chart" | "picture", and for charts figures[].chartTable
({rowCount, columnCount, cells}) with the data the model read off the chart (chart-to-table).
"""
from bs4 import BeautifulSoup

from .documents import Page
from .nemotron import Element, markdown_text, plain_text

ROLES = {"Title": "title", "Section-header": "sectionHeading", "Page-header": "pageHeader",
         "Page-footer": "pageFooter", "Footnote": "footnote", "Formula": "formulaBlock"}
FIGURES = {"Picture": "picture", "Chart": "chart"}


def _polygon(page: Page, box) -> list[float]:
    x1, y1, x2, y2 = box
    nd = 4 if page.unit == "inch" else 1
    return [round(v, nd) for v in (x1, y1, x2, y1, x2, y2, x1, y2)]


def _region(page: Page, box) -> list[dict]:
    return [{"pageNumber": page.number, "polygon": _polygon(page, box)}]


def _table_grid(html: str) -> tuple[int, int, list[dict]]:
    """HTML table -> (rowCount, columnCount, cells) honouring rowspan/colspan."""
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table")
    if table is None:
        return 0, 0, []
    occupied: set[tuple[int, int]] = set()
    cells, ncols = [], 0
    rows = table.find_all("tr")
    for r, tr in enumerate(rows):
        c = 0
        for td in tr.find_all(["td", "th"], recursive=False):
            while (r, c) in occupied:
                c += 1
            rs, cs = int(td.get("rowspan", 1) or 1), int(td.get("colspan", 1) or 1)
            for dr in range(rs):
                for dc in range(cs):
                    occupied.add((r + dr, c + dc))
            cell = {"rowIndex": r, "columnIndex": c, "content": td.get_text(" ", strip=True)}
            if td.name == "th" or td.find_parent("thead") is not None:
                cell["kind"] = "columnHeader"
            if rs > 1:
                cell["rowSpan"] = rs
            if cs > 1:
                cell["columnSpan"] = cs
            cells.append(cell)
            c += cs
            ncols = max(ncols, c)
    return len(rows), ncols, cells


class _Content:
    """Accumulates `content` and hands out Azure spans (offsets in Unicode code points)."""

    def __init__(self):
        self.parts: list[str] = []
        self.length = 0

    def add(self, text: str) -> dict:
        if self.parts:
            self.parts.append("\n\n")
            self.length += 2
        span = {"offset": self.length, "length": len(text)}
        self.parts.append(text)
        self.length += len(text)
        return span

    def text(self) -> str:
        return "".join(self.parts)


def build_analyze_result(pages: list[tuple[Page, list[Element]]], model_id: str, api_version: str,
                         content_format: str, layout: bool = True) -> dict:
    """layout=True: prebuilt-layout semantics (roles, tables, figures); False: prebuilt-read (text only)."""
    markdown = content_format == "markdown" and layout
    content = _Content()
    out_pages, paragraphs, tables, figures = [], [], [], []

    for page_index, (page, elements) in enumerate(pages):
        if page_index and markdown:
            content.add("<!-- PageBreak -->")
        page_start = content.length + (2 if content.parts else 0)
        lines = []
        order: list[tuple[str, dict]] = []  # ("caption" | "container", obj) in reading order, for captions
        for el in elements:
            plain = plain_text(el)
            if el.cls == "Table" and not layout:  # read model: table text, not HTML
                plain = "\n".join(c["content"] for c in _table_grid(plain)[2])
            if layout and el.cls == "Table":
                html = plain  # plain_text returns the HTML table for tables
                rows, cols, cells = _table_grid(html)
                span = content.add(html if markdown else "\n".join(c["content"] for c in cells))
                table = {"rowCount": rows, "columnCount": cols, "cells": cells,
                         "boundingRegions": _region(page, el.box), "spans": [span]}
                _cell_spans(table, content.parts[-1], span["offset"])
                tables.append(table)
                order.append(("container", table))
                continue
            if layout and el.cls in FIGURES:
                inner = markdown_text(el) if markdown else plain
                block = f"<figure>\n{inner}\n</figure>" if markdown else inner
                fig = {"id": f"{page.number}.{sum(1 for f in figures if f['boundingRegions'][0]['pageNumber'] == page.number) + 1}",
                       "boundingRegions": _region(page, el.box), "spans": [content.add(block)],
                       "elements": [], "elementType": FIGURES[el.cls]}
                if el.cls == "Chart" and (chart := _markdown_table_grid(markdown_text(el))):
                    fig["chartTable"] = chart  # chart-to-table: the data the model read off the chart
                figures.append(fig)
                order.append(("container", fig))
                continue
            # Paragraph-like element (including text the read model reports for tables and figures).
            role = ROLES.get(el.cls) if layout else None
            if markdown:
                md = markdown_text(el)
                block = {"title": f"# {md.lstrip('# ')}", "sectionHeading": f"## {md.lstrip('# ')}",
                         "pageHeader": f'<!-- PageHeader="{plain}" -->',
                         "pageFooter": f'<!-- PageFooter="{plain}" -->'}.get(role, md)
            else:
                block = plain
            if not block:
                continue
            span = content.add(block)
            para = {"spans": [span], "boundingRegions": _region(page, el.box), "content": plain}
            if role:
                para["role"] = role
            paragraphs.append(para)
            lines.append({"content": plain.replace("\n", " "), "polygon": _polygon(page, el.box), "spans": [span]})
            if layout and el.cls == "Caption":
                order.append(("caption", {"content": plain, "boundingRegions": para["boundingRegions"],
                                          "spans": [span], "elements": [f"/paragraphs/{len(paragraphs) - 1}"]}))
            else:
                order.append(("other", para))
        _attach_captions(order)
        out_pages.append({
            "pageNumber": page.number, "angle": 0.0, "width": page.width, "height": page.height, "unit": page.unit,
            "words": [], "lines": lines,
            "spans": [{"offset": page_start, "length": max(0, content.length - page_start)}],
        })

    result = {
        "apiVersion": api_version, "modelId": model_id, "stringIndexType": "unicodeCodePoint",
        "content": content.text(), "contentFormat": "markdown" if markdown else "text",
        "pages": out_pages, "paragraphs": paragraphs, "styles": [],
    }
    if layout:
        result.update(tables=tables, figures=figures,
                      sections=[{"spans": [{"offset": 0, "length": content.length}],
                                 "elements": [f"/paragraphs/{i}" for i in range(len(paragraphs))]}] if paragraphs else [])
    return result


def _cell_spans(table: dict, block: str, block_offset: int) -> None:
    """Point each cell's span at its text inside the table's content block (first match after the previous cell)."""
    cursor = 0
    for cell in table["cells"]:
        text = cell["content"]
        if not text:
            cell["spans"] = []
            continue
        i = block.find(text, cursor)
        if i < 0:
            cell["spans"] = []
            continue
        cell["spans"] = [{"offset": block_offset + i, "length": len(text)}]
        cursor = i + len(text)


def _attach_captions(order: list[tuple[str, dict]]) -> None:
    """Give each table/figure the caption right before or right after it (tables are usually captioned above)."""
    used: set[int] = set()
    for i, (kind, obj) in enumerate(order):
        if kind != "container":
            continue
        for j in (i - 1, i + 1):
            if 0 <= j < len(order) and order[j][0] == "caption" and j not in used:
                obj["caption"] = order[j][1]
                used.add(j)
                break


def _markdown_table_grid(md: str) -> dict | None:
    """First markdown pipe table in md -> {rowCount, columnCount, cells}; None if there isn't one."""
    rows = []
    for line in md.splitlines():
        line = line.strip()
        if not (line.startswith("|") and line.endswith("|")):
            if rows:
                break
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if all(set(c) <= set("-: ") and c for c in cells):  # header separator row
            continue
        rows.append(cells)
    if len(rows) < 2:
        return None
    cells = [{"rowIndex": r, "columnIndex": c, "content": v, **({"kind": "columnHeader"} if r == 0 else {})}
             for r, row in enumerate(rows) for c, v in enumerate(row)]
    return {"rowCount": len(rows), "columnCount": max(len(r) for r in rows), "cells": cells}
