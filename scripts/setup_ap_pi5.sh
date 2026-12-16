#!/usr/bin/env bash
set -euo pipefail

CON_NAME="SQC-Hotspot"
SSID="SQC-LabSens"
PASS="sqc_blubo"
IP_CIDR="192.168.50.1/24"

sudo apt update
sudo apt install -y dnsmasq-base

sudo nmcli connection delete "$CON_NAME" 2>/dev/null || true

sudo nmcli connection add type wifi ifname wlan0 con-name "$CON_NAME" autoconnect yes ssid "$SSID"
sudo nmcli connection modify "$CON_NAME" \
  802-11-wireless.mode ap \
  802-11-wireless.band bg \
  802-11-wireless-security.key-mgmt wpa-psk \
  802-11-wireless-security.psk "$PASS" \
  ipv4.method shared \
  ipv4.addresses "$IP_CIDR" \
  ipv6.method ignore \
  connection.autoconnect-priority -10

echo "OK: Hotspot '$SSID' listo en $IP_CIDR (clave: $PASS)."
echo "Se activara solo cuando no exista un Wi-Fi conocido."
echo "Para forzarlo manualmente: sudo nmcli connection up $CON_NAME"