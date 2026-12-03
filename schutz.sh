#!/usr/bin/env bash
# Variante B: Echtzeituhr DS3231 einrichten und SD-Karte gegen Stromausfall haerten.
# Aufruf auf dem Pi:  sudo bash schutz.sh
# Danach einmal neu starten:  sudo reboot
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Bitte mit sudo starten:  sudo bash schutz.sh"; exit 1
fi

CFG=/boot/firmware/config.txt
[ -f "$CFG" ] || CFG=/boot/config.txt

echo "==> Echtzeituhr DS3231 (I2C) aktivieren"
grep -q '^dtparam=i2c_arm=on' "$CFG" || echo 'dtparam=i2c_arm=on' >> "$CFG"
grep -q 'dtoverlay=i2c-rtc,ds3231' "$CFG" || echo 'dtoverlay=i2c-rtc,ds3231' >> "$CFG"
# fake-hwclock wuerde die echte Uhr ueberschreiben
apt-get install -y -qq util-linux-extra i2c-tools >/dev/null 2>&1 || true
apt-get remove -y -qq fake-hwclock >/dev/null 2>&1 || true
systemctl disable --now fake-hwclock >/dev/null 2>&1 || true

echo "==> Systemprotokoll nur im Arbeitsspeicher (weniger Schreibzugriffe)"
mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nStorage=volatile\nRuntimeMaxUse=20M\n' > /etc/systemd/journald.conf.d/fiat-bms.conf

echo "==> Auslagerungsdatei abschalten"
if systemctl list-unit-files | grep -q dphys-swapfile; then
  dphys-swapfile swapoff >/dev/null 2>&1 || true
  systemctl disable --now dphys-swapfile >/dev/null 2>&1 || true
fi
systemctl mask --now rpi-zram-writeback.timer >/dev/null 2>&1 || true

echo "==> Temporaere Dateien in den Arbeitsspeicher"
grep -q '^tmpfs /tmp ' /etc/fstab || echo 'tmpfs /tmp tmpfs defaults,noatime,nosuid,size=50m 0 0' >> /etc/fstab

echo "==> Dateisystem: keine Zugriffszeit-Schreibvorgaenge"
sed -i -E '/[[:space:]]\/[[:space:]]+ext4/ { /noatime/! s/(ext4[[:space:]]+)([^[:space:]]+)/\1\2,noatime/ }' /etc/fstab

echo "==> Rohdaten-Protokoll im Logger abschalten"
if [ -f /opt/fiat-bms/config.ini ]; then
  sed -i -E 's/^raw_log[[:space:]]*=.*/raw_log = no/' /opt/fiat-bms/config.ini
fi

echo
echo "Fertig. Jetzt neu starten:   sudo reboot"
echo "Nach dem Neustart mit Internet einmal pruefen:"
echo "   sudo hwclock -r        (zeigt die Zeit der DS3231)"
echo "   sudo hwclock -w        (schreibt die richtige Zeit in die DS3231)"
