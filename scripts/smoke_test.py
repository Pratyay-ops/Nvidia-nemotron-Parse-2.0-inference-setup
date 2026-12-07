"""End-to-end check of the Azure-style API through the proxy. Standard library only.

Security: /health open; no key / wrong key -> 401; non-Azure routes -> 404; urlSource refused.
Behaviour: Azure errors for a bad model / bad content; analyze a generated PDF (prebuilt-layout, markdown) and
check the Azure result shape (status flow, Operation-Location, roles, inch units for PDFs).
Usage: DOCPARSE_KEY=sk-nparse-... python3 -I smoke_test.py --endpoint http://127.0.0.1:8010
(or use scripts/smoke-test.sh, which supplies the local "ops" key)
"""
import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request

API = "api-version=2024-11-30"


def minimal_pdf(lines: list[tuple[int, int, int, str]]) -> bytes:
    """A one-page US Letter PDF with Helvetica text: lines of (x, y_from_top, size, text), in points."""
    ops = []
    for x, y, size, text in lines:
        esc = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"BT /F1 {size} Tf {x} {792 - y} Td ({esc}) Tj ET")
    stream = "\n".join(ops).encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


class Client:
    def __init__(self, endpoint, key):
        self.endpoint, self.key = endpoint.rstrip("/"), key

    def call(self, method, path, body=None, key=None, ctype="application/json"):
        headers = {"Content-Type": ctype}
        k = self.key if key is None else key
        if k:
            headers["Ocp-Apim-Subscription-Key"] = k
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        req = urllib.request.Request(self.endpoint + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return r.status, {k.lower(): v for k, v in r.headers.items()}, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                parsed = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                parsed = raw[:200]
            return e.code, {k.lower(): v for k, v in e.headers.items()}, parsed


def check(name, ok, detail=""):
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{('  -- ' + detail) if detail else ''}")
    if not ok:
        sys.exit(1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", required=True)
    a = ap.parse_args()
    key = os.environ.get("DOCPARSE_KEY", "").strip() or sys.exit("set DOCPARSE_KEY")
    c = Client(a.endpoint, key)
    analyze = f"/documentintelligence/documentModels/prebuilt-layout:analyze?{API}&outputContentFormat=markdown"
    print(f"smoke test against {c.endpoint}")

    code, _, body = c.call("GET", "/health", key="")
    check("/health (no key)", code == 200, f"engine {body and body['engine']['state']}")
    code, _, body = c.call("POST", analyze, {"base64Source": "AA=="}, key="")
    check("no key -> 401", code == 401, str(body)[:80])
    code, _, _ = c.call("POST", analyze, {"base64Source": "AA=="}, key="sk-nparse-" + "0" * 64)
    check("wrong key -> 401", code == 401)
    for method, path in [("POST", "/v1/chat/completions"), ("GET", "/v1/models"), ("GET", "/metrics"),
                         ("GET", "/documentintelligence/info"), ("GET", "/docs")]:
        code, _, _ = c.call(method, path, {} if method == "POST" else None)
        check(f"{method} {path} blocked", code == 404, f"HTTP {code} with a valid key")
    code, _, body = c.call("GET", f"/documentintelligence/documentModels?{API}")
    ids = sorted(m["modelId"] for m in (body or {}).get("value", []))
    check("List Models", code == 200 and {"prebuilt-layout", "prebuilt-read"} <= set(ids), ", ".join(ids))
    code, _, body = c.call("POST", f"/documentintelligence/documentModels/prebuilt-invoice:analyze?{API}", {"base64Source": "AA=="})
    check("unknown model -> 404 ModelNotFound", code == 404 and body["error"]["code"] == "ModelNotFound")
    code, _, body = c.call("POST", analyze, {"urlSource": "http://169.254.169.254/latest/meta-data"})
    check("urlSource refused (no SSRF)", code == 400 and "urlSource" in body["error"]["message"])
    code, _, body = c.call("POST", analyze, b"this is not a document", ctype="application/octet-stream")
    check("unreadable content -> 400 InvalidContent", code == 400 and body["error"]["code"] == "InvalidContent")

    pdf = minimal_pdf([(72, 54, 10, "Northwind Traders - Confidential"),
                       (72, 120, 26, "Annual Safety Review"),
                       (72, 170, 16, "Background"),
                       (72, 200, 12, "Incidents fell by a third after the new training programme started in March."),
                       (290, 760, 10, "Page 1 of 1")])
    t0 = time.time()
    code, headers, _ = c.call("POST", analyze, {"base64Source": base64.b64encode(pdf).decode()})
    loc = headers.get("operation-location", "")  # header names are case-insensitive
    check("analyze -> 202 + Operation-Location", code == 202 and "/analyzeResults/" in loc, loc)
    path = loc[len(c.endpoint):] if loc.startswith(c.endpoint) else loc[loc.index("/documentintelligence"):]
    seen = set()
    while True:
        code, _, res = c.call("GET", path)
        seen.add(res["status"])
        if res["status"] in ("succeeded", "failed"):
            break
        time.sleep(1)
    check("result succeeded", res["status"] == "succeeded", f"{time.time() - t0:.1f}s, statuses seen {sorted(seen)} {res.get('error', '')}")
    ar = res["analyzeResult"]
    roles = {p.get("role") for p in ar["paragraphs"]}
    page = ar["pages"][0]
    check("Azure envelope", {"status", "createdDateTime", "lastUpdatedDateTime", "analyzeResult"} <= set(res),
          f"apiVersion={ar['apiVersion']} modelId={ar['modelId']} contentFormat={ar['contentFormat']}")
    check("PDF page in inches", page["unit"] == "inch" and page["width"] == 8.5 and page["height"] == 11,
          f"{page['width']}x{page['height']} {page['unit']}")
    check("roles: title, sectionHeading, pageHeader, pageFooter", {"title", "sectionHeading", "pageHeader", "pageFooter"} <= roles,
          f"found {sorted(r for r in roles if r)}")
    check("markdown content", ar["content"].count("# Annual Safety Review") == 1 and "PageHeader=" in ar["content"],
          repr(ar["content"][:90]))
    print("all checks passed")


if __name__ == "__main__":
    main()
