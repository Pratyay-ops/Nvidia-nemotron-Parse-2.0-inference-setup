#!/usr/bin/env bash
# Public HTTPS through this host's Tailscale Funnel (free Personal plan; outbound-only; TLS ends on this box).
#   scripts/funnel.sh enable    publish the proxy's Funnel listener at https://<node>.<tailnet>.ts.net:FUNNEL_HTTPS_PORT
#   scripts/funnel.sh disable   stop publishing (only this port; other Funnel ports on the node are untouched)
#   scripts/funnel.sh status    node, public endpoint and what Funnel is serving
#   scripts/funnel.sh url       print just the public Azure endpoint for clients
#
# Funnel serves on ports 443, 8443 and 10000 only. 443 may already be used by another service on this node
# (e.g. the Inkling endpoint), so this one defaults to 8443.
# One-time setup on the host (needs sudo once), if not done already:
#   sudo tailscale login && sudo tailscale set --operator=$USER
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
load_env
command -v tailscale >/dev/null || die "tailscale is not installed on this host (https://tailscale.com/download/linux)"
port="${FUNNEL_PORT:-8011}"
https_port="${FUNNEL_HTTPS_PORT:-8443}"

backend_state() { tailscale status --json 2>/dev/null | python3 -I -c 'import json,sys; print(json.load(sys.stdin).get("BackendState",""))' || true; }
dns_name() { tailscale status --json | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))'; }
need_running() { [[ "$(backend_state)" == "Running" ]] || die "Tailscale is not signed in on this host: sudo tailscale login"; }
endpoint() { printf 'https://%s%s' "$(dns_name)" "$( [[ "$https_port" == 443 ]] || printf ':%s' "$https_port")"; }

case "${1:-status}" in
  enable)
    need_running
    curl -s -o /dev/null -m 3 "http://127.0.0.1:$port/health" ||
      die "nothing answers on 127.0.0.1:$port; start the stack first (scripts/up.sh)"
    log "publishing http://127.0.0.1:$port at $(endpoint) (if asked, open the link to enable Funnel)"
    out="$(mktemp)"
    trap 'rm -f "$out"' EXIT
    if ! tailscale funnel --bg --yes --https="$https_port" "http://127.0.0.1:$port" 2>&1 | tee "$out"; then
      if grep -qiE "access denied|permission|operator" "$out"; then
        die "this user can't manage Tailscale yet. Run once: sudo tailscale set --operator=\$USER"
      fi
      die "tailscale funnel failed (output above)"
    fi
    log "public Azure endpoint: $(endpoint)"
    ;;
  disable)
    need_running
    tailscale funnel --https="$https_port" off
    log "Funnel off for port $https_port"
    ;;
  status)
    need_running
    log "public Azure endpoint: $(endpoint)"
    tailscale funnel status 2>&1 | sed 's/^/  /'
    ;;
  url)
    need_running
    endpoint
    echo
    ;;
  *) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
