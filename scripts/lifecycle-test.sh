#!/usr/bin/env bash
# Prove the idle lifecycle end to end, with a ~1-minute idle limit instead of ENGINE_IDLE_HOURS:
#   1. the model unloads by itself (its memory is freed); /health doesn't wake it
#   2. a request after that gets its 202 at once, reports "running" while the model restarts, then succeeds
#   3. the configured ENGINE_IDLE_HOURS is restored
# Takes ~4 minutes. The service restarts twice (it's unavailable for a few seconds each time).
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
ensure_docker "$@"
load_env
url="$(local_base_url)"
KEY="$("$REPO_ROOT/scripts/keys.sh" show ops)"
engine() { curl -fsS -m 5 "$url/health" | python3 -I -c 'import json,sys; e=json.load(sys.stdin)["engine"]; print(e["state"], e["starts"])'; }
vllm_mib() { nvidia-smi --query-compute-apps=pid,used_memory --format=csv,noheader,nounits | while IFS=', ' read -r pid mib; do
  [[ "$(cat /proc/"$pid"/cgroup 2>/dev/null)" == *"$(docker inspect -f '{{.Id}}' nemotron-docparse)"* ]] && echo "$mib"; done | paste -sd+ | bc 2>/dev/null || echo 0; }
restore() { log "restoring ENGINE_IDLE_HOURS=${ENGINE_IDLE_HOURS}"; compose up -d --no-deps docparse >/dev/null 2>&1; }
trap restore EXIT

log "1) recreating docparse with a 0.02 h (72 s) idle limit"
ENGINE_IDLE_HOURS=0.02 compose up -d --no-deps docparse >/dev/null 2>&1
until [[ "$(engine 2>/dev/null)" == running* ]]; do sleep 3; done
log "   model loaded: $(vllm_mib) MiB in use by the model"
log "   waiting for the idle shutdown (checked every 60 s)..."
until [[ "$(engine 2>/dev/null)" == stopped* ]]; do curl -s -o /dev/null "$url/health"; sleep 5; done
sleep 3
log "   model unloaded: $(vllm_mib) MiB in use by the model (health checks kept polling and didn't wake it)"

log "2) analyze request while the model is down"
pdf="$(python3 -I -c '
import importlib.util, base64, sys
s = importlib.util.spec_from_file_location("st", sys.argv[1]); m = importlib.util.module_from_spec(s); s.loader.exec_module(m)
print(base64.b64encode(m.minimal_pdf([(72, 120, 24, "Lifecycle test"), (72, 170, 12, "Requests after an idle shutdown wait for the restart.")])).decode())' \
  "$REPO_ROOT/scripts/smoke_test.py")"
t0=$SECONDS
loc="$(curl -sS -D - -o /dev/null -H "Ocp-Apim-Subscription-Key: $KEY" -H "Content-Type: application/json" \
  -d "{\"base64Source\": \"$pdf\"}" "$url/documentintelligence/documentModels/prebuilt-layout:analyze?api-version=2024-11-30" |
  tr -d '\r' | sed -n 's/^operation-location: //Ip')"
[[ -n "$loc" ]] || die "no Operation-Location returned"
log "   202 after $(( SECONDS - t0 )) s; polling"
seen=""
while :; do
  status="$(curl -fsS -H "Ocp-Apim-Subscription-Key: $KEY" "$loc" | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["status"])')"
  [[ " $seen " == *" $status "* ]] || seen="$seen $status"
  [[ "$status" == succeeded || "$status" == failed ]] && break
  sleep 2
done
log "   result: $status after $(( SECONDS - t0 )) s (statuses seen:$seen); model now $(engine), $(vllm_mib) MiB"
[[ "$status" == succeeded ]] || die "request failed after the restart"
