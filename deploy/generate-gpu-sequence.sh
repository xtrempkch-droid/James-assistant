#!/usr/bin/env bash
set -euo pipefail

# Generate per-instance systemd drop-ins for sequential GPU startup.
# Usage: sudo deploy/generate-gpu-sequence.sh 4
GPU_COUNT="${1:?Usage: generate-gpu-sequence.sh GPU_COUNT}"
OUTPUT_DIR="${OUTPUT_DIR:-/etc/systemd/system}"

[[ "$GPU_COUNT" =~ ^[0-9]+$ ]] || { echo "GPU_COUNT must be a non-negative integer" >&2; exit 2; }
(( GPU_COUNT >= 1 )) || { echo "GPU_COUNT must be at least 1" >&2; exit 2; }

install -d -m 0755 "$OUTPUT_DIR"
for (( i=1; i<GPU_COUNT; i++)); do
  previous=$((i-1))
  dir="$OUTPUT_DIR/james-gpu@$i.service.d"
  install -d -m 0755 "$dir"
  cat > "$dir/sequence.conf" <<EOF
[Unit]
# GPU $i starts only after GPU $previous is ready.
Wants=james-gpu@$previous.service
Requires=james-gpu@$previous.service
After=james-gpu@$previous.service
EOF
done

cat <<EOF
Generated sequential GPU dependencies for 0 through $((GPU_COUNT-1)).
Run: systemctl daemon-reload
EOF
