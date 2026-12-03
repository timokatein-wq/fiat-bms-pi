#!/usr/bin/env python3
"""Parkmodus fuer den Fiat-BMS-Pi (Backlog L11, Umbau 30.11.2026).

Das Superkondensator-USV-Board meldet an GPIO 17 (Pin 11):
  3,3 V (hi) = Bordnetz da (Fahren/Laden), 0 V (lo) = Strom weg.

Strom weg (laenger als DEBOUNCE_S, Standard 120 s), Pi und Bluetooth bleiben wach:
  1. Merker /run/fiat-bms/park (tmpfs) anlegen, SIGUSR1 an den Logger
  2. warten, bis der Logger "Schreiben beendet" meldet (max. 5 s)
  3. eine Zeile nach /boot/firmware/park.log (Grund, Zeit)
  4. sync + alle Dateisysteme nur noch lesend (sysrq "u")
  -> ab jetzt kann ein Stromausfall die SD-Karte nicht mehr beschaedigen; Live-Werte,
     Verlauf und Bluetooth laufen weiter (nur lesend).
Strom kommt zurueck, solange der Pi noch aus den Kondensatoren laeuft:
  -> / und /boot/firmware wieder schreibend, Merker loeschen, SIGUSR2 an den Logger.
     Nur wenn das Remount scheitert: Neustart wie bisher.
Strom kommt nicht zurueck:
  -> Kondensatoren laufen leer, Pi geht aus; beim naechsten Fahren startet er normal.

Geparkt wird nur nach einem Wechsel hi -> lo. War GPIO 17 seit dem Start noch nie hi
(Board ohne Eingangsspannung, Kabel ab), gibt es nur eine Warnung und den Status
"USV-Board ohne Eingang".

Kuerzere Unterbrechungen werden nur protokolliert (INFO, Zeitpunkt + Dauer).

Einstellung (bleibt bei Updates erhalten):  /opt/fiat-bms/config.ini  ->  [park] debounce_s = 120
Umgebungsvariable PARK_DEBOUNCE_S hat Vorrang.

Laeuft als root (Dienst fiat-bms-park). Sendet nichts an das BMS.
"""
import configparser
import json
import logging
import os
import subprocess
import sys
import time
import urllib.request

GPIO = int(os.environ.get("PARK_GPIO", "17"))
CONFIG = os.environ.get("PARK_CONFIG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.ini"))
DEFAULT_DEBOUNCE_S = 120.0
POLL_S = 0.5
LOGGER_UNIT = "fiat-bms"
PARK_DIR = "/run/fiat-bms"
PARK_FLAG = os.path.join(PARK_DIR, "park")
PARK_STATUS = os.path.join(PARK_DIR, "status")
PARK_LOG = "/boot/firmware/park.log"
API = "http://127.0.0.1:8080/api/live"
ACK_TIMEOUT_S = 5.0

log = logging.getLogger("fiat-bms-park")


def load_debounce():
    """Reihenfolge: Umgebungsvariable PARK_DEBOUNCE_S > config.ini [park] debounce_s > 120 s."""
    env = os.environ.get("PARK_DEBOUNCE_S")
    if env:
        try:
            return float(env), "Umgebungsvariable PARK_DEBOUNCE_S"
        except ValueError:
            log.error("PARK_DEBOUNCE_S ungueltig: %r", env)
    cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
    try:
        cp.read(CONFIG, encoding="utf-8")
        if cp.has_option("park", "debounce_s"):
            return cp.getfloat("park", "debounce_s"), CONFIG
    except (configparser.Error, ValueError) as e:
        log.error("config.ini [park] debounce_s ungueltig: %s", e)
    return DEFAULT_DEBOUNCE_S, "Standardwert"


def read_pin():
    """True = Strom da (hi), False = Strom weg (lo), None = nicht lesbar."""
    try:
        out = subprocess.run(["pinctrl", "get", str(GPIO)], capture_output=True, text=True, timeout=3).stdout
    except Exception as e:  # noqa
        log.error("pinctrl nicht lesbar: %s", e)
        return None
    if "| hi" in out:
        return True
    if "| lo" in out:
        return False
    return None


def run(cmd):
    try:
        return subprocess.run(cmd, timeout=20, check=False).returncode
    except Exception as e:  # noqa
        log.error("%s: %s", " ".join(cmd), e)
        return -1


def set_status(text):
    """Status fuer Logger/Weboberflaeche (tmpfs, schreibt nicht auf die SD-Karte)."""
    try:
        os.makedirs(PARK_DIR, mode=0o755, exist_ok=True)
        with open(PARK_STATUS, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    except OSError as e:
        log.error("Status: %s", e)


def signal_logger(sig):
    run(["systemctl", "kill", "-s", sig, "--kill-whom=main", LOGGER_UNIT])


def logger_ack(timeout):
    """Wartet, bis /api/live park_schreiben_beendet meldet."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(API, timeout=1) as r:
                st = json.loads(r.read().decode("utf-8")).get("status", {})
            if st.get("park") and st.get("park_schreiben_beendet"):
                return True
        except Exception:  # noqa
            pass
        time.sleep(0.25)
    return False


def write_park_log(reason):
    line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + reason + "\n"
    try:
        with open(PARK_LOG, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as e:
        log.error("park.log: %s", e)


def park(lo_s):
    log.warning("Strom weg seit %.0f s -> Parkmodus: Schreiben stoppen, Dateisystem nur lesend", lo_s)
    os.makedirs(PARK_DIR, mode=0o755, exist_ok=True)
    open(PARK_FLAG, "w").close()
    signal_logger("SIGUSR1")
    ack = logger_ack(ACK_TIMEOUT_S)
    if not ack:
        log.error("Logger hat 'Schreiben beendet' nicht gemeldet (%.0f s) - parke trotzdem", ACK_TIMEOUT_S)
    write_park_log(f"Parkmodus: GPIO {GPIO} lo seit {lo_s:.0f} s, Logger {'bestaetigt' if ack else 'ohne Rueckmeldung'}")
    os.sync()
    try:
        with open("/proc/sysrq-trigger", "w") as fh:
            fh.write("u")          # alle Dateisysteme sofort nur lesend
    except Exception as e:  # noqa
        log.error("Nur-lesend fehlgeschlagen: %s", e)
    set_status("geparkt")
    log.warning("Parkmodus aktiv - Pi und Bluetooth laufen weiter, warte auf Strom")


def unpark():
    log.warning("Strom zurueck -> Dateisystem wieder schreibend")
    rc = run(["mount", "-o", "remount,rw", "/"])
    if rc != 0:
        log.error("Remount / fehlgeschlagen (rc=%s) -> Neustart", rc)
        run(["systemctl", "reboot", "--force"])
        time.sleep(15)
        with open("/proc/sysrq-trigger", "w") as fh:
            fh.write("b")          # falls systemd haengt: sofortiger Neustart
        return False
    if os.path.ismount("/boot/firmware"):
        if run(["mount", "-o", "remount,rw", "/boot/firmware"]) != 0:
            log.error("Remount /boot/firmware fehlgeschlagen (park.log beim naechsten Parken nicht schreibbar)")
    try:
        os.remove(PARK_FLAG)
    except FileNotFoundError:
        pass
    signal_logger("SIGUSR2")
    set_status("Strom da")
    log.warning("Aufzeichnung laeuft wieder (ohne Neustart)")
    return True


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if len(sys.argv) > 1 and sys.argv[1] == "--status":
        print({True: "Strom da (hi)", False: "Strom weg (lo)", None: "unbekannt"}[read_pin()])
        return
    debounce, quelle = load_debounce()
    if debounce < 1:
        log.error("Entprellzeit %.1f s zu klein -> 1 s", debounce)
        debounce = 1.0
    run(["pinctrl", "set", str(GPIO), "ip", "pn"])   # Eingang, ohne Pull-Widerstand
    # Reste eines frueheren Laufs entfernen (Dateisystem ist nach dem Start schreibend)
    try:
        os.remove(PARK_FLAG)
    except FileNotFoundError:
        pass
    set_status("Start")
    log.info("Parkmodus-Waechter aktiv (GPIO %d, Entprellzeit %.0f s aus %s)", GPIO, debounce, quelle)
    seen_hi = False
    warned = False
    lo_since = None
    parked = False
    while True:
        pin = read_pin()
        now = time.monotonic()
        if pin is True:
            if not seen_hi:
                log.info("USV-Board meldet Strom (hi) - Parkmodus scharf")
                set_status("Strom da")
            seen_hi = True
            warned = False
            if lo_since is not None and not parked:
                log.info("kurze Unterbrechung %.0f s (seit %s), kein Parkmodus",
                         now - lo_since, time.strftime("%H:%M:%S", time.localtime(time.time() - (now - lo_since))))
            lo_since = None
            if parked:
                parked = not unpark()
        elif pin is False:
            if not seen_hi:
                if not warned:
                    log.warning("GPIO %d seit dem Start nie hi: USV-Board ohne Eingang - kein Parkmodus", GPIO)
                    set_status("USV-Board ohne Eingang")
                    warned = True
            else:
                lo_since = lo_since or now
                if not parked and now - lo_since >= debounce:
                    park(now - lo_since)
                    parked = True
        time.sleep(POLL_S)


if __name__ == "__main__":
    main()
