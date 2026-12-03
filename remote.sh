#!/usr/bin/env bash
# Fernzugriff von ueberall einrichten (Tailscale-VPN, fuer Privatnutzung kostenlos)
# Aufruf auf dem Pi:  sudo bash remote.sh
# Danach erreichst du Weboberflaeche und SSH ueber Handy-Netz oder fremdes WLAN,
# ohne Portfreigabe am Router.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Bitte mit sudo starten:  sudo bash remote.sh"; exit 1
fi

if ! command -v tailscale >/dev/null 2>&1; then
  echo "==> Tailscale installieren"
  curl -fsSL https://tailscale.com/install.sh | sh
fi

systemctl enable --now tailscaled

echo
echo "==> Gleich erscheint ein Link. Diesen am Handy oder PC oeffnen und mit"
echo "    demselben Konto anmelden, das du auch in der Tailscale-App benutzt."
echo
tailscale up --ssh --hostname=fiat-bms

IP=$(tailscale ip -4 | head -1)
echo
echo "Fertig. Mit der Tailscale-App am Handy (gleiches Konto) erreichst du von ueberall:"
echo "   Weboberflaeche:  http://fiat-bms:8080   oder   http://$IP:8080"
echo "   SSH:             ssh $(logname 2>/dev/null || echo "${SUDO_USER:-pi}")@fiat-bms"
