#!/usr/bin/env bash
# Pi-Software selbst aktualisieren (neueste Version von GitHub, oeffentliches Repo fiat-bms-pi).
#   sudo bash /opt/fiat-bms/update.sh            -> aktualisieren, wenn eine neuere Version da ist
#   sudo bash /opt/fiat-bms/update.sh --check    -> nur anzeigen, was installiert / verfuegbar ist
#   sudo bash /opt/fiat-bms/update.sh --force    -> auch bei gleicher Version neu installieren
# Ausloesen aus Weboberflaeche/App: Datei /run/fiat-bms/update-request (Dienst fiat-bms-update.path).
# Braucht Internet (Heim-WLAN). Laedt nur aus diesem einen Repo, prueft vor dem Einspielen den Selbsttest.
# Die config.ini bleibt erhalten (install.sh ueberschreibt sie nicht).
set -uo pipefail

REPO="timokatein-wq/fiat-bms-pi"
DEST=/opt/fiat-bms
RUN=/run/fiat-bms
LOG="$RUN/update.log"
MODE="${1:-}"

mkdir -p "$RUN"
rm -f "$RUN/update-request"                  # Anforderung verbraucht (sonst Endlosschleife)
exec > >(tee "$LOG") 2>&1

say() { echo "$(date '+%H:%M:%S') $*"; }
fail() { say "FEHLER: $*"; echo "fehler" > "$RUN/update-state"; exit 1; }
echo "laeuft" > "$RUN/update-state"

[ "$(id -u)" -eq 0 ] || fail "bitte mit sudo starten"
installed=$(cat "$DEST/VERSION" 2>/dev/null || echo "unbekannt")
say "installiert: $installed"

latest=$(python3 - "$REPO" <<'EOF'
import json, sys, urllib.request
try:
    with urllib.request.urlopen(f"https://api.github.com/repos/{sys.argv[1]}/releases/latest", timeout=15) as r:
        print(json.load(r)["tag_name"])
except Exception as e:
    print("")
EOF
)
[ -n "$latest" ] || fail "GitHub nicht erreichbar (Pi im Heim-WLAN? Internet da?)"
say "verfuegbar:  $latest"
echo "$latest" > "$RUN/update-latest"

if [ "$MODE" = "--check" ]; then echo "ok" > "$RUN/update-state"; exit 0; fi
if [ "$latest" = "$installed" ] && [ "$MODE" != "--force" ]; then
  say "Schon aktuell - nichts zu tun."; echo "aktuell" > "$RUN/update-state"; exit 0
fi

# Parkmodus: Dateisystem nur lesend -> kein Update
if findmnt -no OPTIONS / | grep -q '^ro'; then fail "Dateisystem nur lesend (Parkmodus) - spaeter erneut versuchen"; fi

TMP=$(mktemp -d /tmp/fiat-bms-update.XXXXXX)
trap 'rm -rf "$TMP"' EXIT
say "lade $latest ..."
curl -fsSL --max-time 120 -o "$TMP/fiat-bms.zip" "https://github.com/$REPO/releases/download/$latest/fiat-bms.zip" \
  || fail "Download fehlgeschlagen"
python3 -m zipfile -e "$TMP/fiat-bms.zip" "$TMP/" || fail "ZIP defekt"
[ -f "$TMP/fiat-bms/install.sh" ] && [ -f "$TMP/fiat-bms/bms_logger.py" ] || fail "Paket unvollstaendig"

say "Selbsttest der neuen Version ..."
python3 "$TMP/fiat-bms/bms_logger.py" --selftest | tail -3
[ "${PIPESTATUS[0]}" -eq 0 ] || fail "Selbsttest der neuen Version fehlgeschlagen - nichts installiert"

# install.sh braucht den normalen Benutzer (Eigentuemer von /opt/fiat-bms), nicht root
export SUDO_USER="$(stat -c %U "$DEST" 2>/dev/null || echo timo)"
say "installiere fuer Benutzer $SUDO_USER ..."
bash "$TMP/fiat-bms/install.sh" || fail "install.sh fehlgeschlagen"
say "Fertig: $latest installiert."
echo "fertig" > "$RUN/update-state"
