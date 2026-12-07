#!/usr/bin/env bash
# Download the pinned revision of every model in PARSE_MODELS into HF_HOME_DIR, owned by you (runs the container
# as your uid). Skips training-only heads and benchmark artifacts, which inference never loads. Re-running is cheap.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
ensure_docker "$@"
load_env

mkdir -p "$HF_HOME_DIR"
for model in $(enabled_models); do
  read -r MODEL_ID MODEL_REVISION <<<"$(model_ref "$model")"
  export MODEL_ID MODEL_REVISION
  log "downloading $model ($MODEL_ID@${MODEL_REVISION:0:12}) into $HF_HOME_DIR"
  docker run --rm \
    --user "$(id -u):$(id -g)" \
    -e HOME=/tmp -e HF_HOME=/hf -e MODEL_ID -e MODEL_REVISION \
    -v "$HF_HOME_DIR:/hf" \
    --entrypoint python3 "$VLLM_IMAGE" -c '
import os
from huggingface_hub import snapshot_download
print(snapshot_download(os.environ["MODEL_ID"], revision=os.environ["MODEL_REVISION"],
                        ignore_patterns=["*.extra", "reference/*", "assets/*", "dflash2/performance/*"]))
'
  snap="$(snapshot_dir "$model")"
  for f in config.json model.safetensors tokenizer.json postprocessing.py; do
    [[ -e "$snap/$f" ]] || die "download incomplete: $snap/$f missing"
  done
  log "ok: $model, $(du -shL "$snap" | cut -f1) at $snap"
done
