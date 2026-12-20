#!/usr/bin/env bash
set -euo pipefail

[[ ${EUID:-$(id -u)} -eq 0 ]] || { echo "Run as root." >&2; exit 1; }

for cmd in python3 systemctl docker openssl curl; do
  command -v "$cmd" >/dev/null 2>&1 || { echo "Missing required command: $cmd" >&2; exit 1; }
done

APP_DIR=/usr/local/lib/r515-diagnostics
STATE_DIR=/var/lib/r515-diagnostics
ENV_FILE=/etc/r515-diagnostics-api.env
API_USER=r515diag
API_GROUP=r515diag
BIND_ADDR=192.168.10.135
PORT=8765
SOURCE_REF=0da3b6dc94523085527faa3f4d6a61bc5aceeea9
RAW_BASE="https://raw.githubusercontent.com/DanielA9619/R515-Server/${SOURCE_REF}/diagnostics"
STAMP=$(date +%Y%m%d-%H%M%S)

install -d -m 0755 "$APP_DIR"
getent group "$API_GROUP" >/dev/null || groupadd --system "$API_GROUP"
id "$API_USER" >/dev/null 2>&1 || useradd --system --gid "$API_GROUP" --home-dir "$STATE_DIR" --no-create-home --shell /usr/sbin/nologin "$API_USER"
install -d -o root -g "$API_GROUP" -m 0750 "$STATE_DIR"

backup_if_exists() { [[ -e "$1" ]] && cp -a "$1" "$1.bak-$STAMP" || true; }
for p in "$APP_DIR/collector.py" "$APP_DIR/api.py"   /etc/systemd/system/r515-diagnostics-collector.service   /etc/systemd/system/r515-diagnostics-collector.timer   /etc/systemd/system/r515-diagnostics-deep.service   /etc/systemd/system/r515-diagnostics-deep.timer   /etc/systemd/system/r515-diagnostics-api.service; do
  backup_if_exists "$p"
done

curl --fail --silent --show-error --location "${RAW_BASE}/collector.py" -o "$APP_DIR/collector.py"
curl --fail --silent --show-error --location "${RAW_BASE}/api.py" -o "$APP_DIR/api.py"
chown root:root "$APP_DIR/collector.py" "$APP_DIR/api.py"
chmod 0750 "$APP_DIR/collector.py"
chmod 0755 "$APP_DIR/api.py"
python3 -m py_compile "$APP_DIR/collector.py" "$APP_DIR/api.py"

if [[ ! -f "$ENV_FILE" ]]; then
  TOKEN=$(openssl rand -hex 32)
  umask 027
  cat >"$ENV_FILE" <<EOF
R515_DIAG_BIND=$BIND_ADDR
R515_DIAG_PORT=$PORT
R515_DIAG_STATE=$STATE_DIR
R515_DIAG_TOKEN=$TOKEN
EOF
else
  grep -q '^R515_DIAG_TOKEN=' "$ENV_FILE" || {
    echo "Existing $ENV_FILE has no R515_DIAG_TOKEN; refusing to overwrite it." >&2
    exit 1
  }
fi
chown root:"$API_GROUP" "$ENV_FILE"
chmod 0640 "$ENV_FILE"

cat >/etc/systemd/system/r515-diagnostics-collector.service <<EOF
[Unit]
Description=R515 read-only diagnostics snapshot collector
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $APP_DIR/collector.py --snapshot
User=root
Group=root
Environment=R515_DIAG_STATE=$STATE_DIR
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true
UMask=0027
TimeoutStartSec=180
EOF

cat >/etc/systemd/system/r515-diagnostics-collector.timer <<'EOF'
[Unit]
Description=Collect R515 diagnostic snapshot every minute

[Timer]
OnBootSec=30s
OnUnitActiveSec=60s
AccuracySec=10s
Persistent=true
Unit=r515-diagnostics-collector.service

[Install]
WantedBy=timers.target
EOF

cat >/etc/systemd/system/r515-diagnostics-deep.service <<EOF
[Unit]
Description=R515 read-only deep diagnostics collector
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $APP_DIR/collector.py --deep
User=root
Group=root
Environment=R515_DIAG_STATE=$STATE_DIR
Nice=15
IOSchedulingClass=idle
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true
UMask=0027
TimeoutStartSec=300
EOF

cat >/etc/systemd/system/r515-diagnostics-deep.timer <<'EOF'
[Unit]
Description=Collect R515 deep diagnostic snapshot every 15 minutes

[Timer]
OnBootSec=2m
OnUnitActiveSec=15m
AccuracySec=1m
Persistent=true
Unit=r515-diagnostics-deep.service

[Install]
WantedBy=timers.target
EOF

cat >/etc/systemd/system/r515-diagnostics-api.service <<EOF
[Unit]
Description=R515 read-only diagnostics API
After=network-online.target r515-diagnostics-collector.service
Wants=network-online.target

[Service]
Type=simple
User=$API_USER
Group=$API_GROUP
EnvironmentFile=$ENV_FILE
ExecStart=/usr/bin/python3 $APP_DIR/api.py
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
ProtectClock=true
ProtectHostname=true
ProtectProc=invisible
ProcSubset=pid
RestrictSUIDSGID=true
RestrictNamespaces=true
LockPersonality=true
MemoryDenyWriteExecute=true
CapabilityBoundingSet=
AmbientCapabilities=
UMask=0077
ReadOnlyPaths=$STATE_DIR $ENV_FILE $APP_DIR

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now r515-diagnostics-collector.timer r515-diagnostics-deep.timer
systemctl start r515-diagnostics-collector.service
systemctl start r515-diagnostics-deep.service
systemctl enable --now r515-diagnostics-api.service

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

echo "=== API SERVICE ==="
systemctl --no-pager --full status r515-diagnostics-api.service | sed -n '1,12p'
echo "=== TIMERS ==="
systemctl list-timers --all --no-pager | grep -E 'r515-diagnostics-(collector|deep)' || true
echo "=== HEALTH ==="
curl --fail --silent --show-error "http://${R515_DIAG_BIND}:${R515_DIAG_PORT}/healthz"; echo
echo "=== AUTHENTICATED SUMMARY TEST ==="
curl --fail --silent --show-error -H "Authorization: Bearer ${R515_DIAG_TOKEN}" "http://${R515_DIAG_BIND}:${R515_DIAG_PORT}/v1/summary" |
python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps({"generated_at":d.get("generated_at"),"snapshot_age_seconds":d.get("snapshot_age_seconds"),"failed_systemd_units":d.get("failed_systemd_units"),"certificate":d.get("certificate")},indent=2))'

echo
echo "Installed R515 read-only diagnostics API."
echo "LAN/Tailscale-subnet URL: http://${R515_DIAG_BIND}:${R515_DIAG_PORT}"
echo "Bearer token is stored only on this server in: $ENV_FILE"
echo "To display it when you are ready to connect an agent:"
echo "  grep '^R515_DIAG_TOKEN=' $ENV_FILE"
echo "No public Caddy route was created. No write/remediation endpoint exists."
