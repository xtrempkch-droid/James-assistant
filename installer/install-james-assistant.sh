#!/usr/bin/env bash
set -Eeuo pipefail

# Install/inject James Assistant onto an existing Debian Server installation.
# Run from the extracted/cloned project root as root:
#   sudo bash installer/install-james-assistant.sh [--with-audio]

WITH_AUDIO=0
if [[ "${1:-}" == "--with-audio" ]]; then WITH_AUDIO=1; elif [[ $# -gt 0 ]]; then echo "Usage: $0 [--with-audio]" >&2; exit 2; fi
[[ "$EUID" -eq 0 ]] || { echo "Run with sudo: sudo bash $0 [--with-audio]" >&2; exit 1; }
[[ -f /etc/debian_version ]] && command -v systemctl >/dev/null || { echo "Debian with systemd is required." >&2; exit 1; }

SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL_DIR=/opt/james-assistant
SERVICE_USER=james

if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir /var/lib/james --shell /usr/sbin/nologin "$SERVICE_USER"
fi
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends ca-certificates curl openssh-server python3 python3-pip python3-venv rsync util-linux

install -d -o root -g "$SERVICE_USER" -m 0750 "$INSTALL_DIR"
rsync -a --delete \
  --exclude='/.git/' --exclude='/.venv/' --exclude='/models/***' \
  --exclude='/firmware/esp32_satellite/src/satellite_config.h' \
  "$SOURCE_DIR/" "$INSTALL_DIR/"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0750 \
  "$INSTALL_DIR/models/llm" "$INSTALL_DIR/models/stt" "$INSTALL_DIR/models/tts" "$INSTALL_DIR/models/wakeword"
chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR"

runuser -u "$SERVICE_USER" -- python3 -m venv "$INSTALL_DIR/.venv"
runuser -u "$SERVICE_USER" -- "$INSTALL_DIR/.venv/bin/pip" install -r "$INSTALL_DIR/hub/requirements.txt"
if (( WITH_AUDIO )); then
  runuser -u "$SERVICE_USER" -- "$INSTALL_DIR/.venv/bin/pip" install -r "$INSTALL_DIR/audio/requirements.txt"
fi

# Generate unique keys for untouched placeholders. Preserve generated keys on rerun.
"$INSTALL_DIR/.venv/bin/python" - "$INSTALL_DIR/config/assistant.yaml" <<'PY'
import secrets
import sys
from pathlib import Path
import yaml
path = Path(sys.argv[1])
config = yaml.safe_load(path.read_text(encoding="utf-8"))
terminals = config.get("hub", {}).get("terminals", [])
if not terminals:
    raise SystemExit("No hub.terminals configured")
for terminal in terminals:
    key = terminal.get("api_key", "")
    if not isinstance(key, str) or key.startswith("REPLACE_") or len(key) < 24:
        terminal["api_key"] = secrets.token_urlsafe(32)
path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True), encoding="utf-8")
PY
chown "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR/config/assistant.yaml"
chmod 0640 "$INSTALL_DIR/config/assistant.yaml"

AUDIO_DIR="$("$INSTALL_DIR/.venv/bin/python" -c 'import yaml; print(yaml.safe_load(open("'"$INSTALL_DIR"'/config/assistant.yaml"))["assistant"]["audio_tmp_dir"])')"
[[ "$AUDIO_DIR" == /tmp/* ]] || { echo "Refusing audio path outside /tmp: $AUDIO_DIR" >&2; exit 1; }
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 1777 "$AUDIO_DIR"
if ! awk -v p="$AUDIO_DIR" '$2 == p { found=1 } END { exit !found }' /etc/fstab; then
  cp -a /etc/fstab "/etc/fstab.james-assistant.$(date +%Y%m%d%H%M%S).bak"
  printf 'tmpfs\t%s\ttmpfs\trw,nosuid,nodev,noexec,relatime,size=512M,mode=1777\t0\t0\n' "$AUDIO_DIR" >> /etc/fstab
fi
mountpoint -q "$AUDIO_DIR" || mount "$AUDIO_DIR"
[[ "$(findmnt -n -o FSTYPE --target "$AUDIO_DIR")" == tmpfs ]] || { echo "Audio directory is not tmpfs." >&2; exit 1; }

install -m 0644 "$INSTALL_DIR/deploy/sysctl-james-cache.conf" /etc/sysctl.d/99-james-assistant-cache.conf
sysctl --system >/dev/null
install -m 0644 "$INSTALL_DIR"/deploy/systemd/*.service /etc/systemd/system/
install -m 0644 "$INSTALL_DIR"/deploy/systemd/*.slice /etc/systemd/system/
install -d -m 0755 /etc/james-assistant
systemctl enable --now ssh
systemctl daemon-reload
systemctl enable james-hub.service
systemctl start james-hub.service

cat <<EOF

James Assistant base provisioning complete.
Project directory: $INSTALL_DIR
Audio mount: $AUDIO_DIR ($(findmnt -n -o FSTYPE --target "$AUDIO_DIR"))
Hub state: $(systemctl is-active james-hub.service || true)

SSH keys/configuration are managed by the Debian administrator account.
Next: configure /opt/james-assistant/config/assistant.yaml and install model weights
via scp. See installer/README.md. No GPU drivers or model weights were installed.
EOF
