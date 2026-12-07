# Capability tests

**Both models.** The table below is Nemotron Parse 2.0. The same suite on Nemotron 3.5 Parse
(`scripts/capability-test.sh "" nemotron-parse-3.5`, revision `b2df0e5f`, DFlash2 32 tokens) gave the same results
except: real whiteboard handwriting **0.981** (it added a space before "!"), spatial grounding mean IoU **0.697**
(min 0.542) with a **lower centre error, 2.6 px** (vs 4.1 px). 3.5 reports boxes in content-normalized coordinates,
which the service maps with 3.5's own post-processing.

Run on 2026-12-07 with `scripts/capability-test.sh`, through **Microsoft's `azure-ai-documentintelligence` 1.0.2 SDK**,
against the public endpoint (Tailscale Funnel → nginx → service), model `prebuilt-layout`, markdown output.
Nemotron Parse 2.0 at revision `4e021c03`, greedy decoding. A second run against the local endpoint gave identical
results.

Each test isolates one capability with a document whose ground truth is known. Most pages are generated (US Letter at
150 dpi, DejaVu Sans). The handwriting tests also use real samples: Microsoft's Azure demo files and a
handwriting-style font. Page images, overlays (green = ground truth, red = paragraphs, blue = tables, purple =
figures) and the full `analyzeResult` JSON for every test are written to `results/capabilities/<run>/`.

| # | Capability | Document | Metric | Result |
|---|---|---|---|---|
| 1 | OCR | 3 printed paragraphs (~90 words) | character / word accuracy (edit distance) | **1.000 / 1.000** |
| 2 | Layout detection | page header, title, 2 section headings, body, footnote, page footer | element matched to the right Azure role | **7/7** |
| 3 | Table extraction | 5×4 ruled table, bold header, caption above | shape, cell exact match, header, caption | **5×4, 20/20 cells**, 4 header cells, caption attached |
| 4 | Chart understanding | matplotlib bar chart (5 months, labelled values) + caption | detected as chart; labels and values recovered | **chart**, **5/5 labels, 5/5 values**, caption attached |
| 5a | Handwriting (synthetic) | note in the Caveat handwriting font (2 sentences) | character / word accuracy | **1.000 / 1.000** |
| 5b | Handwriting (real) | Azure's `handwritten_text.jpg`: a whiteboard photographed at an angle | character accuracy | **1.000** ("You must be the change / you want to see in the world!") |
| 6 | Spatial grounding | 6 text blocks at known positions and sizes | IoU with the true text box; centre error | **6/6 IoU ≥ 0.5**, mean IoU 0.725 (min 0.601), **mean centre error 4.1 px** |
| 7 | Reading order | two columns; steps 1-3 left, 4-6 right, offset so top-to-bottom sorting gives 1,4,2,5,3,6 | order of steps in `paragraphs` | **1,2,3,4,5,6** (Kendall τ = 1.0) |

Each page took about 2 s end to end, including SDK polling.

## Notes per capability

- **OCR:** perfect on clean printed text. This is the easy case: one font, no noise. Scanned, skewed or low-resolution
  pages will score lower.
- **Layout:** every role mapped correctly, including the footnote (below a rule) and the page header and footer.
  Nemotron Parse has no separate page-number class, so a footer like "Page 3 of 12" is reported as `pageFooter`.
- **Tables:** the model writes tables as LaTeX. NVIDIA's post-processing converts that to HTML, and the service turns
  the HTML into Azure cells (`rowIndex`, `columnIndex`, row/column spans, `kind: columnHeader`). Cells have no
  individual polygons; the table has one.
- **Charts and chart-to-table:** the chart was classed as `Chart` (`figures[].elementType = "chart"`), and the model
  wrote its data as a table: `| Month | Users (thousands) |`, then `Jan 42`, `Feb 55`, … `May 73`. The service exposes
  that as structured `figures[].chartTable` (6×2 here). This happened with the default prompt, and
  `features=ocrHighResolution` (text inside figures) gave the same result. Azure itself has no chart-to-table; this
  is an extra field.
- **Handwriting:** both samples were read perfectly, including the line break on the whiteboard. The model has no
  handwriting class, so `styles[].isHandwritten` (Azure's flag) can't be produced. The text is read, but it isn't
  marked as handwritten.
  - Azure's `printed_handwritten.pdf`, page 1, turned out to be a decorative *printed* poster ("Table of Contents …
    Frog Life Cycle….. page 2"). Everything legible was read correctly. The tiny, illegible credit line in the
    corner came back as "Connectly three copies", a misread of micro-text.
- **Spatial grounding:** box centres are accurate to a few pixels. IoU is around 0.7 rather than near 1 because the
  model's boxes include a few pixels of padding around the glyphs (e.g. truth `110,128-562,158`, predicted
  `109,120-571,169`). Coordinates come back in page units: pixels for images, inches for PDFs.
- **Reading order:** column-aware. The left column is read fully before the right, though the layout was built so
  that sorting by vertical position would interleave them.

## Limits of these tests

- Single runs on one document per capability, mostly synthetic and clean. They show each capability works through
  this API, not how it does on your documents. Rerun on a sample of real documents before relying on a number.
- Not covered: multi-language text (the model card lists CJK, Indic and others), formulas, very dense pages, long
  multi-page PDFs, or rotated scans.

Rerun: `scripts/capability-test.sh` (local) or `scripts/capability-test.sh https://<node>.<tailnet>.ts.net:8443`.
