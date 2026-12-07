"""Isolated capability tests for the Nemotron Parse document-intelligence service, via the official Azure SDK.

Every test generates (or downloads, pinned) a document with known ground truth, analyzes it with
azure-ai-documentintelligence against this service, and scores one capability:
  OCR, layout roles, tables, charts (incl. chart-to-table), handwriting, spatial grounding, reading order.
Running through Microsoft's SDK also proves the API is Azure Document Intelligence-compatible.
Usage: DOCPARSE_KEY=... python tests/capability_test.py --endpoint URL --fixtures DIR --out DIR
"""
import argparse
import io
import json
import os
import re
import time
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from azure.ai.documentintelligence import DocumentIntelligenceClient  # noqa: E402
from azure.ai.documentintelligence.models import AnalyzeDocumentRequest, DocumentAnalysisFeature  # noqa: E402
from azure.core.credentials import AzureKeyCredential  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

PAGE = (1275, 1650)  # US Letter at 150 dpi
DEJAVU = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
DEJAVU_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def font(size, bold=False, path=None):
    return ImageFont.truetype(path or (DEJAVU_BOLD if bold else DEJAVU), size)


def lev(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def norm(s: str) -> str:
    s = re.sub(r"<[^>]+>|[*_#`]", " ", s)  # drop markup
    return re.sub(r"\s+", " ", s).strip()


def char_acc(pred: str, gt: str, case=True) -> float:
    p, g = norm(pred), norm(gt)
    if not case:
        p, g = p.lower(), g.lower()
    return max(0.0, 1 - lev(p, g) / max(1, len(g)))


def word_acc(pred: str, gt: str) -> float:
    pw, gw = norm(pred).lower().split(), norm(gt).lower().split()
    return max(0.0, 1 - lev(pw, gw) / max(1, len(gw)))


def iou(a, b) -> float:
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union else 0.0


def box(polygon):  # Azure polygon (TL, TR, BR, BL) -> x1, y1, x2, y2
    xs, ys = polygon[0::2], polygon[1::2]
    return min(xs), min(ys), max(xs), max(ys)


def png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def blank():
    img = Image.new("RGB", PAGE, "white")
    return img, ImageDraw.Draw(img)


def write_block(d, xy, text, f, width_px, gap=8):
    """Word-wrap text into width_px starting at xy; returns its bounding box."""
    x, y = xy
    words, line, lines = text.split(), "", []
    for w in words:
        trial = (line + " " + w).strip()
        if d.textlength(trial, font=f) > width_px and line:
            lines.append(line)
            line = w
        else:
            line = trial
    lines.append(line)
    x1 = y1 = 10**9
    x2 = y2 = 0
    for ln in lines:
        b = d.textbbox((x, y), ln, font=f)
        d.text((x, y), ln, font=f, fill="black")
        x1, y1, x2, y2 = min(x1, b[0]), min(y1, b[1]), max(x2, b[2]), max(y2, b[3])
        y = b[3] + gap
    return (x1, y1, x2, y2)


class Runner:
    def __init__(self, endpoint, key, out: Path, model="prebuilt-layout"):
        self.client = DocumentIntelligenceClient(endpoint, AzureKeyCredential(key))
        self.out = out
        self.model = model

    def analyze(self, data: bytes, fmt="markdown", features=None):
        t = time.time()
        poller = self.client.begin_analyze_document(self.model, AnalyzeDocumentRequest(bytes_source=data),
                                                    output_content_format=fmt, features=features or None,
                                                    polling_interval=1)
        result = poller.result()
        return result, time.time() - t

    def save(self, name, img: Image.Image, result=None, gt_boxes=None):
        img.save(self.out / f"{name}.png")
        if result is not None:
            ov = img.copy()
            d = ImageDraw.Draw(ov)
            for b in gt_boxes or []:
                d.rectangle(b, outline=(0, 170, 0), width=3)
            for p in result.paragraphs or []:
                d.rectangle(box(p.bounding_regions[0].polygon), outline=(220, 0, 0), width=2)
            for t in result.tables or []:
                d.rectangle(box(t.bounding_regions[0].polygon), outline=(0, 90, 220), width=3)
            for f in result.figures or []:
                d.rectangle(box(f.bounding_regions[0].polygon), outline=(200, 0, 200), width=3)
            ov.save(self.out / f"{name}.overlay.png")
        if result is not None:
            (self.out / f"{name}.result.json").write_text(json.dumps(result.as_dict(), indent=1))


# ---------------------------------------------------------------- tests

OCR_GT = [
    "The harbour authority approved the new berth schedule on Tuesday, allowing container vessels to "
    "dock overnight for the first time since the terminal opened in 1998.",
    "Operators expect the change to cut average waiting times from fourteen hours to under six, although "
    "unions have asked for additional night-shift safety staff before the trial begins.",
    "A review of the first ninety days will be published in March, including noise measurements taken at "
    "three residential streets near the quay.",
]


def test_ocr(r: Runner):
    img, d = blank()
    y = 150
    for para in OCR_GT:
        b = write_block(d, (110, y), para, font(28), 1050)
        y = b[3] + 50
    res, secs = r.analyze(png(img))
    r.save("1_ocr", img, res)
    pred = " ".join(p.content for p in res.paragraphs or [])
    gt = " ".join(OCR_GT)
    return {"char_accuracy": round(char_acc(pred, gt), 4), "char_accuracy_ignore_case": round(char_acc(pred, gt, False), 4),
            "word_accuracy": round(word_acc(pred, gt), 4), "seconds": round(secs, 1), "sample": pred[:160]}


def test_layout(r: Runner):
    img, d = blank()
    expected = []
    d.text((110, 50), "Contoso Ltd - Internal report", font=font(20), fill="gray"); expected.append(("Contoso Ltd - Internal report", "pageHeader"))
    d.text((110, 130), "Quarterly Facilities Review", font=font(50, True), fill="black"); expected.append(("Quarterly Facilities Review", "title"))
    d.text((110, 240), "1. Overview", font=font(34, True), fill="black"); expected.append(("1. Overview", "sectionHeading"))
    b = write_block(d, (110, 300), "Energy use across the three sites fell by eight percent, mainly because the "
                    "heating system in building B was replaced in July.1", font(26), 1050)
    expected.append(("Energy use across the three sites fell by eight percent", None))
    d.text((110, b[3] + 60), "2. Findings", font=font(34, True), fill="black"); expected.append(("2. Findings", "sectionHeading"))
    write_block(d, (110, b[3] + 120), "Two lifts remain out of service and are scheduled for repair before the end of "
                "the financial year.", font(26), 1050)
    d.line((110, 1440, 500, 1440), fill="black", width=2)
    d.text((110, 1455), "1 Figures are unaudited and exclude the warehouse.", font=font(20), fill="black")
    expected.append(("Figures are unaudited and exclude the warehouse", "footnote"))
    d.text((560, 1580), "Page 3 of 12", font=font(20), fill="gray"); expected.append(("Page 3 of 12", "pageFooter"))
    res, secs = r.analyze(png(img))
    r.save("2_layout", img, res)
    got, details = 0, []
    for text, role in expected:
        best = max(res.paragraphs or [], key=lambda p: char_acc(p.content[:len(text) + 5], text, False), default=None)
        prole = best.get("role") if best is not None else None
        ok = prole == role
        got += ok
        details.append({"text": text, "expected": role or "(body)", "got": prole or "(body)", "ok": ok})
    return {"roles_correct": f"{got}/{len(expected)}", "role_accuracy": round(got / len(expected), 3),
            "details": details, "seconds": round(secs, 1)}


TABLE_GT = [["Region", "Q1", "Q2", "Q3"], ["North", "120", "135", "150"], ["South", "98", "102", "110"],
            ["East", "143", "139", "160"], ["West", "87", "95", "101"]]


def test_table(r: Runner):
    img, d = blank()
    d.text((110, 160), "Table 1: Regional sales (USD thousands)", font=font(26, True), fill="black")
    x0, y0, cw, rh = 110, 220, 260, 60
    for i, row in enumerate(TABLE_GT):
        for j, cell in enumerate(row):
            x, y = x0 + j * cw, y0 + i * rh
            d.rectangle((x, y, x + cw, y + rh), outline="black", width=2)
            d.text((x + 16, y + 16), cell, font=font(26, bold=(i == 0)), fill="black")
    d.text((110, y0 + 5 * rh + 40), "Totals exclude online sales.", font=font(24), fill="black")
    res, secs = r.analyze(png(img))
    r.save("3_table", img, res)
    if not res.tables:
        return {"tables_found": 0, "seconds": round(secs, 1)}
    t = res.tables[0]
    grid = {(c.row_index, c.column_index): c.content for c in t.cells}
    correct = sum(grid.get((i, j), "").strip() == v for i, row in enumerate(TABLE_GT) for j, v in enumerate(row))
    header = [c for c in t.cells if c.get("kind") == "columnHeader"]
    return {"tables_found": len(res.tables), "rows_cols": f"{t.row_count}x{t.column_count} (expected 5x4)",
            "cell_accuracy": round(correct / 20, 3), "header_cells_marked": len(header),
            "caption": (t.get("caption") or {}).get("content"), "seconds": round(secs, 1)}


CHART_GT = {"Jan": 42, "Feb": 55, "Mar": 61, "Apr": 58, "May": 73}


def chart_page():
    fig, ax = plt.subplots(figsize=(8, 5), dpi=120)
    bars = ax.bar(list(CHART_GT), list(CHART_GT.values()), color="#4472c4")
    ax.bar_label(bars, fontsize=13)
    ax.set_title("Monthly active users (thousands)", fontsize=15)
    ax.set_xlabel("Month")
    ax.set_ylabel("Users (thousands)")
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight")
    plt.close(fig)
    chart = Image.open(io.BytesIO(buf.getvalue())).convert("RGB")
    img, d = blank()
    d.text((110, 120), "Product usage update", font=font(46, True), fill="black")
    write_block(d, (110, 210), "Usage grew steadily in the first five months of the year, as shown below.", font(26), 1050)
    img.paste(chart, (110, 320))
    write_block(d, (110, 320 + chart.height + 30), "Figure 1: Monthly active users, January to May.", font(24), 1050)
    return img


def test_chart(r: Runner):
    img = chart_page()
    out = {}
    for label, features in [("default", None), ("text_in_figures", [DocumentAnalysisFeature.OCR_HIGH_RESOLUTION])]:
        res, secs = r.analyze(png(img), features=features)
        r.save(f"4_chart_{label}", img, res)
        figs = res.figures or []
        charts = [f for f in figs if f.get("elementType") == "chart"]
        spans = [s for f in figs for s in (f.spans or [])]
        fig_text = " ".join(res.content[s.offset:s.offset + s.length] for s in spans)
        labels = sum(m in fig_text for m in CHART_GT)
        values = sum(re.search(rf"\b{v}\b", fig_text) is not None for v in CHART_GT.values())
        out[label] = {"figures": len(figs), "detected_as_chart": len(charts), "month_labels_recovered": f"{labels}/5",
                      "values_recovered": f"{values}/5", "table_in_chart_text": "<table" in fig_text or "\\begin{tabular" in fig_text,
                      "caption": ((figs[0].get("caption") or {}).get("content") if figs else None),
                      "figure_text_sample": fig_text[:200], "seconds": round(secs, 1)}
    return out


HAND_GT = "Pick up milk and eggs on the way home. Call the dentist before Friday to move the appointment."


def test_handwriting(r: Runner, fixtures: Path):
    out = {}
    img, d = blank()
    write_block(d, (120, 200), HAND_GT, font(54, path=str(fixtures / "Caveat.ttf")), 1000, gap=22)
    res, secs = r.analyze(png(img))
    r.save("5_handwriting_synthetic", img, res)
    pred = " ".join(p.content for p in res.paragraphs or [])
    out["synthetic_caveat_font"] = {"char_accuracy": round(char_acc(pred, HAND_GT), 4),
                                    "word_accuracy": round(word_acc(pred, HAND_GT), 4), "got": pred[:160], "seconds": round(secs, 1)}
    photo = (fixtures / "handwritten_text.jpg").read_bytes()
    gt = "You must be the change you want to see in the world!"
    res, secs = r.analyze(photo)
    r.save("5_handwriting_whiteboard_photo", Image.open(io.BytesIO(photo)).convert("RGB"), res)
    pred = " ".join(p.content for p in res.paragraphs or []) or res.content
    out["real_whiteboard_photo"] = {"char_accuracy": round(char_acc(pred, gt), 4), "char_accuracy_ignore_case": round(char_acc(pred, gt, False), 4),
                                    "expected": gt, "got": pred[:160], "seconds": round(secs, 1)}
    form = (fixtures / "printed_handwritten.pdf").read_bytes()
    t = time.time()
    poller = r.client.begin_analyze_document(r.model, AnalyzeDocumentRequest(bytes_source=form),
                                             pages="1", polling_interval=1)
    res = poller.result()
    (r.out / "5_handwriting_mixed_form.result.json").write_text(json.dumps(res.as_dict(), indent=1))
    out["mixed_printed_handwritten_form_p1"] = {"paragraphs": len(res.paragraphs or []), "tables": len(res.tables or []),
                                                "content_sample": res.content[:400], "seconds": round(time.time() - t, 1)}
    return out


def test_grounding(r: Runner):
    img, d = blank()
    blocks = [((110, 120), "Invoice number 48213", 40, 600), ((760, 140), "Due 30 June", 28, 400),
              ((110, 420), "Ship to: 18 Harbour Road, Leith, Edinburgh EH6 6JJ", 26, 520),
              ((700, 520), "Payment terms: net 30 days from the invoice date.", 26, 440),
              ((300, 900), "Thank you for your business.", 34, 700), ((110, 1300), "Questions? accounts@example.com", 24, 600)]
    gt = []
    for xy, text, size, width in blocks:
        gt.append((text, write_block(d, xy, text, font(size), width)))
    res, secs = r.analyze(png(img))
    r.save("6_grounding", img, res, gt_boxes=[b for _, b in gt])
    rows = []
    for text, gbox in gt:
        best = max(res.paragraphs or [], key=lambda p: char_acc(p.content, text, False), default=None)
        if best is None:
            rows.append({"text": text, "iou": 0.0})
            continue
        pbox = box(best.bounding_regions[0].polygon)
        cx = abs((pbox[0] + pbox[2]) / 2 - (gbox[0] + gbox[2]) / 2)
        cy = abs((pbox[1] + pbox[3]) / 2 - (gbox[1] + gbox[3]) / 2)
        rows.append({"text": text, "iou": round(iou(pbox, gbox), 3), "center_error_px": round((cx * cx + cy * cy) ** 0.5, 1),
                     "gt": [round(v) for v in gbox], "pred": [round(v) for v in pbox]})
    ious = [x["iou"] for x in rows]
    return {"mean_iou": round(sum(ious) / len(ious), 3), "min_iou": min(ious), "iou_ge_0.5": f"{sum(i >= 0.5 for i in ious)}/{len(ious)}",
            "mean_center_error_px": round(sum(x.get("center_error_px", 999) for x in rows) / len(rows), 1),
            "unit": res.pages[0].unit, "details": rows, "seconds": round(secs, 1)}


def test_reading_order(r: Runner):
    img, d = blank()
    d.text((110, 100), "Assembly instructions", font=font(46, True), fill="black")
    left = [(1, 220), (2, 560), (3, 900)]
    right = [(4, 300), (5, 640), (6, 980)]  # offset so pure top-to-bottom sorting would interleave 1,4,2,5,3,6
    for n, y in left:
        write_block(d, (110, y), f"Step {n}: " + ["Unpack the frame and check all parts against the list.",
                                                  "Attach the legs to the base using the long bolts.",
                                                  "Fit the shelf brackets at the marked holes."][n - 1], font(26), 480)
    for n, y in right:
        write_block(d, (680, y), f"Step {n}: " + ["Slide the shelves onto the brackets until they click.",
                                                  "Tighten every bolt with the supplied hex key.",
                                                  "Stand the unit upright and fix it to the wall."][n - 4], font(26), 480)
    res, secs = r.analyze(png(img))
    r.save("7_reading_order", img, res)
    order = [int(m.group(1)) for p in res.paragraphs or [] if (m := re.search(r"Step\s*(\d)", p.content))]
    pairs = [(i, j) for i in range(len(order)) for j in range(i + 1, len(order))]
    concordant = sum(order[i] < order[j] for i, j in pairs)
    tau = (2 * concordant - len(pairs)) / len(pairs) if pairs else 0.0
    return {"order": order, "expected": [1, 2, 3, 4, 5, 6], "exact_match": order == [1, 2, 3, 4, 5, 6],
            "kendall_tau": round(tau, 3), "naive_top_to_bottom_would_be": [1, 4, 2, 5, 3, 6], "seconds": round(secs, 1)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", required=True)
    ap.add_argument("--fixtures", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--model", default="prebuilt-layout", help="Azure modelId, e.g. nemotron-parse-3.5")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    r = Runner(a.endpoint, os.environ["DOCPARSE_KEY"], a.out, a.model)
    report = {"endpoint": a.endpoint, "model": a.model, "date": time.strftime("%Y-%m-%dT%H:%M:%S"), "results": {}}
    for name, fn in [("ocr", test_ocr), ("layout", test_layout), ("table", test_table), ("chart", test_chart),
                     ("handwriting", lambda r: test_handwriting(r, a.fixtures)), ("spatial_grounding", test_grounding),
                     ("reading_order", test_reading_order)]:
        try:
            report["results"][name] = fn(r)
        except Exception as e:  # keep going; report the failure
            report["results"][name] = {"error": repr(e)}
        print(f"== {name}\n{json.dumps(report['results'][name], indent=1)[:1500]}", flush=True)
    (a.out / "report.json").write_text(json.dumps(report, indent=1))
    print(f"\nsaved {a.out / 'report.json'} (+ page images, overlays and full results)")


if __name__ == "__main__":
    main()
