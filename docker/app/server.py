"""Azure AI Document Intelligence-compatible API (v4.0, 2024-11-30) backed by NVIDIA Nemotron Parse 2.0.

  POST /documentintelligence/documentModels/{modelId}:analyze?api-version=...   -> 202 + Operation-Location
  GET  /documentintelligence/documentModels/{modelId}/analyzeResults/{resultId}  -> {status, ..., analyzeResult}
  GET  /health                                                                   -> service + engine state
Models: prebuilt-layout (text, roles, tables, figures) and prebuilt-read (text only) use DEFAULT_PARSE_MODEL;
nemotron-parse-2.0 / nemotron-parse-3.5 pick a model (layout output). GET .../documentModels lists them.
Body: JSON {"base64Source": "..."} or the raw file bytes. urlSource is refused (the service has no internet
route, by design). Authentication is done by the nginx proxy in front; this service is internal-only.
"""
import asyncio
import base64
import binascii
import contextlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .azure import build_analyze_result
from .documents import DocumentError, load_pages, probe
from .engine import Engine
from .log import log
from .models import CATALOG, DEFAULT, ENABLED, MODEL_IDS
from .nemotron import load_postprocessing, parse_page

API_VERSION = "2024-11-30"
MAX_DOCUMENT_BYTES = int(float(os.environ.get("MAX_DOCUMENT_MB", "50")) * 2**20)
MAX_PAGES = int(os.environ.get("MAX_PAGES_PER_REQUEST", "100"))
MAX_QUEUED = int(os.environ.get("MAX_QUEUED_JOBS", "50"))
RESULT_TTL_S = float(os.environ.get("RESULT_TTL_HOURS", "24")) * 3600
PAGE_CONCURRENCY = int(os.environ.get("MAX_NUM_SEQS", "8"))
JOB_WORKERS = int(os.environ.get("JOB_WORKERS", "2"))

IDLE_S = float(os.environ.get("ENGINE_IDLE_HOURS", "24")) * 3600
engines = {k: Engine(CATALOG[k], IDLE_S) for k in ENABLED}          # one vLLM process per enabled model
postprocessors = {k: load_postprocessing(CATALOG[k]) for k in ENABLED}
STARTED = None  # set at startup; reported as the models' createdDateTime


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Job:
    id: str
    model_id: str
    backend: str        # catalog key of the model doing the work
    layout: bool
    api_version: str
    data: bytes | None
    pages: str | None
    content_format: str
    prompt: str
    status: str = "notStarted"
    created: str = field(default_factory=_now)
    updated: str = field(default_factory=_now)
    finished_at: float | None = None
    result: dict | None = None
    error: dict | None = None


jobs: dict[str, Job] = {}
queue: asyncio.Queue[str] = asyncio.Queue()


def azure_error(status: int, code: str, message: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


def busy(backend: str | None = None) -> bool:
    return any(j.status in ("notStarted", "running") and backend in (None, j.backend) for j in jobs.values())


async def run_job(job: Job, client: httpx.AsyncClient, sem: asyncio.Semaphore) -> None:
    job.status, job.updated = "running", _now()
    try:
        pages = await asyncio.to_thread(load_pages, job.data, job.pages, MAX_PAGES)
        engine = engines[job.backend]
        await engine.ensure_running()  # after 24 h idle this is where a request waits for the restart
        spec, pp = CATALOG[job.backend], postprocessors[job.backend]

        async def one(page):
            async with sem:
                engine.touch()
                return page, await parse_page(client, page, spec, pp, job.prompt)

        parsed = await asyncio.gather(*(one(p) for p in pages))
        job.result = build_analyze_result(list(parsed), job.model_id, job.api_version, job.content_format, job.layout)
        job.status = "succeeded"
    except DocumentError as e:
        job.status, job.error = "failed", {"code": "InvalidContent", "message": str(e)}
    except Exception as e:  # report, don't crash the worker
        log(f"job {job.id} failed: {e!r}")
        job.status, job.error = "failed", {"code": "InternalServerError", "message": f"analysis failed: {e}"}
    finally:
        job.data = None
        job.updated, job.finished_at = _now(), time.time()
        engines[job.backend].touch()


async def worker(client: httpx.AsyncClient, sem: asyncio.Semaphore) -> None:
    while True:
        job = jobs.get(await queue.get())
        if job is not None:
            await run_job(job, client, sem)


async def expire_results() -> None:
    while True:
        await asyncio.sleep(300)
        cutoff = time.time() - RESULT_TTL_S
        for rid in [r for r, j in jobs.items() if j.finished_at and j.finished_at < cutoff]:
            jobs.pop(rid, None)


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    client = httpx.AsyncClient(limits=httpx.Limits(max_connections=PAGE_CONCURRENCY * 2))
    sem = asyncio.Semaphore(PAGE_CONCURRENCY)
    tasks = [asyncio.create_task(worker(client, sem)) for _ in range(JOB_WORKERS)]
    global STARTED
    STARTED = _now()
    tasks += [asyncio.create_task(e.idle_loop(lambda k=k: busy(k))) for k, e in engines.items()]
    tasks.append(asyncio.create_task(expire_results()))
    if os.environ.get("ENGINE_START_ON_BOOT", "true").lower() == "true":
        async def warm(e):
            try:
                await e.ensure_running()
            except Exception as ex:
                log(f"engine {e.spec.key} warm-up failed: {ex!r}")
        tasks += [asyncio.create_task(warm(e)) for e in engines.values()]
    log(f"ready: model IDs {sorted(MODEL_IDS)} (default {DEFAULT}); models stop after {IDLE_S / 3600:g} idle h, "
        f"results kept {RESULT_TTL_S / 3600:g} h")
    yield
    for t in tasks:
        t.cancel()
    for e in engines.values():
        await e.stop()
    await client.aclose()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


def _base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", "http")
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "localhost")
    return f"{proto}://{host}"


@app.post("/documentintelligence/documentModels/{model_id}:analyze")
async def analyze(model_id: str, request: Request):
    if model_id not in MODEL_IDS:
        return azure_error(404, "ModelNotFound", f"Model '{model_id}' not found. Available: {', '.join(sorted(MODEL_IDS))}.")
    backend, layout = MODEL_IDS[model_id]
    q = request.query_params
    api_version = q.get("api-version") or API_VERSION
    fmt = (q.get("outputContentFormat") or "text").lower()
    if fmt not in ("text", "markdown"):
        return azure_error(400, "InvalidParameter", "outputContentFormat must be 'text' or 'markdown'.")
    body = await request.body()
    if len(body) > MAX_DOCUMENT_BYTES:
        return azure_error(413, "ContentTooLarge", f"Document is larger than {MAX_DOCUMENT_BYTES // 2**20} MB.")
    if request.headers.get("content-type", "").split(";")[0].strip() == "application/json":
        try:
            payload = json.loads(body or b"{}")
        except json.JSONDecodeError:
            return azure_error(400, "InvalidRequest", "Request body is not valid JSON.")
        if payload.get("urlSource"):
            return azure_error(400, "InvalidRequest", "urlSource is not supported by this deployment; "
                               "send base64Source or the file bytes.")
        try:
            data = base64.b64decode(payload.get("base64Source") or "", validate=True)
        except (binascii.Error, ValueError):
            return azure_error(400, "InvalidRequest", "base64Source is not valid base64.")
    else:
        data = body
    if not data:
        return azure_error(400, "InvalidRequest", "Either urlSource or base64Source must be specified.")
    try:
        await asyncio.to_thread(probe, data, q.get("pages"), MAX_PAGES)
    except DocumentError as e:
        return azure_error(400, "InvalidContent", str(e))
    if sum(1 for j in jobs.values() if j.status in ("notStarted", "running")) >= MAX_QUEUED:
        return azure_error(429, "TooManyRequests", "Too many documents in progress; retry later.", {"Retry-After": "10"})
    features = q.get("features", "")
    job = Job(str(uuid.uuid4()), model_id, backend, layout, api_version, data, q.get("pages"), fmt,
              "text_in_pic" if "ocrHighResolution" in features or q.get("textInFigures") == "true" else "default")
    jobs[job.id] = job
    engines[backend].touch()
    await queue.put(job.id)
    location = (f"{_base_url(request)}/documentintelligence/documentModels/{model_id}/analyzeResults/{job.id}"
                f"?api-version={api_version}")
    retry = "2" if engines[backend].state == "running" else "15"  # cold model: restarting
    return Response(status_code=202, headers={"Operation-Location": location, "Retry-After": retry,
                                              "apim-request-id": job.id})


@app.get("/documentintelligence/documentModels/{model_id}/analyzeResults/{result_id}")
async def get_result(model_id: str, result_id: str):
    job = jobs.get(result_id)
    if job is None or job.model_id != model_id:
        return azure_error(404, "NotFound", "Result not found or expired (results are kept for "
                           f"{RESULT_TTL_S / 3600:g} hours).")
    body = {"status": job.status, "createdDateTime": job.created, "lastUpdatedDateTime": job.updated}
    if job.status == "succeeded":
        body["analyzeResult"] = job.result
    elif job.status == "failed":
        body["error"] = job.error
    headers = {} if job.status in ("succeeded", "failed") else {"Retry-After": "2" if engines[job.backend].state == "running" else "15"}
    return JSONResponse(body, headers=headers)


def model_info(model_id: str) -> dict:
    backend, layout = MODEL_IDS[model_id]
    spec = CATALOG[backend]
    kind = "layout" if layout else "read (text only)"
    return {"modelId": model_id, "apiVersion": API_VERSION, "createdDateTime": STARTED,
            "description": f"{kind} via {spec.description}" + (" Default model." if model_id.startswith("prebuilt-") else ""),
            "tags": {"backend": backend, "huggingFaceModel": spec.hf_id, "revision": spec.revision[:12],
                     "state": engines[backend].state}}


@app.get("/documentintelligence/documentModels")
async def list_models():
    """Azure 'List Models': what clients can pass as modelId."""
    return {"value": [model_info(m) for m in sorted(MODEL_IDS)], "nextLink": None}


@app.get("/documentintelligence/documentModels/{model_id}")
async def get_model(model_id: str):
    if model_id not in MODEL_IDS:
        return azure_error(404, "ModelNotFound", f"Model '{model_id}' not found.")
    return model_info(model_id)


@app.get("/health")
async def health():
    return {"status": "ok", "default_model": DEFAULT, "engine": engines[DEFAULT].status(),
            "engines": {k: e.status() for k, e in engines.items()},
            "jobs": {s: sum(1 for j in jobs.values() if j.status == s) for s in ("notStarted", "running", "succeeded", "failed")}}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), log_level="warning", access_log=False)
