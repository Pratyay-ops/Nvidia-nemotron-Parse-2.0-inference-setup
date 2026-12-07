#!/usr/bin/env bash
# Run scripts/smoke_test.py through the proxy with the local "ops" client key.
# Extra args pass through, e.g. scripts/smoke-test.sh --endpoint https://<node>.<tailnet>.ts.net:8443
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
load_env
DOCPARSE_KEY="$("$REPO_ROOT/scripts/keys.sh" show ops)" || die "no 'ops' client key; run scripts/up.sh first"
export DOCPARSE_KEY
args=("$@")
[[ " ${args[*]} " == *" --endpoint "* ]] || args=(--endpoint "$(local_base_url)" "${args[@]}")
exec python3 -I "$REPO_ROOT/scripts/smoke_test.py" "${args[@]}"
