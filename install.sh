#!/usr/bin/env bash
# Installiert den Fiat-BMS-Logger auf einem Raspberry Pi (Raspberry Pi OS Lite, Bookworm oder neuer)
# Aufruf im entpackten Ordner:  sudo bash install.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Bitte mit sudo starten:  sudo bash install.sh"; exit 1
fi

USER_NAME="${SUDO_USER:-pi}"
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/fiat-bms

echo "==> Pakete installieren (Python-Seriell-Bibliothek)"
apt-get update -qq
apt-get install -y -qq python3 python3-serial avahi-daemon python3-dbus python3-gi bluez >/dev/null

echo "==> Programm nach $DEST kopieren"
mkdir -p "$DEST/data"
cp "$SRC_DIR/bms_logger.py" "$SRC_DIR/bms_ble.py" "$SRC_DIR/bms_park.py" "$DEST/"
[ -f "$SRC_DIR/schutz.sh" ] && cp "$SRC_DIR/schutz.sh" "$DEST/"
[ -f "$SRC_DIR/update.sh" ] && cp "$SRC_DIR/update.sh" "$DEST/"
[ -f "$SRC_DIR/VERSION" ] && cp "$SRC_DIR/VERSION" "$DEST/"
cp -r "$SRC_DIR/web" "$DEST/"
if [ ! -f "$DEST/config.ini" ]; then
  cp "$SRC_DIR/config.ini" "$DEST/"
else
  echo "    vorhandene config.ini bleibt erhalten"
  # Abfragetakt 5 s -> 2 s (Entscheidung Timo 09.12.2026); nur den alten Standardwert umstellen
  if grep -q '^poll_interval *= *5 *$' "$DEST/config.ini"; then
    sed -i 's/^poll_interval *= *5 *$/poll_interval = 2/' "$DEST/config.ini"
    echo "    config.ini: poll_interval 5 -> 2 s"
  fi
  if ! grep -q '^\[park\]' "$DEST/config.ini"; then
    printf '\n[park]\n# Parkmodus: so lange (Sekunden) muss der Strom weg sein, bevor der Pi parkt.\n# Nach Aenderung:  sudo systemctl restart fiat-bms-park\ndebounce_s = 120\n' >> "$DEST/config.ini"
    echo "    config.ini: Abschnitt [park] ergaenzt (debounce_s = 120)"
  fi
fi
chown -R "$USER_NAME":"$USER_NAME" "$DEST"

echo "==> Benutzer $USER_NAME darf die serielle Schnittstelle nutzen"
usermod -aG dialout "$USER_NAME"

echo "==> Selbsttest"
sudo -u "$USER_NAME" python3 "$DEST/bms_logger.py" --selftest

echo "==> Dienst einrichten (startet automatisch beim Hochfahren)"
cat >/etc/systemd/system/fiat-bms.service <<EOF
[Unit]
Description=Fiat 500 Micro-Vett BMS-Logger
After=network.target

[Service]
User=$USER_NAME
WorkingDirectory=$DEST
ExecStart=/usr/bin/python3 $DEST/bms_logger.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

cat >/etc/systemd/system/fiat-bms-demo.service <<EOF
[Unit]
Description=Fiat BMS-Logger DEMO (simulierte Daten)
After=network.target
Conflicts=fiat-bms.service

[Service]
User=$USER_NAME
WorkingDirectory=$DEST
ExecStart=/usr/bin/python3 $DEST/bms_logger.py --demo
Restart=always

[Install]
WantedBy=multi-user.target
EOF

cat >/etc/systemd/system/fiat-bms-ble.service <<EOF
[Unit]
Description=Fiat BMS Bluetooth fuer die Android-App
After=bluetooth.target fiat-bms.service
Requires=bluetooth.target

[Service]
ExecStart=/usr/bin/python3 $DEST/bms_ble.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

cat >/etc/systemd/system/fiat-bms-park.service <<EOF
[Unit]
Description=Fiat BMS Parkmodus (Stromausfall ueber GPIO 17)
After=local-fs.target

[Service]
ExecStart=/usr/bin/python3 $DEST/bms_park.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

CFG=/boot/firmware/config.txt; [ -f "$CFG" ] || CFG=/boot/config.txt
NEED_REBOOT=no
if grep -q 'gpio-shutdown,gpio_pin=17' "$CFG"; then
  sed -i '/gpio-shutdown,gpio_pin=17/d' "$CFG"
  NEED_REBOOT=yes
  echo "    alte Herunterfahr-Zeile entfernt (Parkmodus uebernimmt)"
fi

# Arbeitsordner im Arbeitsspeicher (Parkmodus-Merker, Update-Anforderung); Logger darf hineinschreiben
cat >/etc/tmpfiles.d/fiat-bms.conf <<EOF
d /run/fiat-bms 0775 root $USER_NAME -
EOF
systemd-tmpfiles --create /etc/tmpfiles.d/fiat-bms.conf

# Selbst-Update (Knopf in Weboberflaeche/App legt /run/fiat-bms/update-request an)
cat >/etc/systemd/system/fiat-bms-update.service <<EOF
[Unit]
Description=Fiat BMS Software-Update von GitHub
After=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash $DEST/update.sh
EOF
cat >/etc/systemd/system/fiat-bms-update.path <<EOF
[Unit]
Description=Fiat BMS Update-Anforderung

[Path]
PathExists=/run/fiat-bms/update-request

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now fiat-bms-update.path >/dev/null 2>&1 || true
if command -v pinctrl >/dev/null; then
  systemctl enable fiat-bms-park.service
  systemctl restart fiat-bms-park.service   # neue Einstellungen sofort aktiv
  echo "    Parkmodus: aktiv nach Neustart"
fi
if sed -n '/^\[bluetooth\]/,/^\[/p' "$DEST/config.ini" 2>/dev/null | grep -qiE '^\s*enabled\s*=\s*(yes|ja|1|true)'; then
  systemctl enable --now fiat-bms-ble.service
  echo "    Bluetooth fuer die App: aktiv"
else
  systemctl disable --now fiat-bms-ble.service >/dev/null 2>&1 || true
  echo "    Bluetooth fuer die App: aus (config.ini: [bluetooth] enabled = yes, dann install.sh erneut)"
fi
systemctl enable --now fiat-bms.service

[ "$NEED_REBOOT" = yes ] && echo "!! Jetzt einmal neu starten:  sudo reboot"
IP=$(hostname -I | awk '{print $1}')
echo
echo "Fertig. Weboberflaeche:"
echo "   http://$(hostname).local:8080"
echo "   http://$IP:8080"
echo
echo "Demo ohne Auto:      sudo systemctl start fiat-bms-demo"
echo "Zurueck zum Auto:    sudo systemctl start fiat-bms"
echo "Rohdaten ansehen:    sudo systemctl stop fiat-bms && python3 $DEST/bms_logger.py --sniff"

# Neue Programmversion sofort aktiv (Logger + Bluetooth, falls aktiv)
for s in fiat-bms fiat-bms-ble; do
  systemctl is-enabled --quiet "$s" 2>/dev/null && systemctl restart "$s" && echo "    $s neu gestartet"
done
