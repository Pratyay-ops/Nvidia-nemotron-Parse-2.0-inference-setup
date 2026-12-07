"""Call a Nemotron Parse model on one page and turn its output into elements with page-unit bounding boxes.

Output syntax (one element per match, in reading order):  <x_X1><y_Y1>TEXT<x_X2><y_Y2><class_CLS>
Each model is parsed with its own NVIDIA postprocessing.py from its pinned snapshot, because the coordinate
frames differ: 2.0 reports fractions of a centred, padded 1664x2048 canvas; 3.5 reports fractions of the
image content itself. Using each model's own transform_bbox_to_original gets both right.
"""
import base64
import importlib
import io
import os
import sys
from dataclasses import dataclass
from types import ModuleType

import httpx

from .documents import Page
from .models import ModelSpec

MAX_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "9000"))  # generation_config.json max_new_tokens
_SHARED_NAMES = ("postprocessing", "latex2html")  # module names both model repos use for different code


def load_postprocessing(spec: ModelSpec) -> ModuleType:
    """Import this model's postprocessing.py in isolation, so two models' same-named modules don't collide."""
    for name in _SHARED_NAMES:
        sys.modules.pop(name, None)
    sys.path.insert(0, spec.snapshot)
    try:
        module = importlib.import_module("postprocessing")  # NVIDIA, OpenMDW-1.1, pinned with the model revision
    finally:
        sys.path.remove(spec.snapshot)
        for name in _SHARED_NAMES:  # the loaded module keeps its own references; free the names for the next model
            sys.modules.pop(name, None)
    return module


@dataclass
class Element:
    cls: str                                   # Title, Section-header, Text, Table, Chart, Picture, ...
    raw: str                                   # model text for this element (markdown / LaTeX for tables)
    box: tuple[float, float, float, float]     # x1, y1, x2, y2 in page units (inch or pixel)
    pp: ModuleType                             # the producing model's postprocessing module


async def parse_page(client: httpx.AsyncClient, page: Page, spec: ModelSpec, pp: ModuleType,
                     prompt_key: str) -> list[Element]:
    buf = io.BytesIO()
    page.image.save(buf, format="PNG")
    body = {
        "model": spec.key,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": spec.prompts[prompt_key]},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()}},
        ]}],
        # Model card settings: greedy decoding, mild repetition penalty, keep the <x_>/<y_>/<class_> tokens.
        "max_tokens": MAX_TOKENS, "temperature": 0.0, "top_k": 1, "repetition_penalty": 1.1,
        "skip_special_tokens": False,
    }
    r = await client.post(f"http://127.0.0.1:{spec.port}/v1/chat/completions", json=body, timeout=600)
    r.raise_for_status()
    raw = r.json()["choices"][0]["message"]["content"] or ""
    classes, boxes, texts = pp.extract_classes_bboxes(raw)
    w, h = page.image.size
    elements = []
    for cls, box, text in zip(classes, boxes, texts):
        x1, y1, x2, y2 = pp.transform_bbox_to_original(box, w, h)  # rendered-image pixels
        s = page.scale
        elements.append(Element(cls, text, (x1 / s, y1 / s, x2 / s, y2 / s), pp))
    return elements


def markdown_text(el: Element) -> str:
    """Element text as markdown; tables become HTML (as in Azure's markdown output)."""
    return el.pp.postprocess_text(el.raw, cls=el.cls, text_format="markdown", table_format="HTML").strip()


def plain_text(el: Element) -> str:
    if el.cls == "Table":
        return el.pp.postprocess_text(el.raw, cls="Table", table_format="HTML").strip()
    return el.pp.postprocess_text(el.raw, cls=el.cls, text_format="plain").strip()
