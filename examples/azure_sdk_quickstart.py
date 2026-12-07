"""Analyze a document with Microsoft's Azure Document Intelligence SDK, pointed at this service.

    pip install azure-ai-documentintelligence
    export DOCPARSE_ENDPOINT="https://<node>.<tailnet>.ts.net:8443"   # scripts/funnel.sh url
    export DOCPARSE_KEY="sk-nparse-..."                              # scripts/keys.sh add <name>
    python examples/azure_sdk_quickstart.py path/to/document.pdf

Prints the markdown content, then the layout: paragraphs with roles, tables with cells, figures (charts get a
chartTable with the data read off the chart).
"""
import os
import sys

from azure.ai.documentintelligence import DocumentIntelligenceClient
from azure.ai.documentintelligence.models import AnalyzeDocumentRequest, DocumentContentFormat
from azure.core.credentials import AzureKeyCredential

client = DocumentIntelligenceClient(os.environ["DOCPARSE_ENDPOINT"], AzureKeyCredential(os.environ["DOCPARSE_KEY"]))

with open(sys.argv[1], "rb") as f:
    poller = client.begin_analyze_document(
        "prebuilt-layout",
        AnalyzeDocumentRequest(bytes_source=f.read()),
        output_content_format=DocumentContentFormat.MARKDOWN,  # or TEXT
        # pages="1-3",                                         # optional page selection
    )
result = poller.result()  # polls Operation-Location until "succeeded"

print(result.content, "\n")
for page in result.pages:
    print(f"page {page.page_number}: {page.width} x {page.height} {page.unit}")
for p in result.paragraphs or []:
    print(f"  [{p.role or 'text'}] {p.content[:70]!r}  at {p.bounding_regions[0].polygon[:2]}")
for t in result.tables or []:
    print(f"  table {t.row_count}x{t.column_count}" + (f", caption {t.caption.content!r}" if t.get("caption") else ""))
    for c in t.cells:
        print(f"    ({c.row_index},{c.column_index}) {c.content!r}")
for fig in result.figures or []:
    print(f"  figure {fig.id} ({fig.get('elementType')})" + (f", caption {fig.caption.content!r}" if fig.get("caption") else ""))
    if fig.get("chartTable"):
        rows = {}
        for c in fig["chartTable"]["cells"]:
            rows.setdefault(c["rowIndex"], []).append(c["content"])
        for r in sorted(rows):
            print("    " + " | ".join(rows[r]))
