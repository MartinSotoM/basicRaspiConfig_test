#!/usr/bin/env bash
set -euo pipefail

USER_NAME="${SUDO_USER:-$USER}"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_PY="$APP_DIR/.venv/bin/python"

sudo apt update
sudo apt install -y openssl dnsmasq-base

sudo tee /etc/sudoers.d/sqc-labsens > /dev/null <<EOF
$USER_NAME ALL=(root) NOPASSWD: /usr/sbin/reboot, /usr/sbin/shutdown, /usr/bin/nmcli
EOF
sudo chmod 440 /etc/sudoers.d/sqc-labsens

sudo tee /etc/systemd/system/sqc-labsens.service > /dev/null <<EOF
[Unit]
Description=SQC LabSens Camera Web Controller
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER_NAME
WorkingDirectory=$APP_DIR
Environment="PYTHONUNBUFFERED=1"
Environment="SQC_HTTPS=1"
ExecStart=$VENV_PY $APP_DIR/app_labsens.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable sqc-labsens.service
sudo systemctl restart sqc-labsens.service
sudo systemctl status sqc-labsens.service --no-pager -l