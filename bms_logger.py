#!/usr/bin/env python3
"""
Fiat 500 Micro-Vett BMS-Logger
==============================

Liest die serielle Ausgabe (RS232) des Micro-Vett-BMS, speichert die Werte in
einer SQLite-Datenbank und stellt eine Weboberflaeche bereit
(http://<pi>:8080), die am Handy und am PC im WLAN aufgerufen werden kann.

Sicherheitsgrundsatz: Standardmaessig wird NICHTS an das BMS gesendet
("Nur-Hoeren"). Gesendet wird nur, wenn in config.ini ein poll_command
eingetragen ist, und nur genau dieser Befehl.

Aufruf:
    python3 bms_logger.py                # Normalbetrieb mit config.ini
    python3 bms_logger.py --demo         # Demo ohne Auto (simulierte Daten)
    python3 bms_logger.py --sniff        # Rohdaten der Schnittstelle im Terminal anzeigen
    python3 bms_logger.py --selftest     # Parser mit Beispieldaten pruefen
"""

import argparse
import bisect
import codecs
import configparser
import csv
import glob
import io
import json
import logging
import math
import os
import random
import re
import signal
import sqlite3
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VERSION = "0.2"

log = logging.getLogger("fiat-bms")

# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = """
[serial]
port = auto
baudrate = 115200
bytesize = 8
parity = N
stopbits = 1
poll_command =
poll_interval = 2

[battery]
capacity_ah = 90
current_sign = 1

[logging]
sample_interval = 10
raw_log = yes
raw_log_max_mb = 20

[web]
port = 8080

[bms]
# Grundwerte laut BMS-Parametertabelle (e500log_230329_parametri.txt)
tl_base = 3.05
til_base = 3.55
tih_base = 3.65
v_cell_max = 4.20
t_max = 70
soc_min_pct = 15
soc_premin_pct = 18

[nutz]
# Nutzbarer Ladezustand: 0 % = ab hier erreicht die schwaechste Zelle bei i_ref (A) die Grenze u_grenze (V)
i_ref = 100
u_grenze = 3.0
"""


def load_config(path):
    cfg = configparser.ConfigParser()
    cfg.read_string(DEFAULT_CONFIG)
    if path and os.path.exists(path):
        cfg.read(path, encoding="utf-8")
    return cfg


# ---------------------------------------------------------------------------
# Parser fuer das Bildschirmformat des Micro-Vett-BMS
# (abgeleitet aus der Tera-Term-Ausgabe "Valore delle tensioni del pacco batterie")
# ---------------------------------------------------------------------------

# Cursor-Positionierung (ESC[..H / ESC[..f) wird als Zeilenumbruch behandelt,
# alle anderen Steuersequenzen werden entfernt.
ANSI_CURSOR = re.compile(r"\x1b\[[0-9;]*[Hf]")
ANSI_OTHER = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Z0-9]|\x1b[=>78DEM]")
CTRL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

RE_MODULE = re.compile(r"^\s*(?P<id>[0-9A-Fa-f]{2}(?:-[0-9A-Fa-f]{2}){3})\s+(?P<nr>\d{1,3})\s+(?P<rest>.+)$")
RE_CELLV = re.compile(r"^\d\.\d{3}$")
RE_TEMP = re.compile(r"^-?\d{1,3}\.\d$")
RE_SOC = re.compile(r"SOC:\s*(-?\d*\.?\d+)\s*A\s*/?\s*h", re.I)
RE_LEM = re.compile(r"LEM:\s*([+-])?\s*(\d*\.?\d+)\s*A", re.I)
RE_PWM = re.compile(r"PWM:\s*(\d+)\s*\)?\s*%", re.I)
RE_VTOT = re.compile(r"Vtot:\s*(\d*\.?\d+)\s*V", re.I)
RE_TL = re.compile(r"\bTl:\s*(\d*\.?\d+)\s*V")
RE_TIL = re.compile(r"\bTil:\s*(\d*\.?\d+)\s*V")
RE_TIH = re.compile(r"\bTih:\s*(\d*\.?\d+)\s*V")
RE_VMIN = re.compile(r"Vmin:\s*(\d*\.?\d+)\s*V\s+(\S+)\s+n\s+(\d+)", re.I)
RE_VMAX = re.compile(r"Vmax:\s*(\d*\.?\d+)\s*V\s+(\S+)\s+n\s+(\d+)", re.I)
RE_MODE = re.compile(r"Marcia\s+(\w+)", re.I)
RE_S = re.compile(r"\bS:\s*(\d+)")
RE_HEADER = re.compile(r"Valore delle tensioni", re.I)
RE_VMED = re.compile(r"Vmed:\s*(\d*\.?\d+)\s*V", re.I)
RE_SHUNT = re.compile(r"Shunt:\s*(\d*\.?\d+)\s*V\s+(\S+)\s+n\s+(\d+)", re.I)
RE_CICLO = re.compile(r"Ciclo\s+n\.?\s*(\d+)", re.I)
RE_FINE = re.compile(r"Fine\s+Carica\s+(\w+)", re.I)
RE_EQUIL = re.compile(r"Equilibratura[^.]*", re.I)
RE_TMED = re.compile(r"Tmed:\s*(-?)\s*(\d+\.\d)\s*C", re.I)
# Negative Temperaturen gibt das BMS als "-   2.5" aus (Vorzeichen, Leerzeichen, Zahl)
RE_NEG_TEMP = re.compile(r"(?<![\d.])-\s+(\d{1,3}\.\d)(?![\d])")
# Sperrmeldungen, z. B. "Autonomia terminata: veicolo in blocco S: 45"
RE_BLOCCO = re.compile(r"([A-Za-z][A-Za-z ]*?)\s*:\s*veicolo in blocco", re.I)
BLOCCO_ALARM = {"tensione minima": "vmin", "temperatura elevata": "temp", "autonomia terminata": "soc0"}
# Meldungen beim Start des BMS (werden nur mitgelesen, nie gesendet)
RE_FW = re.compile(r"FW\s+Version\s+(\S+)", re.I)
BMS_EVENTS = (
    (re.compile(r"Veicolo in Blocco!\s*Ricaricare", re.I), "sperre_laden"),
    (re.compile(r"Modificare Numero UB", re.I), "ub_anzahl"),
    (re.compile(r"SLEEP MODE", re.I), "sleep"),
    (re.compile(r"Inizializzazione", re.I), "init"),
)
RE_IGNORE = re.compile(r"^\s*(OK!|Trasmettere\b)", re.I)


ANSI_COMPLETE = re.compile(r"\x1b(\[[0-9;?]*[A-Za-z]|[()][A-Z0-9]|[=>78DEM])")


def clean_text(text):
    text = ANSI_CURSOR.sub("\n", text)
    text = re.sub(r"\x1b\[[0-9;]*J", "\n", text)   # Bildschirm loeschen = neuer Abschnitt
    text = ANSI_OTHER.sub("", text)
    return text


class LineAssembler:
    """Setzt den Byte-Strom der Schnittstelle zu Textzeilen zusammen.
    Steuersequenzen, die ueber zwei Datenpakete verteilt ankommen, werden korrekt behandelt."""

    def __init__(self):
        self.pending = ""   # unvollstaendige Steuersequenz am Ende
        self.buf = ""

    def feed(self, text):
        text = self.pending + text
        self.pending = ""
        i = text.rfind("\x1b")
        if i != -1 and len(text) - i < 16 and not ANSI_COMPLETE.match(text, i):
            text, self.pending = text[:i], text[i:]
        self.buf += clean_text(text)
        parts = re.split(r"\r\n|\r|\n", self.buf)
        self.buf = parts.pop()
        if len(self.buf) > 4000:
            parts.append(self.buf)
            self.buf = ""
        return parts

    def flush(self):
        line, self.buf = self.buf, ""
        return line


class FrameParser:
    """Setzt aus einzelnen Textzeilen einen kompletten Datensatz (Frame) zusammen."""

    def __init__(self, capacity_ah=90.0, current_sign=1, tl_base=3.05):
        self.capacity_ah = capacity_ah
        self.current_sign = current_sign
        self.tl_base = tl_base
        self.fw = None
        self.events = deque(maxlen=20)   # [ts, kennung, text]
        self.frames_parsed = 0
        self.lines_seen = 0
        self.lines_unparsed = 0
        self._reset()

    def _reset(self):
        self.modules = {}
        self.summary = {}
        self.last_nr = -1
        self.last_line_time = 0.0

    def _complete(self):
        return bool(self.modules) and "vtot" in self.summary

    def _commit(self):
        if not self._complete():
            return None
        frame = build_frame(self.modules, self.summary, self.capacity_ah)
        if frame.get("tl") and self.tl_base:
            frame["totc"] = round(frame["tl"] / self.tl_base, 3)
        if self.fw:
            frame["fw"] = self.fw
        self.frames_parsed += 1
        self._reset()
        return frame

    def flush_if_stale(self, now, stale_s=1.5):
        if self._complete() and self.last_line_time and now - self.last_line_time > stale_s:
            return self._commit()
        return None

    def feed(self, line, now=None):
        """Eine Zeile verarbeiten. Gibt einen fertigen Frame zurueck oder None."""
        now = time.time() if now is None else now
        line = CTRL_CHARS.sub("", line).rstrip()
        if not line.strip():
            return None
        self.lines_seen += 1
        self.last_line_time = now
        out = None

        if RE_HEADER.search(line):
            out = self._commit()
            self._reset()
            self.last_line_time = now
            return out

        m = RE_MODULE.match(line)
        if m:
            nr = int(m.group("nr"))
            if nr <= self.last_nr and self.modules:
                # Neuer Durchlauf der Tabelle beginnt
                if self._complete():
                    out = self._commit()
                else:
                    self.modules = {}
                self.last_line_time = now
            cells, temps = [], []
            rest = RE_NEG_TEMP.sub(r"-\1", m.group("rest"))
            for tok in rest.split():
                if RE_CELLV.match(tok):
                    cells.append(float(tok))
                elif RE_TEMP.match(tok):
                    temps.append(float(tok))
                elif tok.upper().startswith("N.C"):
                    temps.append(None)
            if cells:
                self.modules[nr] = {"nr": nr, "id": m.group("id").lower(), "cells": cells, "temps": temps}
                self.last_nr = nr
            return out

        mm = RE_FW.search(line)
        if mm:
            self.fw = mm.group(1)
            self.events.append([now, "fw", line.strip()])
            return None
        for rx, key in BMS_EVENTS:
            if rx.search(line):
                self.events.append([now, key, line.strip()])
                return None
        if RE_IGNORE.match(line):
            return None

        hit = False
        mm = RE_SOC.search(line)
        if mm:
            self.summary["soc_ah"] = float(mm.group(1)); hit = True
        mm = RE_LEM.search(line)
        if mm:
            val = float(mm.group(2))
            if mm.group(1) == "-":
                val = -val
            self.summary["current"] = val * self.current_sign; hit = True
        mm = RE_PWM.search(line)
        if mm:
            self.summary["pwm"] = int(mm.group(1)); hit = True
        mm = RE_VTOT.search(line)
        if mm:
            self.summary["vtot"] = float(mm.group(1)); hit = True
        for key, rx in (("tl", RE_TL), ("til", RE_TIL), ("tih", RE_TIH)):
            mm = rx.search(line)
            if mm:
                self.summary[key] = float(mm.group(1)); hit = True
        mm = RE_VMIN.search(line)
        if mm:
            self.summary["bms_vmin"] = {"v": float(mm.group(1)), "id": mm.group(2).lower(), "n": int(mm.group(3))}; hit = True
        mm = RE_VMAX.search(line)
        if mm:
            self.summary["bms_vmax"] = {"v": float(mm.group(1)), "id": mm.group(2).lower(), "n": int(mm.group(3))}; hit = True
        mm = RE_VMED.search(line)
        if mm:
            self.summary["vmed"] = float(mm.group(1)); hit = True
        mm = RE_SHUNT.search(line)
        if mm:
            self.summary["shunt"] = {"v": float(mm.group(1)), "id": mm.group(2).lower(), "n": int(mm.group(3))}; hit = True
        mm = RE_FINE.search(line)
        if mm:
            self.summary["fine_carica"] = mm.group(1); hit = True
        mm = RE_EQUIL.search(line)
        if mm:
            self.summary["mode"] = mm.group(0).strip(); hit = True
        mm = RE_TMED.search(line)
        if mm:
            v = float(mm.group(2))
            self.summary["tmed"] = -v if mm.group(1) == "-" else v; hit = True
        mm = RE_BLOCCO.search(line)
        if mm:
            what = mm.group(1).strip().lower()
            self.summary["mode"] = mm.group(1).strip() + ": veicolo in blocco"
            self.summary["alarm"] = BLOCCO_ALARM.get(what, "blocco")
            ms = RE_S.search(line)
            if ms:
                self.summary["s"] = int(ms.group(1))
            return self._commit()
        mm = RE_CICLO.search(line)
        if mm:
            self.summary["ciclo"] = int(mm.group(1))
            ms = RE_S.search(line)
            if ms:
                self.summary["s"] = int(ms.group(1))
            return self._commit()
        mm = RE_MODE.search(line)
        if mm:
            self.summary["mode"] = line.strip().split("  ")[0].strip(); hit = True
            ms = RE_S.search(line)
            if ms:
                self.summary["s"] = int(ms.group(1))
            out = self._commit()
            return out

        if not hit and not set(line.strip()) <= set("*-=#"):
            self.lines_unparsed += 1
        return out


def build_frame(modules, summary, capacity_ah):
    mods = [modules[k] for k in sorted(modules)]
    cells, cell_ref, temps = [], [], []
    for mod in mods:
        for i, v in enumerate(mod["cells"]):
            cells.append(v)
            cell_ref.append([mod["nr"], i + 1])
        temps.extend(mod["temps"])
    valid_t = [t for t in temps if t is not None]
    vmin = min(cells)
    vmax = max(cells)
    srt = sorted(cells)
    median = srt[len(srt) // 2] if len(srt) % 2 else (srt[len(srt) // 2 - 1] + srt[len(srt) // 2]) / 2
    imin = cells.index(vmin)
    imax = cells.index(vmax)
    frame = {
        "ts": time.time(),
        "modules": mods,
        "cells": cells,
        "cell_ref": cell_ref,
        "n_cells": len(cells),
        "vmin": vmin,
        "vmax": vmax,
        "vmin_ref": cell_ref[imin],
        "vmax_ref": cell_ref[imax],
        "median": round(median, 4),
        "avg": round(sum(cells) / len(cells), 4),
        "delta_mv": round((vmax - vmin) * 1000, 1),
        "sum_cells": round(sum(cells), 3),
        "tmin": min(valid_t) if valid_t else None,
        "tmax": max(valid_t) if valid_t else None,
        "temps_nc": sum(1 for t in temps if t is None),
        "temps_total": len(temps),
    }
    frame.update(summary)
    if "soc_ah" in frame and capacity_ah:
        frame["soc_pct"] = round(frame["soc_ah"] / capacity_ah * 100, 1)
    return frame


# ---------------------------------------------------------------------------
# Datenbank
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts REAL PRIMARY KEY,
    soc_ah REAL, soc_pct REAL, current REAL, vtot REAL,
    vmin REAL, vmax REAL, avg REAL, delta_mv REAL,
    tmin REAL, tmax REAL, pwm INTEGER, mode TEXT,
    cells TEXT, temps TEXT
);
"""


class Store:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.parked = False
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript(SCHEMA)
            self.db.commit()
        except sqlite3.Error as e:   # z. B. Neustart im Parkmodus: Dateisystem nur lesend
            log.error("Datenbank nur lesbar: %s", e)

    def park(self):
        """Schreiben beenden: Commit, WAL in die Hauptdatei uebernehmen und auf Rollback-Journal
        umstellen. Grund: Eine WAL-Datenbank braucht zum Lesen eine beschreibbare -shm-Datei; nach
        sysrq "u" (Dateisystem nur lesend) waere hist/sess sonst nicht mehr abrufbar.
        Die Verbindung bleibt offen, Lesen geht weiter."""
        with self.lock:
            try:
                self.db.commit()
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                self.db.execute("PRAGMA journal_mode=DELETE").fetchall()
                self.parked = True
                return True
            except Exception as e:  # noqa
                self.parked = True       # trotzdem nichts mehr schreiben
                log.error("Parken der Datenbank: %s", e)
                return False

    def resume(self):
        with self.lock:
            try:
                self.db.execute("PRAGMA journal_mode=WAL").fetchall()
                self.parked = False
                return True
            except Exception as e:  # noqa
                log.error("Datenbank wieder schreibend: %s", e)
                return False

    def insert(self, f, ts=None):
        temps = []
        for mod in f.get("modules", []):
            temps.extend(mod.get("temps", []))
        row = (
            ts if ts is not None else f["ts"],
            f.get("soc_ah"), f.get("soc_pct"), f.get("current"), f.get("vtot"),
            f.get("vmin"), f.get("vmax"), f.get("avg"), f.get("delta_mv"),
            f.get("tmin"), f.get("tmax"), f.get("pwm"), f.get("mode"),
            json.dumps(f.get("cells", [])), json.dumps(temps),
        )
        with self.lock:
            if self.parked:
                return
            self.db.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
            self.db.commit()

    def insert_many(self, rows):
        with self.lock:
            self.db.executemany("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            self.db.commit()

    def query(self, since, cols="ts, soc_ah, soc_pct, current, vtot, vmin, vmax, avg, delta_mv, tmin, tmax"):
        with self.lock:
            cur = self.db.execute(f"SELECT {cols} FROM samples WHERE ts >= ? ORDER BY ts", (since,))
            return cur.fetchall()

    def count(self):
        with self.lock:
            return self.db.execute("SELECT COUNT(*), MIN(ts), MAX(ts) FROM samples").fetchone()


# ---------------------------------------------------------------------------
# Auswertung: Lade-/Fahrphasen, Zyklen, Kapazitaetsschaetzung
# ---------------------------------------------------------------------------

GAP_S = 600            # Datenluecke > 10 min trennt Abschnitte
RATE_WINDOW_S = 60     # Strom aus Ah-Aenderung ueber 60 s
RATE_THRESHOLD_A = 2.0 # ab 2 A gilt Laden bzw. Entladen
REST_MIN_S = 1800      # 30 min Ruhe fuer Ruhespannung

# Generische Ruhespannungskurve NMC-Pouchzelle (SOC -> Zellspannung).
# NICHT vom Hersteller fuer diese Zellen - nur fuer die experimentelle Schaetzung.
OCV_TABLE = [(0, 3.40), (5, 3.50), (10, 3.56), (20, 3.62), (30, 3.67), (40, 3.72),
             (50, 3.78), (60, 3.85), (70, 3.93), (80, 4.01), (90, 4.09), (100, 4.17)]


def soc_from_ocv(v):
    pts = OCV_TABLE
    if v <= pts[0][1]:
        return 0.0
    if v >= pts[-1][1]:
        return 100.0
    for (s0, v0), (s1, v1) in zip(pts, pts[1:]):
        if v0 <= v <= v1:
            return s0 + (v - v0) / (v1 - v0) * (s1 - s0)
    return None


def classify(rows):
    """Weist jedem Messpunkt einen Zustand zu: 'laden', 'fahrt' oder 'ruhe'."""
    states = []
    ts = [r[0] for r in rows]
    for i, r in enumerate(rows):
        t, soc = r[0], r[1]
        if soc is None:
            states.append("ruhe")
            continue
        j = bisect.bisect_right(ts, t - RATE_WINDOW_S) - 1
        if j < 0 or t - ts[j] > GAP_S or rows[j][1] is None:
            j = max(0, i - 1)
        dt_h = (t - ts[j]) / 3600.0
        rate = (soc - rows[j][1]) / dt_h if dt_h > 0 else 0.0
        if rate > RATE_THRESHOLD_A:
            states.append("laden")
        elif rate < -RATE_THRESHOLD_A:
            states.append("fahrt")
        else:
            states.append("ruhe")
    return states


def segments_from(rows, states):
    segs = []
    for i, (r, s) in enumerate(zip(rows, states)):
        gap = i > 0 and r[0] - rows[i - 1][0] > GAP_S
        if segs and segs[-1]["state"] == s and not gap:
            segs[-1]["end"] = i
        else:
            segs.append({"state": s, "start": i, "end": i, "gap_before": gap})
    # Kurze Unterbrechungen (Ampelstopp, Rekuperation) dem vorigen Abschnitt zuschlagen
    merged = []
    for seg in segs:
        dur = rows[seg["end"]][0] - rows[seg["start"]][0]
        limit = 300 if seg["state"] == "ruhe" else 120
        if merged and not seg["gap_before"] and dur < limit:
            merged[-1]["end"] = seg["end"]
            continue
        if merged and not seg["gap_before"] and merged[-1]["state"] == seg["state"]:
            merged[-1]["end"] = seg["end"]
            continue
        merged.append(dict(seg))
    return merged


SOH_REF_AH = 100.0      # Nennkapazitaet Kokam SLPB 100 Ah (Datenblatt), NICHT capacity_ah = 90
SOH_REST_END_S = 7200   # Endpunkt: mind. 2 h Ruhe, damit die Zellspannung ~ Ruhespannung ist
SOH_MIN_HUB_PCT = 10.0  # ab 10 Prozentpunkten Hub wird gemessen (vorlaeufig)
SOH_GOOD_HUB_PCT = 30.0 # ab 30 Prozentpunkten gilt eine Messung als belastbar
SOH_OCV_ERR_PCT = 3.0   # angenommene Unsicherheit des Ruhespannungs-SOC in Prozentpunkten
SOH_FULL_PCT = 99.5     # BMS setzt SOC auf 100 %, sobald die erste Zelle voll ist
SOH_GAP_MAX_A = 5.0     # erster Wert nach Datenluecke gilt als Ruhewert, wenn |I| < 5 A


def estimate_soh(rows, segs, states=None):
    """SOH-Schaetzung (experimentell, Genauigkeit ca. +-5-10 %, OCV_TABLE generisch NMC).

    Start: letzter Messpunkt mit SOC-Anzeige >= 99,5 % (nach Vollladung) = 100 %.
    Ende:  erste Ruhe >= 2 h danach, ohne Laden dazwischen. Ruhe ist entweder
           (a) eine aufgezeichnete Ruhephase >= 2 h  oder
           (b) eine Datenluecke >= 2 h (Pi im Stand aus) -> erster Messwert danach,
               sofern dort |Strom| < 5 A (Zuendung an, noch nicht losgefahren).
           SOC am Ende aus der Ruhespannung (OCV_TABLE).
    Kapazitaet = entnommene Ah / Hub;  SOH = Kapazitaet / 100 Ah.
    Ab 10 % Hub; Mittel gewichtet mit Hub^2 (lange Fahrten zaehlen viel mehr), Unsicherheit wird mitgegeben.
    """
    if states is None:
        states = classify(rows)
    # Nur echtes Laden (>= 10 min oder >= 3 Ah) verwirft eine Messung, nicht Rekuperation bergab
    real_charge = set()
    for seg in segs:
        if seg["state"] != "laden":
            continue
        a, b = rows[seg["start"]], rows[seg["end"]]
        if a[1] is None or b[1] is None:
            continue
        if b[0] - a[0] >= CHARGE_MIN_S or b[1] - a[1] >= CHARGE_MIN_AH:
            real_charge.update(range(seg["start"], seg["end"] + 1))
    ends = {}   # Zeilenindex -> Ruhedauer in s
    for seg in segs:
        if seg["state"] == "ruhe":
            d = rows[seg["end"]][0] - rows[seg["start"]][0]
            if d >= SOH_REST_END_S:
                ends[seg["end"]] = d
    for i in range(1, len(rows)):
        gap = rows[i][0] - rows[i - 1][0]
        if gap >= SOH_REST_END_S and rows[i][3] is not None and abs(rows[i][3]) < SOH_GAP_MAX_A:
            ends[i] = max(ends.get(i, 0), gap)

    messungen = []
    anchor = None
    for i, r in enumerate(rows):
        if r[2] is not None and r[2] >= SOH_FULL_PCT and r[1] is not None and states[i] != "fahrt":
            anchor = i            # voll und nicht fahrend: Startpunkt (der letzte zaehlt)
            continue
        if anchor is None:
            continue
        if i in real_charge:
            anchor = None         # Zwischenladen: Messung verworfen
            continue
        if i not in ends or not r[7]:
            continue
        ah = 0.0
        for p, q in zip(rows[anchor:i], rows[anchor + 1:i + 1]):
            if p[1] is None or q[1] is None:
                continue
            d = q[1] - p[1]
            if abs(d) < 45:
                ah -= d
        soc_end = soc_from_ocv(r[7])
        hub = 100.0 - soc_end
        if hub >= SOH_MIN_HUB_PCT and ah > 0:
            cap = ah / (hub / 100.0)
            if messungen and messungen[-1]["start"] == rows[anchor][0]:
                if hub <= messungen[-1]["hub_pct"]:
                    continue
                messungen.pop()   # pro Vollladung nur die Messung mit dem groessten Hub (nicht unabhaengig)
            messungen.append({"start": rows[anchor][0], "ende": r[0], "ruhe_h": round(ends[i] / 3600, 1),
                              "ah": round(ah, 1), "soc_ende_pct": round(soc_end, 1), "hub_pct": round(hub, 1),
                              "kapazitaet_ah": round(cap, 1), "soh_pct": round(cap / SOH_REF_AH * 100, 1)})
        # pro Ruhephase eine Messung; der Startpunkt bleibt, spaetere Ruhephasen mit groesserem
        # Hub liefern weitere (genauere) Messungen bis zum naechsten Laden
    if not messungen:
        return {"soh_pct": None, "kapazitaet_ah": None, "n": 0, "n_gut": 0, "unsicherheit_pct": None,
                "guete": None, "messungen": []}
    # Gewichtung nach Genauigkeit: Fehler einer Messung ~ SOH_OCV_ERR_PCT / Hub,
    # Gewicht = 1 / Fehler^2 ~ Hub^2. Eine Messung mit 30 % Hub zaehlt 9-mal so viel wie eine mit 10 %.
    w = [m["hub_pct"] ** 2 for m in messungen]
    cap = sum(wi * m["kapazitaet_ah"] for wi, m in zip(w, messungen)) / sum(w)
    rel_err = 1.0 / math.sqrt(sum((m["hub_pct"] / SOH_OCV_ERR_PCT) ** 2 for m in messungen))
    n_gut = sum(1 for m in messungen if m["hub_pct"] >= SOH_GOOD_HUB_PCT)
    return {"soh_pct": round(cap / SOH_REF_AH * 100), "kapazitaet_ah": round(cap, 1), "n": len(messungen),
            "n_gut": n_gut, "unsicherheit_pct": round(rel_err * 100),
            "guete": "belastbar" if n_gut else "vorlaeufig", "messungen": messungen[-10:]}


CELL_AH = 100.0         # Nennkapazitaet Zelle (Datenblatt) fuer die C-Rate
TRIP_JOIN_S = 9000      # Fahrten mit Pausen < 2,5 h gelten als eine Fahrt (Einkauf hin und zurueck)
CHARGE_MIN_S = 600      # "laden" erst ab 10 min oder 3 Ah - kuerzere Abschnitte sind Rekuperation (bergab)
CHARGE_MIN_AH = 3.0


def _energy(rows, i0, i1):
    """Entnommene und rekuperierte Energie (kWh) zwischen zwei Zeilen, aus dem Ah-Zaehler."""
    out = reg = out_ah = reg_ah = 0.0
    for p, q in zip(rows[i0:i1], rows[i0 + 1:i1 + 1]):
        if p[1] is None or q[1] is None:
            continue
        d = q[1] - p[1]
        if abs(d) > 5:            # Zaehlersprung (Reset) ignorieren
            continue
        v = q[4] or p[4] or 0
        if d < 0:
            out += -d * v / 1000; out_ah += -d
        else:
            reg += d * v / 1000; reg_ah += d
    return out, reg, out_ah, reg_ah


def build_sessions(rows, segs, capacity_ah):
    """Lade- und Fahrtphasen. Fahrtabschnitte mit Pausen < 2,5 h (ohne echtes Laden dazwischen)
    werden zu einer Fahrt zusammengefasst; kurze 'Lade'-Abschnitte beim Fahren zaehlen als Rekuperation."""
    parts = []
    for seg in segs:
        if seg["state"] == "ruhe":
            continue
        a, b = rows[seg["start"]], rows[seg["end"]]
        if a[1] is None or b[1] is None:
            continue
        dur = b[0] - a[0]
        d_ah = b[1] - a[1]
        charge = seg["state"] == "laden" and (dur >= CHARGE_MIN_S or d_ah >= CHARGE_MIN_AH)
        parts.append({"typ": "Laden" if charge else "Fahrt", "i0": seg["start"], "i1": seg["end"],
                      "t0": a[0], "t1": b[0], "dur": dur, "dah": d_ah})

    sessions = []

    def common(i0, i1, dur):
        a, b = rows[i0], rows[i1]
        part = rows[i0:i1 + 1]
        return {"start": a[0], "end": b[0], "dauer_min": round(dur / 60, 1),
                "soc_start": a[2], "soc_ende": b[2],
                "vmin_min": min((r[5] for r in part if r[5]), default=None),
                "delta_max_mv": max((r[8] for r in part if r[8] is not None), default=None),
                "tmax": max((r[10] for r in part if r[10] is not None), default=None)}

    def close(group):
        if not group:
            return
        dur = sum(p["dur"] for p in group)
        out = reg = out_ah = reg_ah = 0.0
        for p in group:
            o, r_, oa, ra = _energy(rows, p["i0"], p["i1"])
            out += o; reg += r_; out_ah += oa; reg_ah += ra
        net_ah = reg_ah - out_ah                      # negativ = entladen
        if dur < 120 or abs(net_ah) < 0.5:
            return
        s_ = common(group[0]["i0"], group[-1]["i1"], dur)
        # Belastung: C-Rate = Strom / 100 Ah (Kokam SLPB 70460330: Dauer 1 C, Spitze 3 C)
        c_max, over_s = 0.0, 0.0
        for p in group:
            for x, y in zip(rows[p["i0"]:p["i1"]], rows[p["i0"] + 1:p["i1"] + 1]):
                if y[3] is None:
                    continue
                c_max = max(c_max, y[3] / CELL_AH)
                if y[3] > CELL_AH and 0 < y[0] - x[0] <= 60:
                    over_s += y[0] - x[0]
        s_.update({"c_max": round(c_max, 2), "ueber_1c_s": round(over_s)})
        s_.update({"typ": "Fahrt", "ah": round(net_ah, 2),
                   "prozent": round(net_ah / capacity_ah * 100, 1) if capacity_ah else None,
                   "kwh": round(-(out - reg), 2), "entnommen_kwh": round(out, 2), "rekup_kwh": round(reg, 2),
                   "rekup_pct": round(reg / out * 100) if out > 0 else None,
                   "strom_mittel_a": round(net_ah / (dur / 3600), 1) if dur > 0 else None,
                   "teile": 1 + sum(1 for x, y in zip(group, group[1:]) if y["t0"] - x["t1"] >= 300), "gesamt_min": round((group[-1]["t1"] - group[0]["t0"]) / 60, 1)})
        sessions.append(s_)

    group = []
    for p in parts:
        if p["typ"] == "Laden":
            close(group); group = []
            if p["dur"] < 120 or abs(p["dah"]) < 0.5:
                continue
            o, r_, _, _ = _energy(rows, p["i0"], p["i1"])
            s_ = common(p["i0"], p["i1"], p["dur"])
            s_.update({"typ": "Laden", "ah": round(p["dah"], 2),
                       "prozent": round(p["dah"] / capacity_ah * 100, 1) if capacity_ah else None,
                       "kwh": round(r_ - o, 2),
                       "strom_mittel_a": round(p["dah"] / (p["dur"] / 3600), 1) if p["dur"] > 0 else None})
            sessions.append(s_)
            continue
        if group and p["t0"] - group[-1]["t1"] >= TRIP_JOIN_S:
            close(group); group = []
        group.append(p)
    close(group)
    return sessions



RI_MIN_DI_A = 50.0      # Lastsprung mindestens 50 A
RI_MAX_DT_S = 15.0      # zwischen zwei Messpunkten hoechstens 15 s


def internal_resistance(rows, ids):
    """Innenwiderstand je Zelle (mOhm) aus Lastspruengen: R = -dU/dI (Entladen positiv).
    rows: (ts, current, cells_json). Enthaelt Polarisation (10-s-Raster) -> fuer Vergleich der Zellen
    untereinander und ueber die Zeit, nicht als Datenblattwert."""
    per = {}
    events = 0
    prev = None
    for ts, cur, cj in rows:
        if cur is None or not cj:
            prev = None
            continue
        try:
            cells = json.loads(cj)
        except ValueError:
            prev = None
            continue
        if prev and 0 < ts - prev[0] <= RI_MAX_DT_S and len(cells) == len(prev[2]):
            di = cur - prev[1]
            if abs(di) >= RI_MIN_DI_A:
                events += 1
                for k, (u0, u1) in enumerate(zip(prev[2], cells)):
                    r = -(u1 - u0) / di * 1000.0
                    if -5 < r < 50:              # Ausreisser verwerfen
                        per.setdefault(k, []).append(r)
        prev = (ts, cur, cells)
    out = []
    for k, vals in sorted(per.items()):
        vals.sort()
        med = vals[len(vals) // 2]
        mod = ids[k // 3] if k // 3 < len(ids) else f"M{k // 3 + 1}"
        out.append({"id": mod[-5:], "z": k % 3 + 1, "r_mohm": round(med, 2), "n": len(vals)})
    allr = sorted(c["r_mohm"] for c in out)
    median = allr[len(allr) // 2] if allr else None
    for c in out:
        c["abw_pct"] = round((c["r_mohm"] / median - 1) * 100) if median else None
    return {"lastspruenge": events, "median_mohm": median, "zellen": out}


def compute_sessions(rows, capacity_ah):
    """rows: (ts, soc_ah, soc_pct, current, vtot, vmin, vmax, avg, delta_mv, tmin, tmax)"""
    if len(rows) < 2:
        return [], {}
    states = classify(rows)
    segs = segments_from(rows, states)
    sessions = build_sessions(rows, segs, capacity_ah)

    # Summen und Zyklen ueber alle Messpunkte
    charged = discharged = e_in = e_out = 0.0
    for p, r in zip(rows, rows[1:]):
        if p[1] is None or r[1] is None:
            continue
        d = r[1] - p[1]
        v = r[4] or p[4] or 0
        if abs(d) > capacity_ah * 0.5:   # Zaehler-Reset (z. B. bei Vollladung) ignorieren
            continue
        if d > 0:
            charged += d; e_in += d * v / 1000
        else:
            discharged += -d; e_out += -d * v / 1000

    soh = estimate_soh(rows, segs, states)

    stats = {
        "geladen_ah": round(charged, 1), "entladen_ah": round(discharged, 1),
        "geladen_kwh": round(e_in, 2), "entladen_kwh": round(e_out, 2),
        "vollzyklen": round(discharged / capacity_ah, 2) if capacity_ah else None,
        "ladevorgaenge": sum(1 for s in sessions if s["typ"] == "Laden"),
        "fahrten": sum(1 for s in sessions if s["typ"] == "Fahrt"),
        "kapazitaet_schaetzung_ah": soh["kapazitaet_ah"],
        "kapazitaet_messungen": soh["n"],
        "soh_pct": soh["soh_pct"],
        "soh_n": soh["n"],
        "soh_n_gut": soh["n_gut"],
        "soh_unsicherheit_pct": soh["unsicherheit_pct"],
        "soh_guete": soh["guete"],
        "soh_messungen": soh["messungen"],
        "soh_bezug_ah": SOH_REF_AH,
        "soh_schaetzung_pct": soh["soh_pct"],   # alter Schluessel (App build-9)
    }
    return sessions, stats


def downsample(rows, max_points=600):
    if len(rows) <= max_points:
        return rows
    step = len(rows) / max_points
    return [rows[int(i * step)] for i in range(max_points)] + [rows[-1]]


# ---------------------------------------------------------------------------
# Laufzeitzustand
# ---------------------------------------------------------------------------

ETA_WINDOW_S = 300      # Ladestrom aus Ah-Zaehler ueber 5 min
ETA_MIN_A = 2.0         # darunter keine Prognose
BALANCING_MAX_MIN = 300 # Balancing nach 100 %: max. 10 x 30 min (Stefans Unterlagen)


def add_charge_eta(frame, hist, capacity_ah):
    """Ladeprognose: Restzeit bis 100 % = fehlende Ah / mittlerer Ladestrom (5 min)."""
    t, ah = frame.get("ts"), frame.get("soc_ah")
    if t is None or ah is None:
        return
    if hist and (t < hist[-1][0] or ah < hist[-1][1] - 5):
        hist.clear()
    hist.append((t, ah))
    while hist and t - hist[0][0] > ETA_WINDOW_S:
        hist.popleft()
    t0, ah0 = hist[0]
    if t - t0 < 60:
        return
    rate = (ah - ah0) / ((t - t0) / 3600.0)
    if rate < ETA_MIN_A:
        return
    frame["lade_a"] = round(rate, 1)
    frame["eta_min"] = round(max(0.0, capacity_ah - ah) / rate * 60)
    frame["eta_bal_max_min"] = BALANCING_MAX_MIN


# ---------------------------------------------------------------------------
# Nutzbarer Ladezustand (wie weit komme ich wirklich?)
# ---------------------------------------------------------------------------
# Modell schwaechste Zelle unter Last:  vmin = U0(SOC) - R(T) * I
#   U0(SOC): Ruhespannung der schwaechsten Zelle ueber dem BMS-SOC (gelernt aus Ruhepunkten)
#   R(T):    wirksamer Innenwiderstand der schwaechsten Zelle je Temperaturband (gelernt aus Lastpunkten)
# Untergrenze = BMS-SOC, ab dem vmin bei NUTZ i_ref unter u_grenze faellt (mind. SOCMin 15 %).
# Startwerte aus der Auswertung der App-CSV 09.11.–16.12.2026 (2539 Punkte, Temperatur = tmax).
NUTZ_U0_START = [(0, 3.217), (5, 3.317), (10, 3.377), (20, 3.437), (30, 3.487), (40, 3.537), (47.5, 3.582),
                 (57.5, 3.619), (62.5, 3.652), (67.5, 3.688), (72.5, 3.75), (77.5, 3.807), (82.5, 3.824),
                 (87.5, 3.947), (97.5, 3.967), (100, 4.09)]
NUTZ_BANDS = [(-40, 0, 9.0), (0, 5, 7.6), (5, 10, 6.0), (10, 15, 4.2), (15, 20, 3.3), (20, 70, 3.0)]  # tmin (CSV hatte nur tmax: ca. 3 K verschoben), mOhm
NUTZ_REST_A = 1.5        # Ruhepunkt: |I| < 1,5 A, auch der vorige Punkt
NUTZ_LOAD_A = 40.0       # Lastpunkt: I > 40 A (Entladen positiv)
NUTZ_MIN_REST = 3        # Ruhepunkte je 5-%-Band, damit es den Startwert ersetzt
NUTZ_MIN_LOAD = 20       # Lastpunkte je Temperaturband
NUTZ_KWH_V = 222.0       # mittlere Packspannung fuer kWh (60 x 3,7 V)


def _interp(curve, x):
    if x <= curve[0][0]:
        return curve[0][1]
    for (a, va), (b, vb) in zip(curve, curve[1:]):
        if a <= x <= b:
            return va + (x - a) / (b - a) * (vb - va) if b > a else vb
    return curve[-1][1]


def learn_nutz(rows):
    """rows: (ts, soc_pct, current, vmin, tmin, tmax). Liefert Modell {u0, r_bands, quelle, n_ruhe, n_last}."""
    u0_bins, n_rest = {}, 0
    for p, r in zip(rows, rows[1:]):
        s, i, v = r[1], r[2], r[3]
        if None in (s, i, v, p[2]) or s >= 99.5 or r[0] - p[0] > 900:
            continue
        if abs(i) < NUTZ_REST_A and abs(p[2]) < NUTZ_REST_A:
            u0_bins.setdefault(int(s // 5 * 5), []).append(v)
            n_rest += 1
    learned_pts = {}
    for b, vs in u0_bins.items():
        if len(vs) >= NUTZ_MIN_REST:
            vs.sort()
            learned_pts[b + 2.5] = vs[len(vs) // 2]
    learned = len(learned_pts)
    curve = dict(learned_pts)
    for x, v in NUTZ_U0_START:              # Startwerte nur, wo sie den gelernten nicht widersprechen
        if x in curve or any((lx < x and lv > v) or (lx > x and lv < v) for lx, lv in learned_pts.items()):
            continue
        curve[x] = v
    pts, m = [], 0.0
    for x in sorted(curve):                     # monoton steigend erzwingen
        m = max(m, curve[x])
        pts.append((x, m))
    u0 = pts
    r_bands, n_load = [], 0
    by = {}
    for r in rows:
        s, i, v = r[1], r[2], r[3]
        t = r[4] if r[4] is not None else r[5]
        if None in (s, i, v, t) or i <= NUTZ_LOAD_A or s >= 99:
            continue
        rr = (_interp(u0, s) - v) / i * 1000.0
        if 0.2 < rr < 40:
            for k, (lo, hi, _) in enumerate(NUTZ_BANDS):
                if lo <= t < hi:
                    by.setdefault(k, []).append(rr)
                    n_load += 1
    for k, (lo, hi, start) in enumerate(NUTZ_BANDS):
        vs = sorted(by.get(k, []))
        r_bands.append((lo, hi, vs[len(vs) // 2] if len(vs) >= NUTZ_MIN_LOAD else start, len(vs)))
    quelle = "gelernt" if learned or any(b[3] >= NUTZ_MIN_LOAD for b in r_bands) else "Startwerte"
    return {"u0": u0, "r_bands": r_bands, "quelle": quelle, "n_ruhe": n_rest, "n_last": n_load}


def nutz_r(model, t):
    """Innenwiderstand (mOhm) bei Temperatur t: zwischen den Bandmitten linear interpoliert."""
    mids = [((max(lo, -15) + min(hi, 35)) / 2, r) for lo, hi, r, _ in model["r_bands"]]
    return _interp(mids, t)


def nutz_floor(model, t, i_ref, u_lim, soc_min=15.0):
    r = nutz_r(model, t) / 1000.0
    for s10 in range(0, 1001):
        s = s10 / 10.0
        if _interp(model["u0"], s) - r * i_ref >= u_lim:
            return max(soc_min, s)
    return 100.0


def add_nutz(frame, model, i_ref, u_lim, capacity_ah):
    soc = frame.get("soc_pct")
    t = frame.get("tmin") if frame.get("tmin") is not None else frame.get("tmax")
    if soc is None or t is None or not model:
        return
    fl = nutz_floor(model, t, i_ref, u_lim)
    frame["soc_grenze"] = round(fl, 1)
    frame["soc_nutz"] = round(max(0.0, min(100.0, (soc - fl) / (100.0 - fl) * 100.0)) if fl < 100 else 0.0, 1)
    frame["nutz_kwh"] = round(max(0.0, soc - fl) / 100.0 * capacity_ah * NUTZ_KWH_V / 1000.0, 2)
    frame["nutz_r_mohm"] = round(nutz_r(model, t), 1)
    frame["nutz_quelle"] = model["quelle"]


PARK_DIR = "/run/fiat-bms"            # tmpfs, wird von bms_park.py (root) angelegt
PARK_FLAG = os.path.join(PARK_DIR, "park")
PARK_STATUS = os.path.join(PARK_DIR, "status")
UPDATE_REPO = "timokatein-wq/fiat-bms-pi"


def update_info(check=False):
    """Stand des Selbst-Updates (update.sh, Dienst fiat-bms-update)."""
    def rd(name, default=None):
        try:
            with open(os.path.join(PARK_DIR, name), encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            return default
    try:
        with open(os.path.join(BASE_DIR, "VERSION"), encoding="utf-8") as fh:
            installed = fh.read().strip()
    except OSError:
        installed = "vor Selbst-Update (unbekannt)"
    latest = rd("update-latest")
    if check:
        try:
            from urllib.request import urlopen
            with urlopen(f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest", timeout=8) as r:
                latest = json.load(r).get("tag_name") or latest
        except Exception as e:  # noqa
            return {"installiert": installed, "verfuegbar": latest, "zustand": rd("update-state"),
                    "fehler": "GitHub nicht erreichbar: " + str(e), "log": (rd("update.log", "") or "")[-3000:]}
    return {"installiert": installed, "verfuegbar": latest, "zustand": rd("update-state"),
            "neuer": bool(latest and latest != installed),
            "angefordert": os.path.exists(os.path.join(PARK_DIR, "update-request")),
            "log": (rd("update.log", "") or "")[-3000:]}


def read_park_status():
    try:
        with open(PARK_STATUS, encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


class State:
    def __init__(self, cfg, store, demo=False):
        self.cfg = cfg
        self.store = store
        self.demo = demo
        self.capacity = cfg.getfloat("battery", "capacity_ah")
        self.parser = FrameParser(self.capacity, cfg.getint("battery", "current_sign"),
                                  cfg.getfloat("bms", "tl_base"))
        self.latest = None
        self.raw = deque(maxlen=400)
        self.lock = threading.Lock()
        self.port_name = None
        self.port_open = False
        self.last_rx = 0.0
        self.bytes_rx = 0
        self.last_error = ""
        self.last_saved = 0.0
        self.ah_hist = deque()   # (ts, soc_ah) fuer Ladeprognose
        self.parked = False      # Parkmodus: keine Schreibzugriffe auf die SD-Karte
        self.park_done = False   # Schreiben beendet (Rueckmeldung an bms_park.py)
        self.park_lock = threading.Lock()
        self.sample_interval = cfg.getfloat("logging", "sample_interval")
        self.poll_command = cfg.get("serial", "poll_command").strip()
        self.started = time.time()
        self.nutz_iref = cfg.getfloat("nutz", "i_ref", fallback=100.0)
        self.nutz_ulim = cfg.getfloat("nutz", "u_grenze", fallback=3.0)
        self.nutz_model = learn_nutz([])         # Startwerte, bis gelernt ist

    def refresh_nutz(self):
        """Modell aus den letzten 30 Tagen lernen (Hintergrund, alle 15 min; nur lesen)."""
        try:
            rows = self.store.query(time.time() - 30 * 86400, "ts, soc_pct, current, vmin, tmin, tmax")
            self.nutz_model = learn_nutz(rows)
        except Exception as e:  # noqa
            log.error("Nutzbarer SOC: %s", e)

    def on_frame(self, frame):
        add_charge_eta(frame, self.ah_hist, self.capacity)
        add_nutz(frame, self.nutz_model, self.nutz_iref, self.nutz_ulim, self.capacity)
        with self.lock:
            self.latest = frame
        # Auch speichern, wenn die Uhr zurueckgesprungen ist (Pi ohne Echtzeituhr, Uhrzeit vom Handy)
        if self.parked:
            return
        if frame["ts"] - self.last_saved >= self.sample_interval or frame["ts"] < self.last_saved:
            self.last_saved = frame["ts"]
            try:
                self.store.insert(frame)
            except Exception as e:  # noqa
                log.error("DB-Fehler: %s", e)

    def set_park(self, on, why=""):
        with self.park_lock:
            if on and not self.parked:
                self.parked = True           # ab sofort keine Inserts / kein Rohlog
                self.park_done = self.store.park()
                log.warning("Parkmodus: Schreiben beendet (%s)", why or "Signal")
            elif not on and self.parked:
                if self.store.resume():
                    self.parked = False
                    self.park_done = False
                    self.last_saved = 0.0
                    log.warning("Parkmodus aus: Aufzeichnung laeuft wieder (%s)", why or "Signal")

    def on_line(self, line):
        with self.lock:
            self.raw.append([time.time(), line])

    def status(self):
        n, t0, t1 = self.store.count()
        return {
            "version": VERSION,
            "demo": self.demo,
            "modus": "Senden: " + self.poll_command if self.poll_command else "Nur hoeren (sendet nichts)",
            "port": self.port_name,
            "port_offen": self.port_open,
            "letzte_daten_vor_s": round(time.time() - self.last_rx, 1) if self.last_rx else None,
            "bytes_empfangen": self.bytes_rx,
            "zeilen": self.parser.lines_seen,
            "zeilen_unbekannt": self.parser.lines_unparsed,
            "datensaetze": self.parser.frames_parsed,
            "gespeichert": n,
            "fehler": self.last_error,
            "kapazitaet_ah": self.capacity,
            "bms_firmware": self.parser.fw,
            "bms_ereignisse": list(self.parser.events)[-5:],
            "park": self.parked,
            "park_schreiben_beendet": self.park_done,
            "usv_status": read_park_status(),
        }


# ---------------------------------------------------------------------------
# Serielle Schnittstelle
# ---------------------------------------------------------------------------

def find_port(setting):
    if setting and setting != "auto":
        return setting
    cands = sorted(glob.glob("/dev/serial/by-id/*")) or sorted(glob.glob("/dev/ttyUSB*")) + sorted(glob.glob("/dev/ttyACM*"))
    return cands[0] if cands else None


class RawLog:
    def __init__(self, folder, max_mb):
        self.folder = folder
        self.max_bytes = int(max_mb * 1024 * 1024)
        os.makedirs(folder, exist_ok=True)

    def write(self, data):
        name = os.path.join(self.folder, time.strftime("raw-%Y%m%d.log"))
        try:
            if self._folder_size() > self.max_bytes:
                files = sorted(glob.glob(os.path.join(self.folder, "raw-*.log")))
                if len(files) > 1:
                    os.remove(files[0])
                else:
                    return
            with open(name, "ab") as fh:
                fh.write(data)
        except OSError as e:
            log.warning("Rohlog: %s", e)

    def _folder_size(self):
        return sum(os.path.getsize(f) for f in glob.glob(os.path.join(self.folder, "raw-*.log")))


class SerialReader(threading.Thread):
    def __init__(self, state, sniff=False):
        super().__init__(daemon=True)
        self.state = state
        self.sniff = sniff
        cfg = state.cfg
        self.port_setting = cfg.get("serial", "port").strip()
        self.baud = cfg.getint("serial", "baudrate")
        self.bytesize = cfg.getint("serial", "bytesize")
        self.parity = cfg.get("serial", "parity").strip().upper()[:1] or "N"
        self.stopbits = cfg.getfloat("serial", "stopbits")
        cmd = cfg.get("serial", "poll_command").strip()
        self.poll_cmd = codecs.decode(cmd, "unicode_escape").encode("latin-1") if cmd else b""
        self.poll_interval = cfg.getfloat("serial", "poll_interval")
        self.rawlog = RawLog(os.path.join(BASE_DIR, "data", "raw"), cfg.getfloat("logging", "raw_log_max_mb")) \
            if cfg.getboolean("logging", "raw_log") else None

    def run(self):
        import serial  # pyserial
        st = self.state
        while True:
            port = find_port(self.port_setting)
            if not port:
                st.port_open = False
                st.last_error = "Kein USB-Seriell-Adapter gefunden (/dev/ttyUSB*)"
                time.sleep(3)
                continue
            try:
                ser = serial.Serial(port, self.baud, bytesize=self.bytesize, parity=self.parity,
                                    stopbits=self.stopbits, timeout=0.3)
                st.port_name, st.port_open, st.last_error = port, True, ""
                log.info("Schnittstelle offen: %s @ %d Baud (%s)", port, self.baud,
                         "sendet Abfrage" if self.poll_cmd else "nur hoeren")
                asm = LineAssembler()
                last_poll = 0.0
                while True:
                    now = time.time()
                    # poll_interval = 0: Befehl nur einmal nach dem Verbinden senden
                    if self.poll_cmd and (last_poll == 0.0 or (self.poll_interval > 0 and now - last_poll >= self.poll_interval)):
                        ser.write(self.poll_cmd)
                        last_poll = now
                    data = ser.read(ser.in_waiting or 1)
                    if data:
                        st.last_rx = now
                        st.bytes_rx += len(data)
                        if self.rawlog and not st.parked:
                            self.rawlog.write(data)
                        if self.sniff:
                            sys.stdout.write(data.decode("latin-1"))
                            sys.stdout.flush()
                        for line in asm.feed(data.decode("latin-1")):
                            self._line(line, now)
                    else:
                        if asm.buf.strip() and now - st.last_rx > 0.5:
                            self._line(asm.flush(), now)
                        f = st.parser.flush_if_stale(now)
                        if f:
                            st.on_frame(f)
            except Exception as e:  # noqa
                st.port_open = False
                st.last_error = f"{type(e).__name__}: {e}"
                log.warning("Schnittstelle: %s - neuer Versuch in 5 s", st.last_error)
                try:
                    ser.close()
                except Exception:  # noqa
                    pass
                time.sleep(5)

    def _line(self, line, now):
        line = CTRL_CHARS.sub("", line)
        if line.strip():
            self.state.on_line(line)
        f = self.state.parser.feed(line, now)
        if f:
            self.state.on_frame(f)


# ---------------------------------------------------------------------------
# Demo: erzeugt Text im Format des echten BMS (Werte vom 07.11.2026 als Basis)
# ---------------------------------------------------------------------------

MODULE_IDS = ["00-00-b2-30", "00-00-b2-35", "00-00-b2-5d", "00-00-b2-31", "00-00-b3-25",
              "00-00-b2-36", "00-00-b2-5e", "00-00-b2-32", "00-00-b3-26", "00-00-b2-37",
              "00-00-b2-5f", "00-00-b2-33", "00-00-b3-27", "00-00-b2-38", "00-00-b2-60",
              "00-00-b2-34", "00-00-b3-28", "00-00-b2-39", "00-00-b2-61", "00-00-b3-29"]
NC_SENSORS = {(12, 0), (15, 1), (17, 0), (17, 1), (18, 1), (19, 0), (19, 1), (20, 0), (20, 1), (21, 0), (21, 1)}
WEAK = {(20, 1): 0.93, (12, 2): 0.96, (11, 2): 0.975}   # (Modul, Zelle) -> relative Kapazitaet


class BatterySim:
    def __init__(self, capacity=90.0):
        self.capacity = capacity
        self.soc_ah = 75.764
        self.current = 0.344
        self.temp = 20.0

    def step(self, dt_s, current):
        self.current = current
        self.soc_ah = max(0.0, min(self.capacity, self.soc_ah + current * dt_s / 3600))

    def cell_voltages(self):
        frac = self.soc_ah / self.capacity
        out = []
        for m in range(2, 22):
            row = []
            for c in range(3):
                rel = WEAK.get((m, c), 1.0)
                f = 1 - (1 - frac) / rel
                v = ocv_of(max(0, f) * 100) + self.current * 0.0012 + random.uniform(-0.0015, 0.0015)
                row.append(v)
            out.append(row)
        return out

    def text(self):
        cells = self.cell_voltages()
        lines = ["*" * 60, "Valore delle tensioni del pacco batterie", ""]
        flat = []
        for k, m in enumerate(range(2, 22)):
            temps = []
            for s in range(2):
                if (m, s) in NC_SENSORS:
                    temps.append("N.C.")
                else:
                    temps.append(f"{self.temp + random.uniform(-2.5, 2.5):.1f}")
            c = cells[k]
            flat.extend((v, MODULE_IDS[k], i + 1) for i, v in enumerate(c))
            lines.append(f"{MODULE_IDS[k]} {m:03d}    {c[0]:.3f}    {c[1]:.3f}    {c[2]:.3f}    {temps[0]:>5}    {temps[1]:>5}")
        lines.append("*" * 60)
        vtot = sum(v for v, _, _ in flat)
        lo = min(flat)
        hi = max(flat)
        sign = "+" if self.current >= 0 else "-"
        cur = f"{abs(self.current):.3f}"
        if cur.startswith("0"):
            cur = cur[1:]
        lines.append(f"SOC:    {self.soc_ah:.3f}A/h  LEM: {sign}   {cur:>7}A  PWM:       0%  Vtot:  {vtot:.3f}V")
        lines.append("Tl:   3.050V Til:    3.549V Tih:    3.649V")
        lines.append(f"Vmin:    {lo[0]:.3f}V {lo[1]} n     {lo[2]} Vmax:    {hi[0]:.3f}V {hi[1]} n     {hi[2]}")
        lines.append("Marcia attiva  S:   50")
        return "\r\n".join(lines) + "\r\n"


def ocv_of(soc):
    for (s0, v0), (s1, v1) in zip(OCV_TABLE, OCV_TABLE[1:]):
        if s0 <= soc <= s1:
            return v0 + (soc - s0) / (s1 - s0) * (v1 - v0)
    return OCV_TABLE[0][1] if soc < 0 else OCV_TABLE[-1][1]


def demo_profile(t_s):
    """Strom in A fuer simulierte Zeit: abwechselnd Fahrt, Ruhe, Laden."""
    phase = t_s % 7200
    if phase < 1500:
        return -18 - 10 * math.sin(phase / 40) + random.uniform(-6, 6)
    if phase < 3600:
        return -0.3
    if phase < 6600:
        return 26.0
    return -0.3


def prefill_demo_history(store, capacity, days=3):
    """Schreibt simulierte Historie (Fahrten/Ladungen) in die Demo-Datenbank."""
    if store.count()[0] > 100:
        return
    sim = BatterySim(capacity)
    sim.soc_ah = 80
    t = time.time() - days * 86400
    end = time.time() - 120
    rows = []
    day_plan = [(7 * 3600, 25 * 60, -20), (8 * 3600, 6 * 3600, -0.3), (17 * 3600, 30 * 60, -19),
                (18 * 3600, 90 * 60, 0), (20 * 3600, 150 * 60, 26)]
    day0 = t - (t % 86400)
    while t < end:
        sec = (t - day0) % 86400
        cur = -0.3
        for start, dur, c in day_plan:
            if start <= sec < start + dur:
                cur = c + (random.uniform(-8, 8) if c < -1 else 0)
        if cur > 0 and sim.soc_ah >= capacity - 0.2:
            cur = 0.0
        sim.step(30, cur)
        cells = [v for row in sim.cell_voltages() for v in row]
        vtot = sum(cells)
        vmin, vmax = min(cells), max(cells)
        rows.append((t, round(sim.soc_ah, 3), round(sim.soc_ah / capacity * 100, 1), round(cur, 3), round(vtot, 3),
                     round(vmin, 3), round(vmax, 3), round(vtot / len(cells), 4), round((vmax - vmin) * 1000, 1),
                     17.0, 23.0, 0, "Marcia attiva", json.dumps([round(v, 3) for v in cells]), "[]"))
        t += 30
    store.insert_many(rows)


class DemoFeeder(threading.Thread):
    def __init__(self, state):
        super().__init__(daemon=True)
        self.state = state
        self.sim = BatterySim(state.capacity)

    def run(self):
        st = self.state
        st.port_name, st.port_open = "DEMO", True
        t_sim = 0.0
        while True:
            self.sim.step(60, demo_profile(t_sim))   # 1 s echte Zeit = 1 min simuliert
            t_sim += 60
            text = self.sim.text()
            now = time.time()
            st.last_rx = now
            st.bytes_rx += len(text)
            for line in re.split(r"\r\n|\r|\n", clean_text(text)):
                if line.strip():
                    st.on_line(line)
                f = st.parser.feed(line, now)
                if f:
                    st.on_frame(f)
            time.sleep(2)


# ---------------------------------------------------------------------------
# Webserver
# ---------------------------------------------------------------------------

def make_handler(state):
    web_dir = os.path.join(BASE_DIR, "web")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.debug("web: " + fmt, *args)

        def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj):
            self._send(200, json.dumps(obj, ensure_ascii=False))

        def do_POST(self):  # noqa: N802
            # Einzige schreibende Aktion der Weboberflaeche: Software-Update anfordern.
            # Der Root-Dienst fiat-bms-update laedt dann NUR aus dem festen GitHub-Repo.
            if urlparse(self.path).path != "/api/update":
                return self._send(404, '{"fehler":"nicht gefunden"}')
            if state.parked:
                return self._send(409, json.dumps({"fehler": "Parkmodus - Update erst mit Strom"}))
            try:
                with open(os.path.join(PARK_DIR, "update-request"), "w") as fh:
                    fh.write(str(time.time()))
            except OSError as e:
                return self._send(500, json.dumps({"fehler": "Update-Dienst nicht eingerichtet: " + str(e)}))
            return self._json({"ok": True, "hinweis": "Update gestartet"})

        def do_GET(self):  # noqa: N802
            url = urlparse(self.path)
            q = parse_qs(url.query)
            try:
                if url.path in ("/", "/index.html"):
                    with open(os.path.join(web_dir, "index.html"), "rb") as fh:
                        return self._send(200, fh.read(), "text/html; charset=utf-8")
                if url.path == "/manifest.json":
                    return self._json({"name": "Fiat BMS", "short_name": "Fiat BMS", "start_url": "/",
                                       "display": "standalone", "background_color": "#151514",
                                       "theme_color": "#151514", "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}]})
                if url.path == "/icon.svg":
                    with open(os.path.join(web_dir, "icon.svg"), "rb") as fh:
                        return self._send(200, fh.read(), "image/svg+xml")
                if url.path == "/api/live":
                    with state.lock:
                        latest = state.latest
                    return self._json({"status": state.status(), "frame": latest, "park": state.parked,
                                       "alter_s": round(time.time() - latest["ts"], 1) if latest else None})
                if url.path == "/api/history":
                    hours = float(q.get("hours", ["24"])[0])
                    rows = state.store.query(time.time() - hours * 3600)
                    rows = downsample(rows, 600)
                    keys = ["ts", "soc_ah", "soc_pct", "current", "vtot", "vmin", "vmax", "avg", "delta_mv", "tmin", "tmax"]
                    return self._json({k: [r[i] for r in rows] for i, k in enumerate(keys)})
                if url.path == "/api/sessions":
                    days = float(q.get("days", ["30"])[0])
                    rows = state.store.query(time.time() - days * 86400)
                    sessions, stats = compute_sessions(rows, state.capacity)
                    return self._json({"sessions": list(reversed(sessions))[:100], "stats": stats, "tage": days})
                if url.path == "/api/ri":
                    days = float(q.get("days", ["30"])[0])
                    rows = state.store.query(time.time() - days * 86400, "ts, current, cells")
                    with state.lock:
                        f = state.latest or {}
                    ids = [m.get("id", "") for m in f.get("modules", [])]
                    return self._json(dict(internal_resistance(rows, ids), tage=days))
                if url.path == "/api/update":
                    return self._json(update_info(check=q.get("check", ["0"])[0] == "1"))
                if url.path == "/api/nutz":
                    m = state.nutz_model
                    return self._json({"quelle": m["quelle"], "n_ruhe": m["n_ruhe"], "n_last": m["n_last"],
                                       "i_ref": state.nutz_iref, "u_grenze": state.nutz_ulim,
                                       "u0": [[round(a, 1), round(b, 3)] for a, b in m["u0"]],
                                       "r_baender": [{"t_von": lo, "t_bis": hi, "r_mohm": round(r, 2), "n": n}
                                                     for lo, hi, r, n in m["r_bands"]],
                                       "grenze_je_temp": {str(t): nutz_floor(m, t, state.nutz_iref, state.nutz_ulim)
                                                          for t in (-5, 0, 5, 10, 15, 20, 25)}})
                if url.path == "/api/raw":
                    with state.lock:
                        raw = list(state.raw)[-300:]
                    return self._json({"lines": [[round(t, 2), l] for t, l in raw]})
                if url.path == "/api/export.csv":
                    hours = float(q.get("hours", ["168"])[0])
                    rows = state.store.query(time.time() - hours * 3600,
                                             "ts, soc_ah, soc_pct, current, vtot, vmin, vmax, avg, delta_mv, tmin, tmax, cells")
                    out = io.StringIO()
                    w = csv.writer(out, delimiter=";")
                    w.writerow(["zeit", "soc_ah", "soc_pct", "strom_a", "vtot_v", "vmin_v", "vmax_v", "mittel_v",
                                "delta_mv", "tmin_c", "tmax_c"] + [f"zelle_{i + 1}" for i in range(60)])
                    for r in rows:
                        cells = json.loads(r[11] or "[]")
                        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r[0]))] +
                                   [("" if v is None else str(v).replace(".", ",")) for v in r[1:11]] +
                                   [str(v).replace(".", ",") for v in cells])
                    return self._send(200, out.getvalue(), "text/csv; charset=utf-8",
                                      {"Content-Disposition": "attachment; filename=fiat-bms.csv"})
                return self._send(404, '{"fehler":"nicht gefunden"}')
            except Exception as e:  # noqa
                log.exception("Webfehler")
                return self._send(500, json.dumps({"fehler": str(e)}))

    return Handler


# ---------------------------------------------------------------------------
# Selbsttest mit dem Format aus der Tera-Term-Ausgabe vom 07.11.2026
# ---------------------------------------------------------------------------

SAMPLE = """\x1b[2J\x1b[H**********************************************************
Valore delle tensioni del pacco batterie

00-00-b2-30 002    3.895    3.897    3.896     20.2     20.2
00-00-b2-35 003    3.895    3.897    3.896     21.5     21.2
00-00-b2-5d 004    3.897    3.897    3.898     17.0     17.7
00-00-b2-31 005    3.897    3.896    3.898     21.4     21.9
00-00-b3-25 006    3.896    3.896    3.896     22.2     22.8
00-00-b2-36 007    3.898    3.898    3.898     21.0     20.6
00-00-b2-5e 008    3.900    3.898    3.897     18.7     19.2
00-00-b2-32 009    3.898    3.897    3.895     22.1     22.1
00-00-b3-26 010    3.895    3.896    3.896     22.5     22.5
00-00-b2-37 011    3.898    3.900    3.874     20.6     20.0
00-00-b2-5f 012    3.898    3.898    3.862     N.C.     20.2
00-00-b2-33 013    3.895    3.895    3.897     22.2     22.5
00-00-b3-27 014    3.897    3.896    3.894     22.3     21.9
00-00-b2-38 015    3.897    3.896    3.892     19.5     N.C.
00-00-b2-60 016    3.895    3.896    3.897     20.2     20.2
00-00-b2-34 017    3.896    3.896    3.895     N.C.     N.C.
00-00-b3-28 018    3.896    3.895    3.896     21.5     N.C.
00-00-b2-39 019    3.897    3.897    3.894     N.C.     N.C.
00-00-b2-61 020    3.898    3.847    3.895     N.C.     N.C.
00-00-b3-29 021    3.896    3.896    3.891     N.C.     N.C.
**********************************************************
SOC:    75.764A/h  LEM: +      .344A  PWM:       0%  Vtot:  233.708V
Tl:   3.050V Til:    3.549V Tih:    3.649V
Vmin:    3.847V 00-00-b2-61 n     2 Vmax:    3.900V 00-00-b2-5e n     1
Marcia attiva  S:   50
"""


SAMPLE_CHARGED = """************************************************************
Valore delle tensioni del pacco batterie

00-00-b2-35 002     4.135     4.136     4.136      13.3      13.0
00-00-b2-30 003     4.135     4.136     4.135      13.4      13.7
00-00-b2-5d 004     4.136     4.138     4.138      10.5      10.5
00-00-b2-36 005     4.138     4.135     4.138      12.9      12.7
00-00-b3-25 006     4.134     4.134     4.134      16.0      16.4
00-00-b2-31 007     4.136     4.138     4.136      14.6      15.2
00-00-b2-5e 008     4.135     4.136     4.138      10.9      10.9
00-00-b2-37 009     4.136     4.138     4.112      12.7      12.4
00-00-b3-26 010     4.135     4.134     4.134      16.0      16.0
00-00-b2-32 011     4.138     4.138     4.134      15.3      15.5
00-00-b2-5f 012     4.138     4.138     4.096       N.C.      11.6
00-00-b2-38 013     4.136     4.135     4.135      12.3      N.C.
00-00-b3-27 014     4.135     4.135     4.130      15.9      15.2
00-00-b2-33 015     4.135     4.135     4.134      15.9      16.0
00-00-b2-60 016     4.134     4.138     4.136      11.3      11.5
00-00-b2-39 017     4.136     4.138     4.135       N.C.      N.C.
00-00-b3-28 018     4.133     4.133     4.133      14.9      N.C.
00-00-b2-34 019     4.135     4.135     4.135       N.C.      N.C.
00-00-b2-61 020     4.138     4.114     4.136       N.C.      N.C.
00-00-b3-29 021     4.133     4.133     4.132       N.C.      N.C.
************************************************************
SOC:    90.000A/h  LEM: -     .190A  PWM:        0%   Vtot:   248.079V
Tl:    2.897V Til:    3.372V Tih:    3.467V Fine Carica OK
Vmed:    4.135V   Shunt:    4.135V 00-00-b2-36 n    2
Equilibratura di fine carica attiva. Ciclo n.   45 S:   12
"""

# Fremdes Fahrzeug (Module b4/b5), 02.03.2018, Frost, BMS gesperrt (Quelle: "BMS ausgelesen am 2.3.18.pdf")
SAMPLE_BLOCCO = """FW Version EXT_I.4.7.4.FR.MUX
Inizializzazione....
OK!
Trasmettere t per ottenere lo stato delle tensioni.
Trasmettere Config per entrare in Configuration Mode.
************************************************************
Valore delle tensioni del pacco batterie
00-00-b4-42 002        3.981   4.000   4.011 -   2.5 -   2.5
00-00-b4-29 003        3.973   3.973   3.973 -   6.3 -   6.4
00-00-b5-14 004        3.966   3.977   3.973 -   6.4 -   6.9
00-00-b4-43 005        4.006   3.988   4.011 -   2.5 -   2.3
00-00-b5-19 006        3.969   4.008   4.007 -   2.5 -   2.5
00-00-b4-2a 007        3.974   3.967   3.966 -   6.4 -   6.3
00-00-b5-15 008        3.967   3.972   3.973 -   6.9 -   6.8
00-00-b4-44 009        4.008   4.019   3.974 -   2.5 -   2.1
00-00-b5-1a 010        3.981   3.991   3.979 -   2.5 -   2.5
00-00-b4-2b 011        4.008   3.972   3.991 -   6.0 -   6.1
00-00-b5-16 012        3.990   3.974   3.973 -   6.8 -   6.7
00-00-b4-45 013        3.973   3.977   3.950 -   2.5 -   2.5
00-00-b5-1b 014        3.973   3.974   3.975 -   2.5 -   2.5
00-00-b4-2c 015        3.968   4.008   3.996 -   5.8     N.C.
00-00-b5-17 016        3.972   4.007   3.996 -   6.9 -   7.1
00-00-b4-46 017        3.991   3.975   3.975     N.C.    N.C.
00-00-b5-1c 018   3.973   3.977   3.989 -   2.5    N.C.
00-00-b4-2d 019   3.946   3.979    3.991    N.C.    N.C.
00-00-b5-18 020   3.981   3.972   3.974     N.C.   N.C.
00-00-b5-1d 021   4.005   3.975    3.973    N.C.   N.C.
************************************************************
SOC:   .000A/h LEM: + 1.173A PWM:           0)%. Vtot: 238.941V
Tl: 2.592V Til: 3.017V Tih: 3.102V
Vmin: 3.946V Vmed: 3.982V Vmax: 4.019V Tmed:-              4.5C
Autonomia terminata: veicolo in blocco S:   45
"""

# Fusszeile mit Zelladresse bei Vmin/Vmax (Quelle: Equi-Befehle.pdf)
SAMPLE_EQUI_FOOT = """SOC: 89.998A/h LEM: + 1.173A PWM: 0% Vtot: 247.570V
Tl: 2.805V Til: 3.265V Tih: 3.357V
Vmin: 4.041V 00-00-b4-4f n 1 Vmax: 4.145V 00-00-b4-7d n 3
Marcia attiva S: 50
"""



def selftest():
    p = FrameParser(90, 1)
    frames = []
    for line in re.split(r"\r\n|\r|\n", clean_text(SAMPLE * 2)):
        f = p.feed(line)
        if f:
            frames.append(f)
    f = p.flush_if_stale(time.time() + 10)
    if f:
        frames.append(f)
    assert len(frames) == 2, f"erwartet 2 Datensaetze, erhalten {len(frames)}"
    f = frames[0]
    checks = [
        ("Zellen", f["n_cells"], 60),
        ("Module", len(f["modules"]), 20),
        ("SOC Ah", f["soc_ah"], 75.764),
        ("SOC %", f["soc_pct"], 84.2),
        ("Strom A", f["current"], 0.344),
        ("Vtot", f["vtot"], 233.708),
        ("Vmin", f["vmin"], 3.847),
        ("Vmin Zelle", f["vmin_ref"], [20, 2]),
        ("Vmax", f["vmax"], 3.9),
        ("Delta mV", f["delta_mv"], 53.0),
        ("Temp. N.C.", f["temps_nc"], 11),
        ("Tl", f["tl"], 3.05),
    ]
    ok = True
    for name, got, want in checks:
        good = got == want if not isinstance(want, float) else abs(got - want) < 0.001
        ok &= good
        print(f"  {'OK ' if good else 'FEHLER'}  {name:12s} = {got}  (erwartet {want})")
    print(f"  Summe Zellen {f['sum_cells']} V vs. Vtot {f['vtot']} V")

    # Zweites Format (Ende der Ladung, Ausgabe vom 09.11.2026)
    p2 = FrameParser(90, 1)
    f2 = None
    for line in SAMPLE_CHARGED.split("\n"):
        f2 = p2.feed(line) or f2
    checks2 = [("Ladeende Zellen", f2 and f2["n_cells"], 60), ("Ladeende SOC %", f2 and f2["soc_pct"], 100.0),
               ("Ladeende Zyklus", f2 and f2.get("ciclo"), 45), ("Ladeende Vmin", f2 and f2["vmin_ref"], [12, 3]),
               ("Ladeende unbek.", p2.lines_unparsed, 0)]
    for name, got, want in checks2:
        good = got == want
        ok &= good
        print(f"  {'OK ' if good else 'FEHLER'}  {name:15s} = {got}  (erwartet {want})")

    # Minus-Temperaturen, PWM-Klammer, Sperrmeldung, Firmware, Tmed (Backlog L0-L6)
    p3 = FrameParser(90, 1, 3.05)
    f3 = None
    for line in SAMPLE_BLOCCO.split("\n"):
        f3 = p3.feed(line) or f3
    m2 = f3 and f3["modules"][0]
    checks3 = [("Minus-Temp b4-42", m2 and m2["temps"], [-2.5, -2.5]),
               ("Temp b4-2c", f3 and f3["modules"][13]["temps"], [-5.8, None]),
               ("Tmin", f3 and f3["tmin"], -7.1), ("Tmed", f3 and f3.get("tmed"), -4.5),
               ("PWM", f3 and f3.get("pwm"), 0), ("SOC Ah", f3 and f3.get("soc_ah"), 0.0),
               ("Sperre", f3 and f3.get("alarm"), "soc0"), ("S", f3 and f3.get("s"), 45),
               ("TotC", f3 and f3.get("totc"), 0.85), ("Firmware", p3.fw, "EXT_I.4.7.4.FR.MUX"),
               ("Blocco unbek.", p3.lines_unparsed, 0)]
    p4 = FrameParser(90, 1, 3.05)
    p4.modules = {2: {"nr": 2, "id": "00-00-b4-4f", "cells": [4.041, 4.1, 4.1], "temps": []}}
    f4 = None
    for line in SAMPLE_EQUI_FOOT.split("\n"):
        f4 = p4.feed(line) or f4
    checks3 += [("Equi Vmin-ID", f4 and f4["bms_vmin"], {"v": 4.041, "id": "00-00-b4-4f", "n": 1}),
                ("Equi TotC", f4 and f4.get("totc"), 0.92)]
    for name, got, want in checks3:
        good = got == want
        ok &= good
        print(f"  {'OK ' if good else 'FEHLER'}  {name:15s} = {got}  (erwartet {want})")
    # Sicherheitscheck: Zellspannungen duerfen durch den Minus-Fix nicht veraendert werden
    good = f3 and f3["modules"][0]["cells"] == [3.981, 4.0, 4.011]
    ok &= bool(good)
    print(f"  {'OK ' if good else 'FEHLER'}  Zellen unveraendert")

    # Datenstrom in zufaellig zerteilten Paketen, normal und mit Cursor-Steuerung
    body = SAMPLE.replace("\x1b[2J\x1b[H", "").split("\n")
    variants = {
        "Zeilenumbrueche": SAMPLE.replace("\n", "\r\n") * 3,
        "Cursor-Steuerung": ("\x1b[2J" + "".join(f"\x1b[{i + 1};1H{l}\x1b[K" for i, l in enumerate(body))) * 3,
    }
    rnd = random.Random(1)
    for name, stream in variants.items():
        p, asm, n, i = FrameParser(90, 1), LineAssembler(), 0, 0
        while i < len(stream):
            k = rnd.randint(1, 64)
            for line in asm.feed(stream[i:i + k]):
                n += 1 if p.feed(line) else 0
            i += k
        n += 1 if p.feed(asm.flush()) else 0
        n += 1 if p.flush_if_stale(time.time() + 10) else 0
        good = n == 3 and p.lines_unparsed == 0
        ok &= good
        print(f"  {'OK ' if good else 'FEHLER'}  Strom {name}: {n} Datensaetze, {p.lines_unparsed} unbekannte Zeilen")
    # SOH: Vollladung -> Ruhe -> Fahrt 50 Ah -> 2 h Ruhe (Ruhespannung 3,78 V = 50 %)
    rows = []
    t0 = 1_800_000_000
    def row(t, ah, avg):
        return (t, ah, round(ah / 90 * 100, 1), 0.0, avg * 60, avg, avg, avg, 10, 10, 12)
    ah = 80.0
    for i in range(0, 3600, 10):              # Laden 80 -> 90 Ah
        rows.append(row(t0 + i, ah + i / 360, 4.05))
    t = t0 + 3600
    for i in range(0, 1800, 10):              # Ruhe voll
        rows.append(row(t + i, 90.0, 4.15))
    t += 1800
    for i in range(0, 3000, 10):              # Fahrt 60 A, 50 Ah
        rows.append(row(t + i, 90.0 - 50 * i / 3000, 3.75))
    t += 3000
    for i in range(0, 7800, 10):              # 2 h 10 min Ruhe
        rows.append(row(t + i, 40.0, 3.78))
    _, st = compute_sessions(rows, 90)
    checks5 = [("SOH n", st.get("soh_n"), 1), ("SOH %", st.get("soh_pct"), 100),
               ("SOH Kap. Ah", st.get("kapazitaet_schaetzung_ah"), 100.0)]
    _, st2 = compute_sessions(rows[:-400], 90)   # nur ~1 h Ruhe -> keine Messung
    checks5.append(("SOH <2h Ruhe", st2.get("soh_n"), 0))
    # Pi im Stand aus: Datenluecke 3 h statt aufgezeichneter Ruhe, erster Wert danach = Ruhewert
    t_end = rows[-781][0]
    gap_rows = rows[:-780] + [row(t_end + 3 * 3600, 40.0, 3.78)] + [row(t_end + 3 * 3600 + 10 * k, 40.0, 3.78) for k in range(1, 5)]
    _, st3 = compute_sessions(gap_rows, 90)
    checks5.append(("SOH Luecke 3 h", (st3.get("soh_n"), st3.get("soh_pct")), (1, 100)))
    # kurze Luecke 1 h -> keine Messung
    gap_rows2 = rows[:-780] + [row(t_end + 3600, 40.0, 3.78)] + [row(t_end + 3600 + 10 * k, 40.0, 3.78) for k in range(1, 5)]
    _, st4 = compute_sessions(gap_rows2, 90)
    checks5.append(("SOH Luecke 1 h", st4.get("soh_n"), 0))
    # kurze Fahrt: 15 Ah, danach 3 h Luecke bei 4,05 V (= 85 %) -> Hub 15 %, vorlaeufig
    base = rows[:540]                 # Laden + Ruhe voll
    t1 = base[-1][0]
    short = base + [row(t1 + 10 * k, 90.0 - 15 * k / 90, 3.95) for k in range(1, 91)]
    t2 = short[-1][0] + 3 * 3600
    short += [row(t2 + 10 * k, 75.0, 4.05) for k in range(5)]
    _, st5 = compute_sessions(short, 90)
    checks5.append(("SOH kurz", (st5.get("soh_n"), st5.get("soh_pct"), st5.get("soh_guete")), (1, 100, "vorlaeufig")))
    # Unsicherheit = 3 Pkt / 15 Pkt Hub = 20 %
    checks5.append(("SOH Unsich. kurz", st5.get("soh_unsicherheit_pct"), 20))
    for name, got, want in checks5:
        good = got == want
        ok &= good
        print(f"  {'OK ' if good else 'FEHLER'}  {name:15s} = {got}  (erwartet {want})")

    # Ladeprognose: 45 Ah fehlen, 27 A Ladestrom -> 100 min
    h = deque(); fr = None
    for i in range(0, 301, 10):
        fr = {"ts": 1000.0 + i, "soc_ah": 45.0 - 27 * (300 - i) / 3600}
        add_charge_eta(fr, h, 90)
    good = fr.get("eta_min") == 100 and fr.get("lade_a") == 27.0
    ok &= good
    print(f"  {'OK ' if good else 'FEHLER'}  Ladeprognose    = {fr.get('eta_min')} min bei {fr.get('lade_a')} A  (erwartet 100 min, 27 A)")

    # Parkmodus: Schreiben aus, Lesen geht weiter, danach wieder an
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        stp = Store(os.path.join(td, "t.db"))
        fr = {"ts": 1.0, "soc_ah": 50.0, "cells": [], "modules": []}
        stp.insert(fr)
        p_ok = stp.park()
        jm = stp.db.execute("PRAGMA journal_mode").fetchone()[0]
        stp.insert(dict(fr, ts=2.0))                    # muss ignoriert werden
        n_park = len(stp.query(0))
        wal_gone = not os.path.exists(os.path.join(td, "t.db-wal"))
        r_ok = stp.resume()
        stp.insert(dict(fr, ts=3.0))
        n_after = len(stp.query(0))
        good = p_ok and jm == "delete" and n_park == 1 and wal_gone and r_ok and n_after == 2
        ok &= good
        print(f"  {'OK ' if good else 'FEHLER'}  Parkmodus DB    = Journal {jm}, im Park {n_park} Zeile(n), WAL weg {wal_gone}, danach {n_after}")

    # Fahrten zusammenfassen: Fahrt 10 min, Einkauf 1 h, Rueckfahrt 10 min -> eine Fahrt (2 Teile);
    # zweite Rueckfahrt nach 3 h Pause -> eigene Fahrt. Bergab 3 min Rekuperation zaehlt nicht als Laden.
    def r_(t, ah):
        return (t, ah, round(ah / 90 * 100, 1), 0.0, 225.0, 3.7, 3.7, 3.75, 10, 10, 12)
    trip, t, ah = [], 2_000_000_000, 70.0
    for k in range(60):                       # 10 min, -40 A
        ah -= 40 * 10 / 3600; trip.append(r_(t, ah)); t += 10
    for k in range(18):                       # 3 min bergab, +20 A
        ah += 20 * 10 / 3600; trip.append(r_(t, ah)); t += 10
    t += 3600                                 # 1 h Einkauf (Pi aus)
    for k in range(60):
        ah -= 40 * 10 / 3600; trip.append(r_(t, ah)); t += 10
    t += 3 * 3600                             # 3 h Pause
    for k in range(60):
        ah -= 40 * 10 / 3600; trip.append(r_(t, ah)); t += 10
    ss, _ = compute_sessions(trip, 90)
    fz = [x for x in ss if x["typ"] == "Fahrt"]
    lz = [x for x in ss if x["typ"] == "Laden"]
    good = len(fz) == 2 and not lz and fz[0]["teile"] == 2 and abs(fz[0]["rekup_kwh"] - 0.22) < 0.03
    ok &= good
    print(f"  {'OK ' if good else 'FEHLER'}  Fahrten verbinden = {len(fz)} Fahrten, {len(lz)} Ladungen, "
          f"Teile {fz[0]['teile'] if fz else '-'}, Rekuperation {fz[0].get('rekup_kwh') if fz else '-'} kWh (erwartet 2, 0, 2, ~0,22)")

    # Innenwiderstand: Lastsprung 0 -> 100 A, Zelle 2 faellt 0,4 V, die anderen 0,2 V -> 4 bzw. 2 mOhm
    ri_rows = []
    for k in range(6):
        cur = 0.0 if k % 2 == 0 else 100.0
        u = [3.8 - (0.2 if cur else 0), 3.8 - (0.4 if cur else 0), 3.8 - (0.2 if cur else 0)]
        ri_rows.append((1000.0 + 10 * k, cur, json.dumps(u)))
    ri = internal_resistance(ri_rows, ["00-00-b2-61"])
    rz = {c["z"]: c["r_mohm"] for c in ri["zellen"]}
    good = rz == {1: 2.0, 2: 4.0, 3: 2.0} and ri["lastspruenge"] == 5
    ok &= good
    print(f"  {'OK ' if good else 'FEHLER'}  Innenwiderstand = {rz}, {ri['lastspruenge']} Spruenge (erwartet 2/4/2 mOhm, 5)")

    # Nutzbarer SOC: Startwerte, 10 °C -> R 6,65 mOhm (zwischen 7,5 und 5,8), Grenze bei 100 A / 3,0 V
    m0 = learn_nutz([])
    fl10 = nutz_floor(m0, 10.0, 100, 3.0)
    fl25 = nutz_floor(m0, 25.0, 100, 3.0)
    fr = {"soc_pct": 70.0, "tmin": 25.0}
    add_nutz(fr, m0, 100, 3.0, 90)
    good = m0["quelle"] == "Startwerte" and 25 < fl10 < 50 and fl25 == 15.0 and fr["soc_nutz"] == round((70 - 15) / 85 * 100, 1)
    ok &= good
    print(f"  {'OK ' if good else 'FEHLER'}  Nutzbarer SOC   = Grenze 10 °C {fl10} %, 25 °C {fl25} %, nutzbar {fr.get('soc_nutz')} %  (erwartet 25–50 / 15 / 64,7)")
    # Lernen: Ruhepunkte 60 % = 3,60 V, Lastpunkte 12 °C: 100 A -> vmin 3,0 V (R = 6 mOhm)
    lr = []
    for k in range(10):
        lr.append((1000.0 + 20 * k, 62.0, 0.5, 3.60, 12.0, 14.0))
    for k in range(30):
        lr.append((2000.0 + 20 * k, 62.0, 100.0, 3.00, 12.0, 14.0))
    m1 = learn_nutz(lr)
    r12 = [b for b in m1["r_bands"] if b[0] == 10][0]
    good = m1["quelle"] == "gelernt" and abs(r12[2] - 6.0) < 0.05 and r12[3] == 30
    ok &= good
    print(f"  {'OK ' if good else 'FEHLER'}  Nutz lernen     = R(10–15 °C) {round(r12[2], 2)} mOhm aus {r12[3]} Punkten  (erwartet 6,0 / 30)")

    print("Selbsttest", "bestanden" if ok else "FEHLGESCHLAGEN")
    return ok


# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Fiat 500 Micro-Vett BMS-Logger")
    ap.add_argument("--config", default=os.path.join(BASE_DIR, "config.ini"))
    ap.add_argument("--demo", action="store_true", help="Simulierte Daten statt Schnittstelle")
    ap.add_argument("--sniff", action="store_true", help="Rohdaten im Terminal ausgeben")
    ap.add_argument("--selftest", action="store_true", help="Parser pruefen und beenden")
    ap.add_argument("--port", type=int, help="Webport ueberschreiben")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.selftest:
        sys.exit(0 if selftest() else 1)

    cfg = load_config(args.config)
    db_name = "demo.db" if args.demo else "bms.db"
    store = Store(os.path.join(BASE_DIR, "data", db_name))
    state = State(cfg, store, demo=args.demo)
    # Parkmodus (bms_park.py): SIGUSR1 = Schreiben beenden, SIGUSR2 = Schreiben wieder an.
    # Signal-Handler nur Merker setzen; die Arbeit macht ein eigener Thread (keine DB-Zugriffe im Handler).
    park_req = threading.Event()

    def on_sig(signum, _frame):
        park_req.set()
    signal.signal(signal.SIGUSR1, on_sig)
    signal.signal(signal.SIGUSR2, on_sig)

    def park_watch():
        while True:
            park_req.wait(2.0)
            park_req.clear()
            want = os.path.exists(PARK_FLAG)     # Merker ist massgeblich, Signal weckt nur auf
            if want != state.parked:
                state.set_park(want, "Merker " + ("gesetzt" if want else "entfernt"))
    threading.Thread(target=park_watch, daemon=True).start()

    def nutz_loop():
        time.sleep(20)
        while True:
            state.refresh_nutz()
            time.sleep(900)
    threading.Thread(target=nutz_loop, daemon=True).start()

    if args.demo:
        prefill_demo_history(store, state.capacity)
        DemoFeeder(state).start()
    else:
        SerialReader(state, sniff=args.sniff).start()

    if args.sniff:
        log.info("Rohdaten-Modus: Ausgabe der Schnittstelle folgt (Strg+C beendet)")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            return

    port = args.port or cfg.getint("web", "port")
    httpd = ThreadingHTTPServer(("0.0.0.0", port), make_handler(state))
    log.info("Weboberflaeche: http://<Pi-Adresse>:%d  (%s)", port, "DEMO" if args.demo else state.status()["modus"])
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
