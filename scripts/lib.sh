# Shared helpers, sourced by the other scripts. Not executable on its own.
# shellcheck shell=bash

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO_ROOT/.env"

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

# Re-exec the calling script under `sg docker` when the user is in the docker group but this
# login session predates that (common on code-tunnel/SSH sessions started before `usermod -aG`).
# Usage: ensure_docker "$@"   (pass the script's own arguments)
ensure_docker() {
  docker info >/dev/null 2>&1 && return 0
  local me
  me="$(id -un)"
  if [[ -z "${INKLING_UNDER_SG:-}" ]] && getent group docker | cut -d: -f4 | tr ',' '\n' | grep -qx "$me"; then
    export INKLING_UNDER_SG=1
    exec sg docker -c "$(printf '%q ' "$0" "$@")"
  fi
  die "cannot reach the Docker daemon as $me. Run: sudo usermod -aG docker $me, then log in again"
}

# Load .env into the environment (it is also what compose interpolates).
load_env() {
  [[ -f "$ENV_FILE" ]] || die "$ENV_FILE not found. Run scripts/up.sh once, or: cp .env.example .env"
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
}

compose() { docker compose --project-directory "$REPO_ROOT" --env-file "$ENV_FILE" "$@"; }

# URL the host can use to reach the API (0.0.0.0 is not connectable).
local_base_url() {
  local host="${BIND_ADDRESS:-127.0.0.1}"
  [[ "$host" == "0.0.0.0" ]] && host=127.0.0.1
  printf 'http://%s:%s' "$host" "${PORT:-8000}"
}

# Catalog key -> "hf_id revision" (keep in sync with docker/app/models.py).
model_ref() {
  case "$1" in
    nemotron-parse-2.0) echo "nvidia/NVIDIA-Nemotron-Parse-2.0 $MODEL_REVISION_2_0" ;;
    nemotron-parse-3.5) echo "nvidia/Nemotron-3.5-Parse $MODEL_REVISION_3_5" ;;
    *) die "unknown model '$1' in PARSE_MODELS" ;;
  esac
}
enabled_models() { tr ',' '\n' <<<"${PARSE_MODELS:-nemotron-parse-2.0}" | sed 's/ //g' | grep .; }
snapshot_dir() {  # catalog key
  local id rev
  read -r id rev <<<"$(model_ref "$1")"
  printf '%s/hub/models--%s/snapshots/%s' "$HF_HOME_DIR" "${id//\//--}" "$rev"
}
