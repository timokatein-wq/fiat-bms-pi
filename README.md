# Fiat 500 Micro-Vett – BMS-Logger für Raspberry Pi

Liest das Micro-Vett-BMS über RS232 aus, speichert die Werte und zeigt sie als
Webseite im WLAN an (Handy und PC).

## Installation (auf dem Pi)

    unzip fiat-bms.zip
    cd fiat-bms
    sudo bash install.sh

Danach im Browser: `http://fiat-bms.local:8080` (oder `http://<IP-Adresse>:8080`).

## Wichtige Befehle

| Was | Befehl |
|---|---|
| Demo ohne Auto starten | `sudo systemctl start fiat-bms-demo` |
| Zurück zum echten Betrieb | `sudo systemctl start fiat-bms` |
| Status / Fehler anzeigen | `systemctl status fiat-bms` |
| Rohdaten der Schnittstelle live sehen | `sudo systemctl stop fiat-bms && python3 /opt/fiat-bms/bms_logger.py --sniff` |
| Selbsttest | `python3 /opt/fiat-bms/bms_logger.py --selftest` |
| Einstellungen ändern | `nano /opt/fiat-bms/config.ini`, danach `sudo systemctl restart fiat-bms` |

## Fernzugriff und WLAN

| Was | Befehl |
|---|---|
| Handy-Hotspot oder weiteres WLAN eintragen | `sudo bash wlan-add.sh "NAME" "PASSWORT" 10` |
| Fernzugriff von überall (Tailscale) | `sudo bash remote.sh` |

Mit Tailscale: Tailscale-App am Handy mit demselben Konto, dann `http://fiat-bms:8080` – auch über mobile Daten.

## Parkmodus (Stromausfall, Dienst fiat-bms-park)

Das Superkondensator-USV-Board meldet an GPIO 17 (Pin 11), ob das Bordnetz da ist.

- Strom länger als **debounce_s** weg (Standard **120 s**): Pi und Bluetooth bleiben wach, nur das **Schreiben stoppt** (Merker `/run/fiat-bms/park`, Signal SIGUSR1 an den Logger, Datenbank auf Rollback-Journal, dann Zeile in `/boot/firmware/park.log` und Dateisystem nur lesend). App und Weboberfläche zeigen „Parkmodus – keine Aufzeichnung“, Verlauf bleibt abrufbar.
- Strom zurück: `/` und `/boot/firmware` wieder schreibend, Merker weg, SIGUSR2 → Aufzeichnung läuft **ohne Neustart** weiter. Nur wenn das Remount scheitert: Neustart.
- Geparkt wird nur nach einem Wechsel „Strom da“ → „Strom weg“. War GPIO 17 seit dem Start nie „Strom da“: nur Warnung „USV-Board ohne Eingang“.
- Kürzere Unterbrechungen (z. B. Spannungseinbruch durch die Vakuumpumpe beim Anfahren, XH-M609 fällt kurz ab): kein Parkmodus, nur ein Eintrag im Protokoll, z. B. `kurze Unterbrechung 3 s (seit 08:12:45), kein Parkmodus`.
- Die Kondensatoren halten den Pi rechnerisch ca. 4 min bei 1 W – Werte bis 120 s sind sicher.

Einstellung (bleibt bei Updates erhalten, `install.sh` überschreibt `config.ini` nicht und ergänzt `[park]` nur, wenn es fehlt):

```
sudo nano /opt/fiat-bms/config.ini
```
```
[park]
debounce_s = 120
```
Danach:
```
sudo systemctl restart fiat-bms-park
```
Vorrang hat die Umgebungsvariable `PARK_DEBOUNCE_S` (z. B. über `sudo systemctl edit fiat-bms-park` → `[Service]` / `Environment=PARK_DEBOUNCE_S=45`).

Protokoll ansehen (nur bis zum nächsten Neustart, Protokolle liegen im Arbeitsspeicher):
```
journalctl -u fiat-bms-park -n 20 --no-pager
```
Nur die kurzen Unterbrechungen:
```
journalctl -u fiat-bms-park --no-pager | grep "kurze Unterbrechung"
```

## Software-Update (ab pi-1)

Der Pi holt neue Versionen selbst aus dem öffentlichen GitHub-Repo `timokatein-wq/fiat-bms-pi` (Pi braucht dafür Internet, also Heim-WLAN):

- Weboberfläche → **Software-Update (Pi)** → „Jetzt aktualisieren“
- App → Einstellungen → **Pi-Software aktualisieren** (nur wenn die App per WLAN verbunden ist)
- oder per SSH: `sudo bash /opt/fiat-bms/update.sh` (`--check` nur prüfen, `--force` neu installieren)

Ablauf: neueste Version laden → Selbsttest der neuen Version → `install.sh`. `config.ini` bleibt erhalten. Im Parkmodus (Dateisystem nur lesend) wird nicht aktualisiert. Protokoll: `cat /run/fiat-bms/update.log`.

## Sicherheit

* Standardmäßig sendet das Programm **nichts** an das BMS (nur mithören).
* `poll_command` in `config.ini` nur mit einem Befehl füllen, den Stefan nachweislich zum Abfragen nutzt.

## Daten

* Datenbank: `/opt/fiat-bms/data/bms.db` (SQLite), Demo getrennt in `demo.db`
* Rohdaten: `/opt/fiat-bms/data/raw/` (max. 20 MB)
* CSV-Export: auf der Webseite unter „Diagnose“
