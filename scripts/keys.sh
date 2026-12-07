#!/usr/bin/env bash
# Manage client API keys, Azure style: every client has two keys (Key 1 and Key 2), both valid, so a key can be
# regenerated while the client switches to the other one: no downtime. Changes apply immediately (nginx reload).
#
#   scripts/keys.sh add NAME          create a client with Key 1 and Key 2; prints the endpoint and both keys
#   scripts/keys.sh rotate NAME [1|2] regenerate one key (default 1); the other keeps working
#   scripts/keys.sh revoke NAME       delete both of a client's keys
#   scripts/keys.sh list              clients, key creation times and fingerprints (no keys)
#   scripts/keys.sh show NAME [1|2]   print a key (default 1)
#
# Keys are 256-bit random, prefixed "sk-nparse-" so secret scanners can spot leaks. Clients send one as
# Ocp-Apim-Subscription-Key (as Azure SDKs do) or Authorization: Bearer. They live in
# SECRETS_DIR/nginx/clients.map (mode 600), which nginx needs in plaintext to compare against.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

usage() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
cmd="${1:-}"
name="${2:-}"
slot="${3:-1}"
[[ -n "$cmd" ]] || usage
case "$cmd" in add | rotate | revoke) ensure_docker "$@" ;; esac
load_env

map="$SECRETS_DIR/nginx/clients.map"
[[ -f "$map" ]] || die "$map not found. Run scripts/up.sh once to create it"

need_name() {
  [[ "$name" =~ ^[a-z0-9][a-z0-9_-]{0,31}$ ]] || die "NAME must be 1-32 chars of a-z, 0-9, _ or - (got '$name')"
}
need_slot() { [[ "$slot" == 1 || "$slot" == 2 ]] || die "key slot must be 1 or 2 (got '$slot')"; }
# Map lines: "sk-nparse-<hex>" NAME; # key1 created <time>   (lines without "keyN" predate two-key support: Key 1)
line_re() { printf '^"sk-nparse-[0-9a-f]{64}" %s; # %screated ' "$1" "$( [[ "$2" == 1 ]] && echo '(key1 )?' || echo 'key2 ')"; }
has_client() { grep -qE "^\"sk-nparse-[0-9a-f]{64}\" $1;" "$map"; }
key_of() { grep -E "$(line_re "$1" "$2")" "$map" | sed -nE 's/^"(sk-nparse-[0-9a-f]{64})".*/\1/p' | head -1; }

# Write the map atomically (temp file + rename in the same directory nginx has mounted).
rewrite_map() {
  local tmp
  tmp="$(mktemp "$map.XXXXXX")"
  chmod 600 "$tmp"
  cat > "$tmp"
  mv -f "$tmp" "$map"
}

# Reload nginx, then confirm through the proxy that each KEY now gets its EXPECTED result: "ok" (auth passes:
# 404 for the probe's made-up result ID, or 503 while the service starts) or "denied" (401). `nginx -s reload`
# only sends a signal and new workers take a moment, so without this check a revoked key could briefly keep working.
# Usage: reload_proxy KEY EXPECTED [KEY EXPECTED ...]
reload_proxy() {
  [[ -n "${KEYS_NO_RELOAD:-}" ]] && return 0
  if [[ "$(docker inspect -f '{{.State.Running}}' nemotron-proxy 2>/dev/null || true)" != "true" ]]; then
    log "proxy not running; the change applies on next scripts/up.sh"
    return 0
  fi
  docker exec nemotron-proxy nginx -t -q
  docker exec nemotron-proxy nginx -s reload 2>/dev/null
  local key expected code i
  while (( $# >= 2 )); do
    key="$1" expected="$2"
    shift 2
    for i in $(seq 50); do
      code="$(curl -s -o /dev/null -m 2 -w '%{http_code}' -H "Ocp-Apim-Subscription-Key: $key" \
        "$(local_base_url)/documentintelligence/documentModels/prebuilt-layout/analyzeResults/00000000-0000-0000-0000-000000000000" || true)"
      case "$expected:$code" in ok:404 | ok:503 | denied:401) break ;; esac
      sleep 0.1
    done
    case "$expected:$code" in
      ok:404 | ok:503 | denied:401) ;;
      *) die "proxy reloaded but a key that should be $expected gets HTTP $code; check: docker logs nemotron-proxy" ;;
    esac
  done
  log "proxy reloaded; verified through the proxy"
}

new_line() {  # slot
  printf '"sk-nparse-%s" %s; # key%s created %s\n' "$(openssl rand -hex 32)" "$name" "$1" "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}

endpoint() {  # the public endpoint when Funnel serves this stack, else the local one
  local url status
  # Capture before matching: with pipefail, `status | grep -q` fails when grep exits early (SIGPIPE).
  url="$("$REPO_ROOT/scripts/funnel.sh" url 2>/dev/null)" && status="$(tailscale funnel status 2>/dev/null)" &&
    [[ "$status" == *":${FUNNEL_HTTPS_PORT:-8443}"* ]] && { echo "$url"; return; }
  local_base_url
}

keys_and_endpoint() {
  cat <<EOF
Keys and Endpoint for '$name' (Azure AI Document Intelligence compatible)
  Endpoint : $(endpoint)
  KEY 1    : $(key_of "$name" 1)
  KEY 2    : $(key_of "$name" 2)
  Header   : Ocp-Apim-Subscription-Key: <either key>
Store them in the client's secret store; this is the only time they're shown (\`keys.sh show $name 1|2\` prints one).
EOF
}

case "$cmd" in
  add)
    need_name
    has_client "$name" && die "client '$name' already exists (use rotate to regenerate a key)"
    { cat "$map"; new_line 1; new_line 2; } | rewrite_map
    reload_proxy "$(key_of "$name" 1)" ok "$(key_of "$name" 2)" ok
    [[ -n "${KEYS_QUIET:-}" ]] || keys_and_endpoint
    ;;
  rotate)
    need_name
    need_slot
    has_client "$name" || die "no client named '$name'"
    old_key="$(key_of "$name" "$slot")"
    other=$(( 3 - slot ))
    {
      if [[ -n "$old_key" ]]; then grep -vF "\"$old_key\"" "$map" || true; else cat "$map"; fi
      new_line "$slot"
    } | rewrite_map
    checks=("$(key_of "$name" "$slot")" ok)
    [[ -n "$old_key" ]] && checks+=("$old_key" denied)
    [[ -n "$(key_of "$name" "$other")" ]] && checks+=("$(key_of "$name" "$other")" ok)
    reload_proxy "${checks[@]}"
    printf 'new KEY %s for %s (the old KEY %s stopped working; KEY %s is unchanged):\n%s\n' \
      "$slot" "$name" "$slot" "$other" "$(key_of "$name" "$slot")"
    ;;
  revoke)
    need_name
    has_client "$name" || die "no client named '$name'"
    old=()
    for s in 1 2; do k="$(key_of "$name" "$s")"; [[ -n "$k" ]] && old+=("$k" denied); done
    { grep -vE "^\"sk-nparse-[0-9a-f]{64}\" $name;" "$map" || true; } | rewrite_map
    reload_proxy "${old[@]}"
    log "revoked '$name' (both keys)"
    ;;
  list)
    printf '%-20s %-6s %-22s %s\n' CLIENT KEY CREATED FINGERPRINT
    sed -nE 's/^"(sk-nparse-[0-9a-f]{64})" ([a-z0-9_-]+); # (key([12]) )?created (.*)$/\2 \4 \5 \1/p' "$map" |
      while read -r n s created key; do
        [[ "$s" =~ ^[12]$ ]] || { key="$created"; created="$s"; s=1; }
        printf '%-20s %-6s %-22s %s\n' "$n" "KEY $s" "$created" "$(printf '%s' "$key" | sha256sum | cut -c1-12)"
      done
    ;;
  show)
    need_name
    need_slot
    has_client "$name" || die "no client named '$name'"
    k="$(key_of "$name" "$slot")"
    [[ -n "$k" ]] || die "'$name' has no KEY $slot yet; create it with: scripts/keys.sh rotate $name $slot"
    echo "$k"
    ;;
  *) usage ;;
esac
