#!/usr/bin/env bash
# Weiteres WLAN eintragen, z. B. den Handy-Hotspot oder das Garagen-WLAN.
# Der Pi muss dafuer NICHT in Reichweite sein.
# Aufruf:  sudo bash wlan-add.sh "WLAN-NAME" "PASSWORT" [Prioritaet]
# Hoehere Prioritaet wird bevorzugt, wenn mehrere WLANs in Reichweite sind
# (Vorschlag: Heim-WLAN 20, Handy-Hotspot 10).
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Bitte mit sudo starten"; exit 1
fi
if [ $# -lt 2 ]; then
  echo "Aufruf: sudo bash wlan-add.sh \"WLAN-NAME\" \"PASSWORT\" [Prioritaet]"; exit 1
fi

NAME="$1"; PASS="$2"; PRIO="${3:-10}"
nmcli connection delete "$NAME" >/dev/null 2>&1 || true
nmcli connection add type wifi con-name "$NAME" ssid "$NAME" \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PASS" \
  connection.autoconnect yes connection.autoconnect-priority "$PRIO" >/dev/null
echo "WLAN \"$NAME\" eingetragen (Prioritaet $PRIO). Gespeicherte WLANs:"
nmcli -f NAME,TYPE,AUTOCONNECT-PRIORITY connection show | grep -i wifi || true
