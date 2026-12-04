#!/usr/bin/env bash
set -euo pipefail

GPU_ID="${1:?Usage: james-gpu-launcher.sh GPU_ID}"
ENV_FILE="/etc/james-assistant/gpu-${GPU_ID}.env"
[[ "$GPU_ID" =~ ^[0-9]+$ ]] || { echo "Invalid GPU ID" >&2; exit 2; }
[[ -r "$ENV_FILE" ]] || { echo "Missing $ENV_FILE" >&2; exit 1; }
source "$ENV_FILE"

: "${BACKEND:?Set BACKEND to cuda or vulkan}"
: "${MODEL_PATH:?Set MODEL_PATH}"
: "${PORT:?Set PORT}"
: "${VRAM_TOTAL_MIB:?Set VRAM_TOTAL_MIB}"
: "${MODEL_SIZE_MIB:?Set MODEL_SIZE_MIB}"

[[ "$BACKEND" == "cuda" || "$BACKEND" == "vulkan" ]] || { echo "BACKEND must be cuda or vulkan" >&2; exit 2; }
[[ "$PORT" =~ ^[0-9]+$ && "$VRAM_TOTAL_MIB" =~ ^[0-9]+$ && "$MODEL_SIZE_MIB" =~ ^[0-9]+$ ]] || {
  echo "PORT and VRAM/model sizes must be integers" >&2; exit 2;
}
(( VRAM_TOTAL_MIB > 0 && MODEL_SIZE_MIB * 100 <= VRAM_TOTAL_MIB * 70 )) || {
  echo "Model artifact exceeds the 70% VRAM budget" >&2; exit 1;
}
[[ -r "$MODEL_PATH" ]] || { echo "Model not readable: $MODEL_PATH" >&2; exit 1; }

args=(--model "$MODEL_PATH" --split-mode none -ngl 99 --host 127.0.0.1 --port "$PORT")
if [[ "$BACKEND" == "cuda" ]]; then
  export CUDA_VISIBLE_DEVICES="${CUDA_DEVICE_ID:-$GPU_ID}"
else
  args+=(--device "Vulkan${VULKAN_DEVICE_ID:-$GPU_ID}")
fi
exec /usr/local/bin/llama-server "${args[@]}"
