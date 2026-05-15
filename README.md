# MeinWetter.jetzt Bridge

Verbindet deine lokale Wetterstation über WeeWX mit der [MeinWetter.jetzt](https://meinwetter.jetzt) Cloud-Plattform.

## Unterstützte Stationen

| Hersteller / Modell     | Treiber       | Status       |
|-------------------------|---------------|--------------|
| TFA Dostmann TE923      | `te923`       | ✅ Getestet  |
| Fine Offset / Froggit   | `fineoffset`  | ✅ Getestet  |
| Davis Vantage Pro 2     | `vantage`     | ✅ Getestet  |
| LaCrosse CC3000         | `cc3000`      | ✅ Getestet  |
| Ecowitt (alle Modelle)  | Direktanbindung | ✅ Kein Bridge nötig |
| WeeWX Simulator         | `simulator`   | ✅ Zum Testen |
| Weitere WeeWX Treiber   | Custom        | 🔧 Manuell  |

## Schnellstart

```bash
# Stationstyp anpassen (te923, fineoffset, davis, lacrosse, simulator)
docker run -d \
  --name meinwetter-bridge \
  --device /dev/bus/usb \
  -v /etc/meinwetter:/etc/meinwetter \
  -p 8765:8765 \
  -e WEEWX_STATION_TYPE=te923 \
  --restart unless-stopped \
  ghcr.io/thatsonweb/meinwetter-bridge:latest
```

Nach dem Start:

1. Öffne `http://localhost:8765` im Browser
2. Klicke auf **"Bridge jetzt verbinden →"**
3. Logge dich bei MeinWetter.jetzt ein und wähle deine Station

## MQTT (lokal)

Die Bridge kann Wetterdaten an einen **lokalen** MQTT-Broker senden (Home Assistant, ioBroker, etc.).

**Wichtig:** MQTT-Zugangsdaten bleiben **lokal** in `/etc/meinwetter/config.json` und werden **nie** zur Cloud übertragen.

MQTT-Konfiguration direkt in `/etc/meinwetter/config.json`:

```json
{
  "mqtt": {
    "enabled": true,
    "broker": "192.168.1.100",
    "port": 1883,
    "username": "optional",
    "password": "lokalesPasswort",
    "topicPrefix": "meinwetter",
    "haDiscovery": true,
    "retain": true
  }
}
```

Topics:
- `meinwetter/{stationId}/{feld}` — Einzelwert (z.B. `23.4`)
- `meinwetter/{stationId}/state` — JSON aller aktuellen Werte
- `meinwetter/{stationId}/bridge/status` — `online` / `offline` (Last Will)

Home Assistant Auto-Discovery wird unterstützt wenn `haDiscovery: true`.

## Variablen

| Variable              | Standard            | Beschreibung               |
|-----------------------|---------------------|----------------------------|
| `WEEWX_STATION_TYPE`  | `simulator`         | Stationstyp                |
| `APP_URL`             | `https://meinwetter.jetzt` | API-Endpoint        |
| `TZ`                  | System-Timezone     | Zeitzone                   |

## Lizenz

GPL-3.0-or-later — Quellcode und WeeWX-Plugins sind frei verfügbar.
