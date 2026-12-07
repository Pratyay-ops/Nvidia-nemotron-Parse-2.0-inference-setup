#!/usr/bin/env bash
# Isolated capability tests (OCR, layout, tables, charts, handwriting, spatial grounding, reading order)
# through Microsoft's Azure Document Intelligence SDK, against this service. Results go to results/capabilities/.
#   scripts/capability-test.sh                     # local endpoint
#   scripts/capability-test.sh https://<node>.<tailnet>.ts.net:8443
#   scripts/capability-test.sh "" nemotron-parse-3.5   # a specific model (default: prebuilt-layout)
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
load_env
endpoint="${1:-$(local_base_url)}"
model="${2:-prebuilt-layout}"
venv="$REPO_ROOT/.venv-tests"
fixtures="$REPO_ROOT/results/fixtures"
out="$REPO_ROOT/results/capabilities/$(date +%Y%m%d-%H%M%S)-$model"

if [[ ! -x "$venv/bin/python" ]]; then
  log "creating $venv"
  python3 -m venv "$venv"
fi
"$venv/bin/pip" install -q -r "$REPO_ROOT/tests/requirements.txt"

# Third-party test documents, pinned by commit and checked by SHA-256 (not committed to this repo):
#   Azure-Samples/cognitive-services-sample-data-files (MIT): a real whiteboard photo and a mixed form
#   google/fonts Caveat (SIL OFL 1.1): handwriting-style font for a synthetic note with exact ground truth
mkdir -p "$fixtures"
fetch() {  # url file sha256
  if [[ ! -f "$fixtures/$2" ]] || ! echo "$3  $fixtures/$2" | sha256sum -c --quiet - 2>/dev/null; then
    curl -sfL -o "$fixtures/$2" "$1"
    echo "$3  $fixtures/$2" | sha256sum -c --quiet - || die "checksum mismatch for $2"
  fi
}
AZ=https://raw.githubusercontent.com/Azure-Samples/cognitive-services-sample-data-files/65af3b93cab5f45c76594f3265210646d4b3809e/ComputerVision/Images
fetch "$AZ/handwritten_text.jpg" handwritten_text.jpg cafe17111f6a496a5dc976804f33ecff2e66a2375a8e06f3c67f1ea7588a3e23
fetch "$AZ/printed_handwritten.pdf" printed_handwritten.pdf fca76e789dcec63ac9385505bdba9aef2e6aa309863139dd01dbfa576adf3deb
fetch "https://raw.githubusercontent.com/google/fonts/82823f5bc3fb17ba48b58c0b66dadfe4bb546fa9/ofl/caveat/Caveat%5Bwght%5D.ttf" \
  Caveat.ttf 0bdb6b660482d31531b3945849fba5916b3ef8695da7024a9e6b9ee3c4157988

DOCPARSE_KEY="$("$REPO_ROOT/scripts/keys.sh" show ops)" || die "no 'ops' client key; run scripts/up.sh first"
export DOCPARSE_KEY
log "running capability tests against $endpoint, model $model"
"$venv/bin/python" "$REPO_ROOT/tests/capability_test.py" --endpoint "$endpoint" --fixtures "$fixtures" --out "$out" --model "$model"
