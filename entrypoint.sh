#!/bin/bash
set -e

CONFIG_DIR="/etc/meinwetter"
CONFIG_JSON="${CONFIG_DIR}/config.json"
UI_STATE="${CONFIG_DIR}/ui_state.json"
export APP_URL="${APP_URL:-https://meinwetter.jetzt}"          # Web-App (Auth-Seiten, Browser-Links)
export BROWSER_URL="${BROWSER_URL:-${APP_URL}}"                # extern (Links im Browser) — wird an local_ui.py vererbt
INGEST_API_URL="${INGEST_URL:-${APP_URL}}"              # Ingest-Service (API-Aufrufe: /api/activate, /api/ingest)
WEEWX_CONF="/etc/weewx/weewx.conf"

mkdir -p "${CONFIG_DIR}"

# ── Wortliste für Aktivierungscode ────────────────────────────────────────────
WORDS=(ADLER BIRKE DONAU EICHE FOEHN GLEIS HASEL INSEL JOCHA KAMPL
       LINDE MAUER NEBEL OSTEN PFAD QUELL REGEN SONNE TALAU ULMEN
       VOGEL WOLKE XAVER YBRIG ZINKE)

generate_code() {
    local word=${WORDS[$((RANDOM % ${#WORDS[@]}))]}
    local num=$(printf "%04d" $((RANDOM % 10000)))
    echo "${word}-${num}"
}

# ── Timezone ermitteln ────────────────────────────────────────────────────────
if   [ -f /etc/timezone ];  then TZ_VALUE=$(cat /etc/timezone)
elif [ -L /etc/localtime ]; then TZ_VALUE=$(readlink /etc/localtime | sed 's|.*/zoneinfo/||')
else TZ_VALUE="Europe/Vienna"
fi
export TZ_VALUE

# ── WeeWX-Konfiguration generieren ────────────────────────────────────────────
generate_weewx_conf() {
    local stype="$1" lat="$2" lon="$3" alt="$4" interval="$5"
    local tmpl="/etc/meinwetter/templates/weewx.conf.${stype}.tmpl"
    [ -f "${tmpl}" ] || tmpl="/etc/meinwetter/templates/weewx.conf.simulator.tmpl"
    LATITUDE="${lat}" LONGITUDE="${lon}" ALTITUDE="${alt}" INTERVAL="${interval}" TZ_VALUE="${TZ_VALUE}" \
    python3 -c "
import os
tmpl = open('${tmpl}').read()
for k,v in os.environ.items():
    tmpl = tmpl.replace('\${'+k+'}', str(v))
open('${WEEWX_CONF}','w').write(tmpl)
"
}

# ── Stationstyp aus USB-Setup übernehmen (falls gesetzt) ─────────────────────
if [ -f "${CONFIG_DIR}/station_type" ]; then
    WEEWX_STATION_TYPE=$(cat "${CONFIG_DIR}/station_type")
    export WEEWX_STATION_TYPE
    echo "→ Stationstyp aus USB-Setup: ${WEEWX_STATION_TYPE}"
fi

# ════════════════════════════════════════════════════════════════════════════════
# DEV-MODE: BRIDGE_ID + API_KEY direkt via Umgebungsvariablen
# Überspringt den Aktivierungsflow – ideal für lokale Entwicklung und Tests.
# ════════════════════════════════════════════════════════════════════════════════
if [ -n "${BRIDGE_ID:-}" ] && [ -n "${API_KEY:-}" ]; then
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    echo "  MeinWetter.jetzt Bridge – DEV-MODE"
    echo "  Bridge:   ${BRIDGE_ID}"
    echo "  Ingest:   ${INGEST_URL:-https://meinwetter.jetzt}"
    echo "  UI:       http://localhost:${PORT:-8765}"
    echo "  Ecowitt:  http://localhost:${PORT:-8765}/ecowitt"
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

    cat > "${CONFIG_JSON}" << EOF
{
  "bridgeId":        "${BRIDGE_ID}",
  "apiKey":          "${API_KEY}",
  "stationType":     "${WEEWX_STATION_TYPE:-ecowitt}",
  "archiveInterval": 5,
  "latitude":        ${LATITUDE:-47.28},
  "longitude":       ${LONGITUDE:-11.39},
  "altitudeM":       ${ALTITUDE_M:-574}
}
EOF

    echo "{\"status\":\"connected\",\"bridgeName\":\"Dev Bridge\",\"accountName\":\"Developer\"}" > "${UI_STATE}"
fi

# ════════════════════════════════════════════════════════════════════════════════
# NORMALER START: config.json bereits vorhanden (Neustart nach Aktivierung)
# ════════════════════════════════════════════════════════════════════════════════
if [ -f "${CONFIG_JSON}" ]; then
    # Stationstyp: aus Env-Var oder config.json (Env-Var hat Vorrang)
    STATION_TYPE="${WEEWX_STATION_TYPE:-}"
    if [ -z "${STATION_TYPE}" ]; then
        STATION_TYPE=$(python3 -c \
            "import json; c=json.load(open('${CONFIG_JSON}')); print(c.get('stationType','ecowitt'))" \
            2>/dev/null || echo "ecowitt")
    fi
    echo "✓ config.json vorhanden (stationType=${STATION_TYPE})"

    # Lokale UI immer im Hintergrund starten
    python3 /local_ui.py &
    UI_PID=$!

    if [ "${STATION_TYPE}" = "ecowitt" ] || [ "${STATION_TYPE}" = "bridge" ]; then
        # Kein WeeWX – Bridge empfängt Ecowitt-Push direkt (in local_ui.py integriert)
        echo "✓ Bridge-Modus: Warte auf GW-Push auf Port ${PORT:-8765}/ecowitt …"
        wait ${UI_PID}
        exit 0
    else
        # WeeWX-Modus: weewx.conf generieren und WeeWX starten
        LAT=$(python3 -c "import json; c=json.load(open('${CONFIG_JSON}')); print(c.get('latitude',47.28))")
        LON=$(python3 -c "import json; c=json.load(open('${CONFIG_JSON}')); print(c.get('longitude',11.39))")
        ALT=$(python3 -c "import json; c=json.load(open('${CONFIG_JSON}')); print(c.get('altitudeM',574))")
        INT=$(python3 -c "import json; c=json.load(open('${CONFIG_JSON}')); print(c.get('archiveInterval',5))")

        generate_weewx_conf "${STATION_TYPE}" "${LAT}" "${LON}" "${ALT}" "${INT}"
        # local_ui.py läuft weiter im Hintergrund (UI bleibt erreichbar)
        exec weewxd "${WEEWX_CONF}"
    fi
fi

# ════════════════════════════════════════════════════════════════════════════════
# ERSTSTART: Aktivierungsflow
# ════════════════════════════════════════════════════════════════════════════════
CODE=$(generate_code)
HOSTNAME_VAL=$(hostname 2>/dev/null || echo "")

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  MeinWetter.jetzt Bridge – Aktivierung"
echo "  Code: ${CODE}"
echo "  URL:  ${BROWSER_URL}/auth/activate?code=${CODE}"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

echo "{\"status\":\"pending\",\"code\":\"${CODE}\",\"url\":\"${BROWSER_URL}/auth/activate?code=${CODE}\"}" \
    > "${UI_STATE}"

# Lokale UI starten (zeigt Code + QR-Code)
python3 /local_ui.py &
UI_PID=$!

# Code bei API registrieren (hostname für Namensvorschlag)
curl -sf -X POST "${INGEST_API_URL}/api/activate" \
    -H "Content-Type: application/json" \
    -d "{\"code\":\"${CODE}\",\"hostname\":\"${HOSTNAME_VAL}\"}" \
    -o /dev/null 2>&1 || echo "Warnung: POST /api/activate schlug fehl"

# Polling-Loop (alle 5s, max. 15 Minuten)
ELAPSED=0
while [ ${ELAPSED} -lt 900 ]; do
    sleep 5
    ELAPSED=$((ELAPSED + 5))

    STATUS_RESP=$(curl -sf "${INGEST_API_URL}/api/activate/status?code=${CODE}" 2>/dev/null) || continue
    STATUS=$(echo "${STATUS_RESP}" | python3 -c \
        "import json,sys; d=json.loads(sys.stdin.read()); print(d.get('status',''))" 2>/dev/null || echo "")

    if [ "${STATUS}" = "activated" ]; then
        echo "✓ Bridge aktiviert! Speichere Konfiguration…"

        python3 -c "
import json, os
data   = json.loads('''${STATUS_RESP}''')
config = data.get('config', {})
# Stationstyp aus Env (WeeWX) in config übernehmen falls gesetzt
st = os.environ.get('WEEWX_STATION_TYPE', '')
if st:
    config['stationType'] = st
with open('${CONFIG_JSON}', 'w') as f:
    json.dump(config, f, indent=2)
print('config.json gespeichert. bridgeId:', config.get('bridgeId'))
" 2>/dev/null || echo '{}' > "${CONFIG_JSON}"

        BRIDGE_NAME=$(python3 -c \
            "import json; c=json.load(open('${CONFIG_JSON}')); print(c.get('bridgeName','Bridge'))" \
            2>/dev/null || echo "Bridge")
        ACCOUNT_NAME=$(python3 -c \
            "import json; c=json.load(open('${CONFIG_JSON}')); print(c.get('accountName',''))" \
            2>/dev/null || echo "")
        echo "{\"status\":\"connected\",\"bridgeName\":\"${BRIDGE_NAME}\",\"accountName\":\"${ACCOUNT_NAME}\"}" \
            > "${UI_STATE}"
        break
    fi
done

if [ ! -f "${CONFIG_JSON}" ] || [ "$(cat ${CONFIG_JSON})" = "{}" ]; then
    echo "✗ Timeout oder Fehler bei der Aktivierung" >&2
    exit 1
fi

# Aktivierungs-UI stoppen, damit Port 8765 für den Neustart frei ist
kill "${UI_PID}" 2>/dev/null || true
sleep 1

# Neustart mit bestehender Config (rekursiv)
exec /entrypoint.sh
