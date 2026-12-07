"""The Nemotron Parse models this service can run, and which ones this deployment enables.

PARSE_MODELS (comma-separated catalog keys) picks the enabled models; DEFAULT_PARSE_MODEL is the one behind
Azure's prebuilt-layout / prebuilt-read model IDs. Clients pick a specific model by using its key as the
Azure modelId (e.g. POST .../documentModels/nemotron-parse-3.5:analyze). Each enabled model runs in its own
vLLM process with its own idle timer.
"""
import json
import os
from dataclasses import dataclass, field

HF_HOME = os.environ.get("HF_HOME", "/hf")


def snapshot_dir(hf_id: str, revision: str) -> str:
    return os.path.join(HF_HOME, "hub", "models--" + hf_id.replace("/", "--"), "snapshots", revision)


@dataclass(frozen=True)
class ModelSpec:
    key: str                      # Azure modelId that selects this model, and vLLM's served model name
    hf_id: str
    revision: str
    port: int                     # vLLM port inside the container
    description: str
    prompts: dict                 # "default" and "text_in_pic" task prompts
    vllm_args: tuple = field(default_factory=tuple)

    @property
    def snapshot(self) -> str:
        return snapshot_dir(self.hf_id, self.revision)


def _catalog() -> dict[str, ModelSpec]:
    prompts = {"default": "</s><s><predict_bbox><predict_classes><output_markdown><predict_no_text_in_pic>",
               "text_in_pic": "</s><s><predict_bbox><predict_classes><output_markdown><predict_text_in_pic>"}
    np20 = ModelSpec(
        key="nemotron-parse-2.0", hf_id="nvidia/NVIDIA-Nemotron-Parse-2.0",
        revision=os.environ.get("MODEL_REVISION_2_0", ""), port=8100,
        description="NVIDIA Nemotron Parse 2.0 (0.9B): OCR, layout, tables, charts, reading order.",
        prompts=prompts,
    )
    rev35 = os.environ.get("MODEL_REVISION_3_5", "")
    spec_tokens = int(os.environ.get("NP35_SPECULATIVE_TOKENS", "32"))  # 8, 16 or 32 per NVIDIA; 0 = off
    args35 = ()
    if spec_tokens > 0:
        args35 = ("--speculative-config", json.dumps({
            "method": "dflash", "model": os.path.join(snapshot_dir("nvidia/Nemotron-3.5-Parse", rev35), "dflash2"),
            "num_speculative_tokens": spec_tokens}))
    np35 = ModelSpec(
        key="nemotron-parse-3.5", hf_id="nvidia/Nemotron-3.5-Parse", revision=rev35, port=8101,
        description="NVIDIA Nemotron 3.5 Parse (0.63B) with DFlash2 speculative decoding.",
        prompts=prompts,  # same task tokens; NVIDIA's 3.5 default is the text_in_pic variant
        vllm_args=args35,
    )
    return {m.key: m for m in (np20, np35)}


CATALOG = _catalog()
ENABLED = [k.strip() for k in os.environ.get("PARSE_MODELS", "nemotron-parse-2.0").split(",") if k.strip()]
DEFAULT = os.environ.get("DEFAULT_PARSE_MODEL", ENABLED[0] if ENABLED else "nemotron-parse-2.0")

for _k in ENABLED:
    if _k not in CATALOG:
        raise SystemExit(f"PARSE_MODELS: unknown model {_k!r}; choose from {', '.join(CATALOG)}")
    if not CATALOG[_k].revision:
        raise SystemExit(f"{_k} is enabled but its MODEL_REVISION_* is not set")
if DEFAULT not in ENABLED:
    raise SystemExit(f"DEFAULT_PARSE_MODEL {DEFAULT!r} is not in PARSE_MODELS {ENABLED}")

# Azure modelId -> (catalog key, layout?). prebuilt-* use the default model; a catalog key picks that model.
MODEL_IDS: dict[str, tuple[str, bool]] = {"prebuilt-layout": (DEFAULT, True), "prebuilt-read": (DEFAULT, False)}
MODEL_IDS.update({k: (k, True) for k in ENABLED})
