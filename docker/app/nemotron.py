"""Call Nemotron Parse on one page and turn its output into elements with page-unit bounding boxes.

Output syntax (one element per match, in reading order):  <x_X1><y_Y1>TEXT<x_X2><y_Y2><class_CLS>
with coordinates as fractions of the model's padded 1664x2048 canvas. Parsing, box un-padding and
LaTeX-table conversion use NVIDIA's own postprocessing.py from the pinned model snapshot.
"""
import base64
import io
import os
import sys
from dataclasses import dataclass

import httpx

from .documents import Page
from .engine import BASE_URL

# Task prompts from the model card. "text_in_pic" also transcribes text inside pictures and charts.
PROMPTS = {
    "default": "</s><s><predict_bbox><predict_classes><output_markdown><predict_no_text_in_pic>",
    "text_in_pic": "</s><s><predict_bbox><predict_classes><output_markdown><predict_text_in_pic>",
}
MAX_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "9000"))  # generation_config.json max_new_tokens


def _load_nvidia_postprocessing():
    snapshot = os.path.join(os.environ.get("HF_HOME", "/hf"), "hub",
                            "models--" + os.environ["MODEL_ID"].replace("/", "--"),
                            "snapshots", os.environ["MODEL_REVISION"])
    sys.path.insert(0, snapshot)  # postprocessing.py imports latex2html from the same directory
    import postprocessing  # noqa: E402  (NVIDIA, OpenMDW-1.1, pinned with the model revision)
    return postprocessing


pp = _load_nvidia_postprocessing()


@dataclass
class Element:
    cls: str                                   # Title, Section-header, Text, Table, Chart, Picture, ...
    raw: str                                   # model text for this element (markdown / LaTeX for tables)
    box: tuple[float, float, float, float]     # x1, y1, x2, y2 in page units (inch or pixel)


async def parse_page(client: httpx.AsyncClient, page: Page, prompt_key: str) -> list[Element]:
    buf = io.BytesIO()
    page.image.save(buf, format="PNG")
    body = {
        "model": os.environ.get("SERVED_MODEL_NAME", "nemotron-parse-2.0"),
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": PROMPTS[prompt_key]},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()}},
        ]}],
        # Model card settings: greedy decoding, mild repetition penalty, keep the <x_>/<y_>/<class_> tokens.
        "max_tokens": MAX_TOKENS, "temperature": 0.0, "top_k": 1, "repetition_penalty": 1.1,
        "skip_special_tokens": False,
    }
    r = await client.post(BASE_URL + "/v1/chat/completions", json=body, timeout=600)
    r.raise_for_status()
    raw = r.json()["choices"][0]["message"]["content"] or ""
    classes, boxes, texts = pp.extract_classes_bboxes(raw)
    w, h = page.image.size
    elements = []
    for cls, box, text in zip(classes, boxes, texts):
        x1, y1, x2, y2 = pp.transform_bbox_to_original(box, w, h)  # rendered-image pixels
        s = page.scale
        elements.append(Element(cls, text, (x1 / s, y1 / s, x2 / s, y2 / s)))
    return elements


def markdown_text(el: Element) -> str:
    """Element text as markdown; tables become HTML (as in Azure's markdown output)."""
    return pp.postprocess_text(el.raw, cls=el.cls, text_format="markdown", table_format="HTML").strip()


def plain_text(el: Element) -> str:
    if el.cls == "Table":
        return pp.postprocess_text(el.raw, cls="Table", table_format="HTML").strip()
    return pp.postprocess_text(el.raw, cls=el.cls, text_format="plain").strip()
