#!/usr/bin/env bash
# Build and start the stack, or apply .env / code changes (only changed services restart).
# First run: creates .env and the secrets. Every run: build, memory check, compose up, wait until ready.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
ensure_docker "$@"

if [[ ! -f "$ENV_FILE" ]]; then
  cp "$REPO_ROOT/.env.example" "$ENV_FILE"
  log "created .env from .env.example"
fi
load_env

# --- Secrets (outside the repo, mode 700/600) --------------------------------------------------
mkdir -p "$SECRETS_DIR/nginx"
chmod 700 "$SECRETS_DIR" "$SECRETS_DIR/nginx"
if [[ ! -f "$SECRETS_DIR/nginx/clients.map" ]]; then
  (umask 077 && printf '# Per-client API keys, managed by scripts/keys.sh. Format: "<key>" <name>;\n' \
    > "$SECRETS_DIR/nginx/clients.map")
fi
# The local "ops" client is what smoke-test.sh and the capability tests use.
if ! grep -q '" ops;' "$SECRETS_DIR/nginx/clients.map"; then
  KEYS_NO_RELOAD=1 KEYS_QUIET=1 "$REPO_ROOT/scripts/keys.sh" add ops
  log "created the local 'ops' client key"
fi

for model in $(enabled_models); do
  snap="$(snapshot_dir "$model")"
  [[ -e "$snap/model.safetensors" ]] || die "$model not found at $snap. Run scripts/download-model.sh"
done
mkdir -p "$VLLM_CACHE_DIR"

# --- Unified-memory check: vLLM takes GPU_MEMORY_UTILIZATION x total memory when the model loads -----------
if [[ "$(docker inspect -f '{{.State.Running}}' nemotron-docparse 2>/dev/null || true)" != "true" ]]; then
  meminfo() { awk -v k="$1:" '$1 == k {print int($2 / 1048576)}' /proc/meminfo; }  # GiB
  n_models=$(enabled_models | wc -l)
  need=$(awk -v u="$GPU_MEMORY_UTILIZATION" -v t="$(meminfo MemTotal)" -v n="$n_models" 'BEGIN {print int(n * u * t + 0.999)}')
  avail=$(meminfo MemAvailable)
  log "memory: available ${avail} GiB; ${n_models} model(s) need ${need} GiB while loaded"
  (( avail >= need + 4 )) || die "only ${avail} GiB available; lower GPU_MEMORY_UTILIZATION or free memory first"
fi

log "building the service image (cached when nothing changed)"
compose build --quiet docparse
compose up -d

# Bind-mounted files are read only when their container starts (nginx renders its templates then), and compose
# doesn't notice when they change. Restart the proxy if a template is newer than its start time.
started="$(date -d "$(docker inspect -f '{{.State.StartedAt}}' nemotron-proxy)" +%s)"
if (( $(stat -c %Y "$REPO_ROOT"/nginx/*.template | sort -n | tail -1) > started )); then
  log "nginx templates changed; restarting the proxy"
  docker restart nemotron-proxy >/dev/null
fi

# --- Wait until the API answers, and the model too when it loads at boot ----------------------------------
url="$(local_base_url)"
deadline=$(( SECONDS + 15 * 60 ))
want_engine="${ENGINE_START_ON_BOOT:-true}"
# Restart counts are lifetime totals, so compare against where they stood before waiting.
declare -A base_restarts
for c in nemotron-docparse nemotron-proxy; do
  base_restarts[$c]="$(docker inspect -f '{{.RestartCount}}' "$c" 2>/dev/null || echo 0)"
done
until health="$(curl -fsS -m 5 "$url/health" 2>/dev/null)" &&
  { [[ "$want_engine" != "true" ]] || grep -q '"state":"running"' <<<"$health"; }; do
  for c in nemotron-docparse nemotron-proxy; do
    status="$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null || echo missing)"
    restarts="$(docker inspect -f '{{.RestartCount}}' "$c" 2>/dev/null || echo 0)"
    if [[ "$status" != running ]] || (( restarts > ${base_restarts[$c]} )); then
      docker logs --tail 60 "$c" 2>&1 || true
      die "$c is not healthy ($status, restarted $(( restarts - ${base_restarts[$c]} )) times while waiting); logs above"
    fi
  done
  (( SECONDS < deadline )) || die "not ready after 15 min; see: docker logs nemotron-docparse"
  sleep 5
done
log "ready after ${SECONDS}s: $(python3 -I -c 'import json,sys; e=json.loads(sys.argv[1])["engine"]; print("model", e["state"])' "$health")"
cat <<EOF

  Azure endpoint  : $url     (Document Intelligence v4.0)
  Models          : $(enabled_models | paste -sd, ) (default $DEFAULT_PARSE_MODEL behind prebuilt-layout / prebuilt-read)
  Analyze         : POST $url/documentintelligence/documentModels/prebuilt-layout:analyze?api-version=2024-11-30
  Client keys     : scripts/keys.sh add <name>   (send as Ocp-Apim-Subscription-Key)
  Smoke test      : scripts/smoke-test.sh
EOF
if [[ "${PUBLIC_ACCESS:-none}" == "tailscale-funnel" ]]; then
  echo
  "$REPO_ROOT/scripts/funnel.sh" status || true
fi
