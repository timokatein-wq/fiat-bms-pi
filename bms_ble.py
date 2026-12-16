#!/usr/bin/env python3
"""
Fiat BMS - Bluetooth-Dienst (BLE GATT-Server) fuer den Raspberry Pi
===================================================================

Holt die Daten vom laufenden Logger (http://127.0.0.1:8080) und stellt sie
per Bluetooth Low Energy fuer die Android-App bereit. Der Dienst ist
NUR LESEND: Er kann keine Befehle an das BMS weitergeben.

Protokoll (alle Texte UTF-8, JSON). Nur lesend. Ausnahmen: "time" stellt die Systemuhr; "wifi_connect" wechselt zu einem bereits gespeicherten WLAN.
  Service   6f9a0001-5c2b-4b8e-9f1a-3d7e2a6c4b10
  LIVE      6f9a0002-...  read/notify  kompakte Live-Werte (alle 5 s)
  CMD       6f9a0003-...  write        {"c":"cells"} | {"c":"sess"} | {"c":"stat"} | {"c":"ri"} | {"c":"wifi"} | {"c":"wifi_connect","n":<gespeichertes WLAN>} | {"c":"hist","since":<unix>} | {"c":"time","t":<unix>}
  DATA      6f9a0004-...  notify       Antwort in Paketen: "<id>|<nr>|<anzahl>|<teil>"

Aufruf:  python3 bms_ble.py          (laeuft als Dienst fiat-bms-ble)
"""

import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request

import dbus
import dbus.exceptions
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

log = logging.getLogger("fiat-bms-ble")

API = "http://127.0.0.1:8080"
SERVICE_UUID = "6f9a0001-5c2b-4b8e-9f1a-3d7e2a6c4b10"
LIVE_UUID = "6f9a0002-5c2b-4b8e-9f1a-3d7e2a6c4b10"
CMD_UUID = "6f9a0003-5c2b-4b8e-9f1a-3d7e2a6c4b10"
DATA_UUID = "6f9a0004-5c2b-4b8e-9f1a-3d7e2a6c4b10"
LOCAL_NAME = "Fiat-BMS"
CHUNK = 160          # Nutzdaten je Paket (passt bei MTU >= 185)
LIVE_PERIOD_MS = 2000   # Live-Werte an die App alle 2 s (Entscheidung Timo 09.12.2026)

BLUEZ = "org.bluez"
GATT_MANAGER = "org.bluez.GattManager1"
AD_MANAGER = "org.bluez.LEAdvertisingManager1"
DBUS_OM = "org.freedesktop.DBus.ObjectManager"
DBUS_PROP = "org.freedesktop.DBus.Properties"
GATT_SERVICE = "org.bluez.GattService1"
GATT_CHRC = "org.bluez.GattCharacteristic1"
AD_IFACE = "org.bluez.LEAdvertisement1"


def http_json(path, timeout=4):
    with urllib.request.urlopen(API + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def r(v, d=2):
    return None if v is None else round(v, d)


def temp_module(f, pick):
    """Modul-ID (z. B. "b2-61") mit der niedrigsten (min) bzw. hoechsten (max) Temperatur."""
    best = None
    for m in f.get("modules", []):
        for t in m.get("temps", []):
            if t is not None and (best is None or pick(t, best[0]) == t and t != best[0]):
                best = (t, m.get("id", "")[-5:])
    return best[1] if best else None


def compact_live():
    """Kurze Live-Werte, damit sie in ein BLE-Paket passen."""
    try:
        d = http_json("/api/live")
    except Exception as e:  # noqa
        return {"ok": 0, "err": "Logger nicht erreichbar"}
    f, st = d.get("frame"), d.get("status", {})
    park = 1 if d.get("park") else 0
    if not f:
        out = {"ok": 0, "err": st.get("fehler") or "warte auf BMS", "port": int(bool(st.get("port_offen")))}
        if park:
            out["park"] = 1
        return out
    out = {
        "ok": 1,
        "age": int(d.get("alter_s") or 0),
        "soc": r(f.get("soc_pct"), 1), "ah": r(f.get("soc_ah"), 2),
        "i": r(f.get("current"), 2), "v": r(f.get("vtot"), 2),
        "mn": r(f.get("vmin"), 3), "mx": r(f.get("vmax"), 3), "d": r(f.get("delta_mv"), 0),
        "mnr": f.get("vmin_ref"),
        "tn": r(f.get("tmin"), 1), "tx": r(f.get("tmax"), 1), "nc": f.get("temps_nc"),
        "tnm": temp_module(f, min), "txm": temp_module(f, max),
        "mxr": f.get("vmax_ref"), "tl": r(f.get("tl"), 3),
        "cy": f.get("ciclo"), "m": (f.get("mode") or "")[:26], "fc": f.get("fine_carica"),
        "t": int(f.get("ts", time.time())),
        "al": f.get("alarm"), "tc": r(f.get("totc"), 3), "til": r(f.get("til"), 3),
        "eta": f.get("eta_min"), "la": f.get("lade_a"),
        "sn": r(f.get("soc_nutz"), 1), "sg": r(f.get("soc_grenze"), 1), "nk": r(f.get("nutz_kwh"), 2),
        "park": park or None, "usv": 1 if st.get("usv_status") == "USV-Board ohne Eingang" else None,
    }
    out = {k: v for k, v in out.items() if v not in (None, "")}
    # Ein Notify muss in ein ATT-Paket passen (MTU 247 -> 244 Byte), sonst kommt es abgeschnitten an.
    # Unwichtige Felder zuerst weglassen, bis es passt.
    for k in LIVE_DROP_ORDER:
        if len(to_bytes(out)) <= LIVE_MAX_BYTES:
            break
        out.pop(k, None)
    return out


LIVE_MAX_BYTES = 240
LIVE_DROP_ORDER = ["mxr", "fc", "tl", "txm", "tc", "cy", "nc", "tx", "mx", "age", "la", "sg", "tnm", "mnr"]


TIME_MIN = 1767225600     # 01.01.2026
TIME_MAX = 4102444800     # 01.01.2100
TIME_TOLERANCE_S = 120


def set_clock(t):
    """Einzige schreibende Funktion des Dienstes: Systemuhr vom Handy stellen.
    Kein Pfad zum BMS. Nur bei plausiblem Datum und Abweichung > 2 min."""
    try:
        t = float(t)
    except (TypeError, ValueError):
        return {"c": "time", "set": False, "err": "keine Zahl"}
    if not (TIME_MIN <= t <= TIME_MAX):
        return {"c": "time", "set": False, "err": "Datum unplausibel"}
    diff = round(t - time.time())
    if abs(diff) <= TIME_TOLERANCE_S:
        return {"c": "time", "set": False, "diff": diff}
    try:
        time.clock_settime(time.CLOCK_REALTIME, t)
    except Exception as e:  # noqa
        return {"c": "time", "set": False, "diff": diff, "err": str(e)}
    log.info("Uhrzeit vom Handy gestellt, Abweichung %d s", diff)
    if os.path.exists("/dev/rtc0"):
        try:
            # hwclock -w schreibt nur die Echtzeituhr (DS3231) und /etc/adjtime. Im Parkmodus ist
            # das Dateisystem nur lesend -> dann ohne adjtime-Datei (nichts auf die SD-Karte).
            r = subprocess.run(["hwclock", "-w"], timeout=10, check=False, capture_output=True)
            if r.returncode != 0:
                subprocess.run(["hwclock", "-w", "--utc", "--noadjfile"], timeout=10, check=False)
        except Exception:  # noqa
            pass
    return {"c": "time", "set": True, "diff": diff}


# ---------------------------------------------------------------------------
# WLAN (Ausnahme von "nur lesend", Entscheidung Timo 04.12.2026):
# Netze in Reichweite anzeigen und zu einem BEREITS GESPEICHERTEN WLAN wechseln.
# Keine Passwoerter ueber Bluetooth, kein Anlegen/Loeschen von Netzen, kein Pfad zum BMS.
# ---------------------------------------------------------------------------

def nm(args, timeout=20):
    r = subprocess.run(["nmcli", "-t", "--escape", "no"] + args, capture_output=True, text=True, timeout=timeout)
    return r.stdout


def saved_wifi():
    """{Profilname: SSID} der gespeicherten WLANs."""
    out = {}
    for line in nm(["-f", "NAME,TYPE", "connection", "show"]).splitlines():
        name, _, typ = line.rpartition(":")
        if typ == "802-11-wireless" and name:
            ssid = nm(["-g", "802-11-wireless.ssid", "connection", "show", name]).strip()
            out[name] = ssid or name
    return out


def wifi_status():
    saved = saved_wifi()
    by_ssid = {v: k for k, v in saved.items()}
    active = ""
    for line in nm(["-f", "NAME,TYPE,DEVICE", "connection", "show", "--active"]).splitlines():
        parts = line.rsplit(":", 2)
        if len(parts) == 3 and parts[1] == "802-11-wireless":
            active = parts[0]
    ip = ""
    for line in nm(["-f", "IP4.ADDRESS", "device", "show", "wlan0"]).splitlines():
        if ":" in line:
            ip = line.split(":", 1)[1].split("/")[0]
            break
    nets = {}
    for line in nm(["-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "yes"], timeout=30).splitlines():
        parts = line.rsplit(":", 2)
        if len(parts) != 3 or not parts[0]:
            continue
        ssid, sig, sec = parts
        sig = int(sig) if sig.isdigit() else 0
        if ssid not in nets or sig > nets[ssid]["s"]:
            nets[ssid] = {"ssid": ssid, "s": sig, "sec": sec or "offen", "saved": by_ssid.get(ssid)}
    lst = sorted(nets.values(), key=lambda n: (n["saved"] is None, -n["s"]))[:20]
    return {"c": "wifi", "active": active, "ip": ip, "nets": lst, "saved": sorted(saved.keys())}


def wifi_connect(name):
    saved = saved_wifi()
    if name not in saved:
        return {"c": "wifi_connect", "ok": False, "err": "Nur gespeicherte WLANs (neue per wlan-add.sh am Pi eintragen)"}
    if os.path.exists("/run/fiat-bms/park"):
        return {"c": "wifi_connect", "ok": False, "err": "Parkmodus - erst mit Strom"}
    # im Hintergrund: Bluetooth bleibt verbunden, WLAN wechselt (einige Sekunden)
    subprocess.Popen(["nmcli", "connection", "up", "id", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log.info("WLAN-Wechsel angefordert: %s", name)
    return {"c": "wifi_connect", "ok": True, "n": name}


def build_response(cmd):
    c = cmd.get("c")
    if c == "time":
        return set_clock(cmd.get("t"))
    if c == "wifi":
        return wifi_status()
    if c == "wifi_connect":
        return wifi_connect(str(cmd.get("n", "")))
    if c == "ri":
        return dict(http_json("/api/ri?days=30", timeout=20), c="ri")
    if c == "stat":
        # Diagnose wie in der Weboberflaeche (nur lesend)
        d = http_json("/api/live")
        return {"c": "stat", "st": d.get("status", {}), "park": bool(d.get("park"))}
    if c == "cells":
        f = http_json("/api/live").get("frame") or {}
        return {"c": "cells", "t": int(f.get("ts", 0)),
                "mods": [{"n": m["nr"], "id": m["id"], "v": [round(x, 3) for x in m["cells"]], "t": m.get("temps", [])}
                         for m in f.get("modules", [])]}
    if c == "sess":
        d = http_json("/api/sessions?days=30", timeout=15)
        keep = ("typ", "start", "end", "dauer_min", "prozent", "kwh", "soc_start", "soc_ende", "strom_mittel_a", "delta_max_mv",
                "rekup_kwh", "rekup_pct", "teile", "gesamt_min", "c_max", "ueber_1c_s")
        return {"c": "sess", "stats": {k: v for k, v in (d.get("stats") or {}).items() if k != "soh_messungen"}, "s": [{k: s.get(k) for k in keep if s.get(k) is not None} for s in d.get("sessions", [])[:40]]}
    if c == "hist":
        since = float(cmd.get("since", 0))
        hours = max(0.1, min(24 * 30, (time.time() - since) / 3600)) if since else 24 * 7
        d = http_json(f"/api/history?hours={hours:.2f}", timeout=20)
        keys = ["ts", "soc_pct", "current", "vtot", "vmin", "vmax", "delta_mv", "tmax"]
        rows = [[d[k][i] for k in keys] for i in range(len(d.get("ts", [])))]
        rows = [[int(x[0])] + [r(v, 3) for v in x[1:]] for x in rows if x[0] > since]
        return {"c": "hist", "k": keys, "r": rows}
    return {"c": c, "err": "unbekannter Befehl"}


# ---------------------------------------------------------------------------
# BlueZ-GATT-Grundgeruest (nach dem Muster der BlueZ-Beispiele)
# ---------------------------------------------------------------------------

class InvalidArgs(dbus.exceptions.DBusException):
    _dbus_error_name = "org.freedesktop.DBus.Error.InvalidArgs"


class NotSupported(dbus.exceptions.DBusException):
    _dbus_error_name = "org.bluez.Error.NotSupported"


class Application(dbus.service.Object):
    def __init__(self, bus):
        self.path = "/de/fiatbms"
        self.services = []
        super().__init__(bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    @dbus.service.method(DBUS_OM, out_signature="a{oa{sa{sv}}}")
    def GetManagedObjects(self):
        resp = {}
        for s in self.services:
            resp[s.get_path()] = s.get_properties()
            for ch in s.chars:
                resp[ch.get_path()] = ch.get_properties()
        return resp


class Service(dbus.service.Object):
    def __init__(self, bus, index, uuid):
        self.path = f"/de/fiatbms/service{index}"
        self.uuid = uuid
        self.chars = []
        super().__init__(bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        return {GATT_SERVICE: {"UUID": self.uuid, "Primary": True,
                               "Characteristics": dbus.Array([c.get_path() for c in self.chars], signature="o")}}

    @dbus.service.method(DBUS_PROP, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        if interface != GATT_SERVICE:
            raise InvalidArgs()
        return self.get_properties()[GATT_SERVICE]


class Characteristic(dbus.service.Object):
    def __init__(self, bus, index, uuid, flags, service):
        self.path = service.path + f"/char{index}"
        self.uuid, self.flags, self.service = uuid, flags, service
        self.notifying = False
        super().__init__(bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        return {GATT_CHRC: {"Service": self.service.get_path(), "UUID": self.uuid,
                            "Flags": self.flags, "Descriptors": dbus.Array([], signature="o")}}

    @dbus.service.method(DBUS_PROP, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        if interface != GATT_CHRC:
            raise InvalidArgs()
        return self.get_properties()[GATT_CHRC]

    @dbus.service.method(GATT_CHRC, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, options):
        raise NotSupported()

    @dbus.service.method(GATT_CHRC, in_signature="aya{sv}")
    def WriteValue(self, value, options):
        raise NotSupported()

    @dbus.service.method(GATT_CHRC)
    def StartNotify(self):
        self.notifying = True

    @dbus.service.method(GATT_CHRC)
    def StopNotify(self):
        self.notifying = False

    @dbus.service.signal(DBUS_PROP, signature="sa{sv}as")
    def PropertiesChanged(self, interface, changed, invalidated):
        pass

    def notify(self, data: bytes):
        if self.notifying:
            self.PropertiesChanged(GATT_CHRC, {"Value": dbus.Array([dbus.Byte(b) for b in data], signature="y")}, [])


def to_bytes(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class LiveChar(Characteristic):
    def __init__(self, bus, index, service):
        super().__init__(bus, index, LIVE_UUID, ["read", "notify"], service)
        self.last = b"{}"
        GLib.timeout_add(LIVE_PERIOD_MS, self.tick)
        self.tick()

    def tick(self):
        def work():
            data = to_bytes(compact_live())
            GLib.idle_add(self._publish, data)
        threading.Thread(target=work, daemon=True).start()
        return True

    def _publish(self, data):
        self.last = data
        self.notify(data)
        return False

    @dbus.service.method(GATT_CHRC, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, options):
        off = int(options.get("offset", 0))
        return dbus.Array([dbus.Byte(b) for b in self.last[off:]], signature="y")


class DataChar(Characteristic):
    def __init__(self, bus, index, service):
        super().__init__(bus, index, DATA_UUID, ["notify"], service)
        self.queue = []
        self.seq = 0

    def send(self, obj):
        payload = to_bytes(obj).decode("utf-8")
        parts = [payload[i:i + CHUNK] for i in range(0, len(payload), CHUNK)] or [""]
        self.seq = (self.seq + 1) % 1000
        for n, p in enumerate(parts):
            self.queue.append(f"{self.seq}|{n}|{len(parts)}|{p}".encode("utf-8"))
        GLib.timeout_add(15, self._drain)

    def _drain(self):
        # Pakete gebremst senden, damit der Funkpuffer nicht ueberlaeuft
        for _ in range(4):
            if not self.queue:
                return False
            self.notify(self.queue.pop(0))
        return bool(self.queue)


class CmdChar(Characteristic):
    def __init__(self, bus, index, service, data_char):
        super().__init__(bus, index, CMD_UUID, ["write", "write-without-response"], service)
        self.data_char = data_char

    @dbus.service.method(GATT_CHRC, in_signature="aya{sv}")
    def WriteValue(self, value, options):
        try:
            cmd = json.loads(bytes(value).decode("utf-8"))
        except Exception:  # noqa
            raise InvalidArgs()
        log.info("Befehl: %s", cmd)

        def work():
            try:
                resp = build_response(cmd)
            except Exception as e:  # noqa
                resp = {"c": cmd.get("c"), "err": str(e)}
            GLib.idle_add(lambda: (self.data_char.send(resp), False)[1])
        threading.Thread(target=work, daemon=True).start()


class Advertisement(dbus.service.Object):
    def __init__(self, bus):
        self.path = "/de/fiatbms/adv0"
        super().__init__(bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    @dbus.service.method(DBUS_PROP, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        return {"Type": "peripheral",
                "ServiceUUIDs": dbus.Array([SERVICE_UUID], signature="s"),
                "LocalName": dbus.String(LOCAL_NAME),
                # ohne tx-power: Flags (3) + 128-bit-UUID (18) + Name "Fiat-BMS" (10) = 31 Byte,
                # passt genau in ein Werbepaket -> Handy findet den Pi zuverlaessig
                "Includes": dbus.Array([], signature="s")}

    @dbus.service.method(AD_IFACE, in_signature="", out_signature="")
    def Release(self):
        log.info("Werbung freigegeben")


def find_adapter(bus):
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), DBUS_OM)
    for path, ifaces in om.GetManagedObjects().items():
        if GATT_MANAGER in ifaces and AD_MANAGER in ifaces:
            return path
    return None


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    adapter = None
    for _ in range(30):
        adapter = find_adapter(bus)
        if adapter:
            break
        log.warning("Kein Bluetooth-Adapter gefunden, warte ...")
        time.sleep(2)
    if not adapter:
        sys.exit("Kein Bluetooth-Adapter")

    props = dbus.Interface(bus.get_object(BLUEZ, adapter), DBUS_PROP)
    props.Set("org.bluez.Adapter1", "Powered", dbus.Boolean(True))
    props.Set("org.bluez.Adapter1", "Alias", dbus.String(LOCAL_NAME))

    app = Application(bus)
    svc = Service(bus, 0, SERVICE_UUID)
    live = LiveChar(bus, 0, svc)
    data = DataChar(bus, 1, svc)
    cmd = CmdChar(bus, 2, svc, data)
    svc.chars = [live, data, cmd]
    app.services = [svc]

    loop = GLib.MainLoop()
    gatt = dbus.Interface(bus.get_object(BLUEZ, adapter), GATT_MANAGER)
    adm = dbus.Interface(bus.get_object(BLUEZ, adapter), AD_MANAGER)
    adv = Advertisement(bus)

    def fail(what):
        def cb(e):
            log.error("%s fehlgeschlagen: %s", what, e)
            loop.quit()
        return cb

    gatt.RegisterApplication(app.get_path(), {}, reply_handler=lambda: log.info("GATT-Dienst aktiv"),
                             error_handler=fail("GATT-Registrierung"))
    adm.RegisterAdvertisement(adv.get_path(), {}, reply_handler=lambda: log.info("Sichtbar als %s", LOCAL_NAME),
                              error_handler=fail("Werbung"))
    loop.run()
    sys.exit(1)   # systemd startet neu


if __name__ == "__main__":
    main()
