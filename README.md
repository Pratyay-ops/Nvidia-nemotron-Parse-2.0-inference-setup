# Nemotron Parse document intelligence on a GB10 box

[NVIDIA Nemotron Parse 2.0](https://huggingface.co/nvidia/NVIDIA-Nemotron-Parse-2.0) and
[Nemotron 3.5 Parse](https://huggingface.co/nvidia/Nemotron-3.5-Parse), sub-1B document-parsing models, served as an **Azure AI Document Intelligence-compatible API** on one NVIDIA GB10 machine (DGX Spark class;
this repo runs on an MSI EdgeXpert). Existing Azure clients, including Microsoft's own SDK, work unchanged: point
them at this endpoint and give them a key.

- **Azure request flow:** `POST …/documentModels/prebuilt-layout:analyze` returns `202` with an `Operation-Location`;
  poll it until `succeeded`.
- **Azure output:** an `analyzeResult` with markdown or text `content`, `pages`, `paragraphs` with roles,
  `tables` with cells, `figures` with captions, `boundingRegions` polygons and `spans`.
- **Measured capabilities:** OCR, layout roles, tables, chart-to-table, handwriting, spatial grounding and reading
  order. See [Capabilities](#capabilities).
- **24-hour lifecycle:** the model unloads after 24 hours with no requests and frees all its memory. The next
  request waits for the restart (~20 s warm) and still gets its `202` immediately.
- **Choose the model:** per request (Azure `modelId`) or per deployment (the default behind `prebuilt-layout`).
- **Secured:** Azure-style keys (Key 1 and Key 2 per client), an Azure-path allowlist, rate limits, no internet route for the model, and public
  HTTPS through Tailscale Funnel.

```
client ──HTTPS──▶ Tailscale Funnel :8443 ──▶ nginx (keys, allowlist, limits) ──internal net──▶ docparse
                                                                                 ├─ Azure-compatible API (always up)
                                                                                 └─ vLLM + Nemotron Parse
                                                                                    (on demand; stops after 24 h idle)
```

## Quick start

Needs: a GB10 box with driver r580+, Docker with the NVIDIA container toolkit, your user in the `docker` group,
and ~20 GB of disk. The vLLM base image is shared with the
[Inkling 2 Mini setup](https://github.com/Pratyay-ops/Inkling-2-mini-inference-setup) and is pulled on first build.

```bash
git clone https://github.com/Pratyay-ops/Nvidia-nemotron-Parse-2.0-inference-setup.git
cd Nvidia-nemotron-Parse-2.0-inference-setup
cp .env.example .env              # review; images and model revision are pinned
scripts/download-model.sh          # ~3.6 GB, pinned revision
scripts/up.sh                      # build, create secrets, start, wait for the model (~1 min the first time)
scripts/smoke-test.sh              # security + a real analysis
scripts/keys.sh add my-app         # a key for each client (sent as Ocp-Apim-Subscription-Key)
scripts/funnel.sh enable           # optional: public https://<node>.<tailnet>.ts.net:8443 (see Public access)
```

## Use it

| | |
|---|---|
| Endpoint | `https://<node>.<tailnet>.ts.net:8443` (`scripts/funnel.sh url`), or `http://127.0.0.1:8010` on the box |
| Auth | `Ocp-Apim-Subscription-Key: <KEY 1 or KEY 2>` (what Azure SDKs send), or `Authorization: Bearer <key>` |
| Models | `prebuilt-layout` / `prebuilt-read` (the default model), `nemotron-parse-2.0`, `nemotron-parse-3.5`. `GET /documentintelligence/documentModels` lists them |
| API version | `2024-11-30` (Document Intelligence v4.0) |

### Choose a model

| modelId | Model | Output |
|---|---|---|
| `prebuilt-layout` | `DEFAULT_PARSE_MODEL` (2.0 unless you change it) | layout: roles, tables, figures |
| `prebuilt-read` | `DEFAULT_PARSE_MODEL` | text only |
| `nemotron-parse-2.0` | NVIDIA Nemotron Parse 2.0 (0.9B) | layout |
| `nemotron-parse-3.5` | NVIDIA Nemotron 3.5 Parse (0.63B, DFlash2 speculative decoding) | layout |

Per request, pass the modelId, e.g. `client.begin_analyze_document("nemotron-parse-3.5", ...)`. Per deployment, set
`PARSE_MODELS` (which models run) and `DEFAULT_PARSE_MODEL` in `.env`. Each enabled model has its own vLLM process
and its own 24-hour idle timer, so an unused model unloads independently (~6 GiB each while loaded).

### Keys and endpoint

Like an Azure resource, each client gets **two keys**. Both work, so you can regenerate one while the client uses
the other, with no downtime:

```bash
scripts/keys.sh add my-app          # prints Endpoint, KEY 1, KEY 2
scripts/keys.sh rotate my-app 1     # regenerate KEY 1 (KEY 2 keeps working), then switch the client back
scripts/keys.sh list                # clients, both keys' creation times and fingerprints
scripts/keys.sh revoke my-app       # both keys stop working immediately
```

**Python, with Microsoft's SDK** (`pip install azure-ai-documentintelligence`; full example in
[examples/azure_sdk_quickstart.py](examples/azure_sdk_quickstart.py)):

```python
from azure.ai.documentintelligence import DocumentIntelligenceClient
from azure.ai.documentintelligence.models import AnalyzeDocumentRequest
from azure.core.credentials import AzureKeyCredential

client = DocumentIntelligenceClient("https://<node>.<tailnet>.ts.net:8443", AzureKeyCredential("sk-nparse-..."))
with open("report.pdf", "rb") as f:
    result = client.begin_analyze_document("prebuilt-layout", AnalyzeDocumentRequest(bytes_source=f.read()),
                                           output_content_format="markdown").result()
print(result.content)
for p in result.paragraphs:
    print(p.role, p.content, p.bounding_regions[0].polygon)
```

**REST:**

```bash
EP=https://<node>.<tailnet>.ts.net:8443; KEY=sk-nparse-...
curl -si -X POST "$EP/documentintelligence/documentModels/prebuilt-layout:analyze?api-version=2024-11-30&outputContentFormat=markdown" \
  -H "Ocp-Apim-Subscription-Key: $KEY" -H "Content-Type: application/pdf" --data-binary @report.pdf | grep -i operation-location
curl -s "<Operation-Location URL>" -H "Ocp-Apim-Subscription-Key: $KEY"   # repeat until "status": "succeeded"
```

**Request options**

| Option | Values |
|---|---|
| Body | raw file bytes (PDF, PNG, JPEG, TIFF incl. multi-page, BMP, WebP), or JSON `{"base64Source": "…"}`. `urlSource` is refused: the service has no internet route, by design |
| `outputContentFormat` | `text` (default) or `markdown` |
| `pages` | e.g. `1-3,5` |
| `features=ocrHighResolution` | also transcribe text inside pictures and charts |
| Limits | 50 MB, 100 pages per request, 50 documents in progress (`.env`) |

Results can be fetched for 24 hours, as on Azure. Errors use Azure's shape:
`{"error": {"code": "InvalidContent", "message": "…"}}`.

## Output format

The response mirrors Azure's prebuilt-layout v4.0 `analyzeResult`. Nemotron Parse's 15 element classes map onto it
like this:

| Nemotron class | Azure output |
|---|---|
| Title / Section-header | `paragraphs[]` with role `title` / `sectionHeading` (`#` / `##` in markdown) |
| Page-header / Page-footer | role `pageHeader` / `pageFooter` (`<!-- PageHeader="…" -->` in markdown) |
| Footnote / Formula | role `footnote` / `formulaBlock` |
| Text, List-item, Code, Bibliography, TOC, Caption | `paragraphs[]` without a role. A caption is also attached to the table or figure next to it |
| Table | `tables[]`: `rowCount`, `columnCount`, `cells[]` with `rowIndex`, `columnIndex`, spans, `kind: columnHeader` (HTML `<table>` in markdown) |
| Picture / Chart | `figures[]` with a caption (`<figure>` in markdown). Charts add `chartTable`, the data read off the chart |

**Differences from Azure**, because Nemotron Parse reports element-level boxes rather than per-word geometry:
- `pages[].words` is empty, and `pages[].lines` has one entry per element.
- Table cells have no individual polygons; the table has one.
- `styles` is empty: the model has no handwriting flag, so `isHandwritten` isn't reported. Handwriting is still read; see below.
- `stringIndexType` is `unicodeCodePoint`.
- Extra fields: `figures[].elementType` (`chart` or `picture`) and `figures[].chartTable`.

Polygons are in inches for PDFs and in pixels for images, as on Azure.

## Capabilities

Each capability was tested in isolation through Microsoft's SDK, over the public URL, with documents of known
ground truth (`scripts/capability-test.sh`; details in [docs/CAPABILITIES.md](docs/CAPABILITIES.md)):

| Capability | Nemotron Parse 2.0 | Nemotron 3.5 Parse |
|---|---|---|
| OCR (printed text) | **100%** character and word accuracy | **100%** |
| Layout detection | **7/7** roles (title, headings, page header/footer, footnote, body) | **7/7** |
| Table extraction | 5×4, **100%** of cells, header row, caption attached | same |
| Chart understanding | chart detected; **chart-to-table: 5/5 labels and values** | same |
| Handwriting (font note / real whiteboard photo) | **100% / 100%** | 100% / 98.1% (extra space before "!") |
| Spatial grounding | 6/6 IoU ≥ 0.5, centres within **4.1 px** | 6/6, centres within **2.6 px** |
| Reading order | two columns read **1→6 exactly** | same |

About 2 s per page; pages of one document run in parallel (8 at a time).

## Lifecycle

| | |
|---|---|
| API | always up (the `docparse` container is small when the model is unloaded) |
| Model | loads at start (`ENGINE_START_ON_BOOT=true`) or on the first request |
| Idle shutdown | after `ENGINE_IDLE_HOURS=24` with no requests (rolling): vLLM stops and **all its memory is freed**. Health checks don't count |
| Next request | gets `202` at once, reports `running` while the model restarts, then succeeds. Measured: **18 s** in total (warm restart, compile cache kept) |
| First-ever start | ~56 s (compiles CUDA graphs once) |
| Memory while loaded | ~10-12 GiB (1.7 GiB weights + KV cache + runtime; cap `GPU_MEMORY_UTILIZATION=0.10`) |

Prove it with `scripts/lifecycle-test.sh`, which shortens the limit to ~1 minute and checks the shutdown, the
restart-on-request and the restore (~4 min).

## Security

- **Per-client keys, Azure style:** KEY 1 and KEY 2 per client (`scripts/keys.sh add | rotate NAME 1|2 | revoke | list`),
  256-bit random `sk-nparse-…`. Changes take effect immediately and are verified through the proxy. Keys never reach the service and are never logged.
- **Allowlist:** only the two Azure routes and `/health` are reachable; everything else returns 404.
- **Limits:** per key (20 req/s, 32 in flight) and per real caller IP (30 req/s, which also throttles key guessing),
  a body-size cap and slow-client timeouts.
- **Isolation:** the service publishes no port and sits on an internal Docker network with no route out. It can't be
  reached from the LAN, and it can't fetch URLs (no SSRF); `urlSource` is refused.
- **Secrets** live in `~/.config/nemotron-parse` (mode 700/600), never in the repo.
- **TLS** ends on this box (Tailscale Funnel), so Tailscale's relays see only encrypted traffic.

## Public access

Funnel shares the box's Tailscale node with other services. Ports 443, 8443 and 10000 are available, and this
service defaults to 8443:

```bash
sudo tailscale login && sudo tailscale set --operator=$USER   # once per box, if not done already
scripts/funnel.sh enable      # https://<node>.<tailnet>.ts.net:8443
scripts/funnel.sh status | url | disable
```

The URL is public (Funnel certificates appear in Certificate Transparency logs), so treat it as known; the keys
are what protect it. Tailscale's free Personal plan is licensed for non-commercial use.

## Configuration

Everything is in `.env` (see [.env.example](.env.example)); apply with `scripts/up.sh`.

| Variable | Default | |
|---|---|---|
| `PARSE_MODELS` | `nemotron-parse-2.0,nemotron-parse-3.5` | models to run (each in its own vLLM process) |
| `DEFAULT_PARSE_MODEL` | `nemotron-parse-2.0` | the model behind `prebuilt-layout` / `prebuilt-read` |
| `NP35_SPECULATIVE_TOKENS` | `32` | 3.5's DFlash2 draft length (8, 16, 32; 0 = off) |
| `ENGINE_IDLE_HOURS` | `24` | hours without requests before a model unloads (per model) |
| `ENGINE_START_ON_BOOT` | `true` | load the model at start, or only on the first request |
| `RESULT_TTL_HOURS` | `24` | how long results can be fetched |
| `BIND_ADDRESS` / `PORT` | `127.0.0.1` / `8010` | local listener; `0.0.0.0` exposes it on the LAN (keys are then the gate) |
| `FUNNEL_PORT` / `FUNNEL_HTTPS_PORT` | `8011` / `8443` | Funnel listener (localhost only) / public port |
| `MAX_DOCUMENT_MB`, `MAX_PAGES_PER_REQUEST`, `MAX_QUEUED_JOBS` | `50`, `100`, `50` | request limits |
| `MAX_NUM_SEQS`, `JOB_WORKERS` | `8`, `2` | pages processed at once, documents at once |
| `GPU_MEMORY_UTILIZATION` | `0.10` | memory cap while the model is loaded |
| `PROXY_RATE_PER_KEY`, `PROXY_MAX_CONCURRENT_PER_KEY`, `PROXY_RATE_PER_IP` | `20r/s`, `32`, `30r/s` | rate limits |

## Operations

```bash
curl -s http://127.0.0.1:8010/health           # model state, idle time, starts, last startup time, job counts
docker logs -f nemotron-docparse               # API + model lifecycle + vLLM logs
docker logs -f nemotron-proxy                  # access log: client name, route, status (never keys or bodies)
scripts/keys.sh list                           # who has access
scripts/smoke-test.sh [--endpoint URL]         # security + analysis check
scripts/capability-test.sh [URL]               # isolated capability tests (results/capabilities/)
scripts/lifecycle-test.sh                      # idle shutdown + restart-on-request
scripts/down.sh                                # stop everything (model, keys and caches are kept)
```

**Updating:** set a new `MODEL_REVISION` (then `scripts/download-model.sh`) or `VLLM_IMAGE` in `.env`, run
`scripts/up.sh`, then rerun the smoke and capability tests. App code changes rebuild the image automatically on
`scripts/up.sh`.

**Troubleshooting**

- *A request is `running` for a long time:* the model is restarting after an idle shutdown (~20 s), or it's the
  very first start (~1 min). `/health` shows `engine.state`.
- *`only N GiB available`* from `up.sh`: other jobs are using the unified memory. Free some or lower `GPU_MEMORY_UTILIZATION`.
- *401 with a valid key:* send it in exactly one of the two headers (sending both breaks the match).

## Repository layout

```
compose.yaml                    docparse (GPU, internal network only) + proxy (localhost ports)
.env.example                    every setting, pinned images and model revision
docker/Dockerfile               service image: the GB10-proven vLLM build + PDF rendering + table post-processing
docker/app/server.py            Azure-compatible API, job queue, 24 h result retention
docker/app/models.py            model catalog (2.0, 3.5), enabled models, default, Azure modelIds
docker/app/engine.py            per-model vLLM lifecycle: start on demand, stop after idle
docker/app/documents.py         PDF/image loading, page selection, Azure page geometry
docker/app/nemotron.py          model call + NVIDIA's own output parsing (from the pinned model snapshot)
docker/app/azure.py             Nemotron elements -> Azure analyzeResult
nginx/                          keys, allowlist, limits, Azure-style errors; local and Funnel listeners
scripts/                        up, down, keys, funnel, download-model, smoke / capability / lifecycle tests
tests/capability_test.py        the isolated capability tests (Azure SDK)
examples/azure_sdk_quickstart.py
docs/CAPABILITIES.md            capability test method and full results
```

## License

The code and documentation in this repository are licensed under the [Apache License 2.0](LICENSE). The model,
container images, packages and test documents keep their own licenses; see [NOTICE](NOTICE). In particular,
Nemotron Parse 2.0 is under NVIDIA's OpenMDW License 1.1. This project is not affiliated with Microsoft or NVIDIA.
