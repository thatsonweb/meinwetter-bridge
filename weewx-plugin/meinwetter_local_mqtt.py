# MeinWetter.jetzt Local MQTT – WeeWX Plugin
# Copyright (C) 2024 MeinWetter.jetzt
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""WeeWX service that publishes LOOP packets to a local MQTT broker.
MQTT credentials are NEVER sent to the cloud — they stay in config.json."""

import json
import logging
import math
from pathlib import Path
from typing import Optional

import weewx
import weewx.engine
from weeutil.weeutil import to_float

log = logging.getLogger(__name__)

try:
    import paho.mqtt.client as mqtt
    MQTT_AVAILABLE = True
except ImportError:
    MQTT_AVAILABLE = False
    log.warning("paho-mqtt nicht installiert – MQTT deaktiviert")

# WeeWX → MQTT field mapping
FIELD_MAP = {
    "outTemp":    "temp_out",
    "inTemp":     "temp_in",
    "outHumidity": "humidity_out",
    "inHumidity": "humidity_in",
    "pressure":   "pressure",
    "barometer":  "barometer",
    "windSpeed":  "wind_speed",
    "windDir":    "wind_dir",
    "windGust":   "wind_gust",
    "rain":       "rain",
    "rainRate":   "rain_rate",
    "UV":         "uv",
    "radiation":  "solar_radiation",
    "pm2_5":      "pm2_5",
    "co2":        "co2",
}

# Change-on-Value: Mindestabstand damit publiziert wird
DEFAULT_THRESHOLDS = {
    "temp_out":      0.1,
    "temp_in":       0.1,
    "humidity_out":  1.0,
    "humidity_in":   1.0,
    "pressure":      0.1,
    "barometer":     0.1,
    "wind_speed":    0.1,
    "wind_dir":      5.0,
    "wind_gust":     0.1,
    "rain":          0.01,
    "rain_rate":     0.01,
    "uv":            0.1,
    "solar_radiation": 5.0,
    "pm2_5":         1.0,
    "co2":           10.0,
}

# Home Assistant Sensor-Definitionen für Auto-Discovery
HA_SENSORS = {
    "temp_out":       {"name": "Außentemperatur",     "unit": "°C",   "device_class": "temperature",     "icon": "mdi:thermometer"},
    "temp_in":        {"name": "Innentemperatur",     "unit": "°C",   "device_class": "temperature",     "icon": "mdi:thermometer"},
    "humidity_out":   {"name": "Luftfeuchte",         "unit": "%",    "device_class": "humidity",        "icon": "mdi:water-percent"},
    "pressure":       {"name": "Luftdruck",           "unit": "hPa",  "device_class": "pressure",        "icon": "mdi:gauge"},
    "wind_speed":     {"name": "Windgeschwindigkeit", "unit": "km/h", "device_class": None,              "icon": "mdi:weather-windy"},
    "wind_gust":      {"name": "Böen",                "unit": "km/h", "device_class": None,              "icon": "mdi:weather-windy-variant"},
    "rain":           {"name": "Niederschlag",        "unit": "mm",   "device_class": "precipitation",   "icon": "mdi:weather-rainy"},
    "uv":             {"name": "UV-Index",            "unit": "",     "device_class": None,              "icon": "mdi:weather-sunny-alert"},
    "solar_radiation":{"name": "Solarstrahlung",      "unit": "W/m²", "device_class": "irradiance",      "icon": "mdi:weather-sunny"},
    "pm2_5":          {"name": "Feinstaub PM2.5",     "unit": "µg/m³","device_class": "pm25",            "icon": "mdi:air-filter"},
    "co2":            {"name": "CO₂",                 "unit": "ppm",  "device_class": "carbon_dioxide",  "icon": "mdi:molecule-co2"},
}


class MeinWetterLocalMQTT(weewx.engine.StdService):
    """Publishes LOOP packets to a local MQTT broker (Change-on-Value)."""

    def __init__(self, engine, config_dict):
        super().__init__(engine, config_dict)
        self._config_path = config_dict.get("MeinWetter", {}).get(
            "config_path", "/etc/meinwetter/config.json"
        )
        self._config    = self._load_config()
        self._client: Optional["mqtt.Client"] = None
        self._prev: dict = {}
        self._station_id = self._config.get("stationId", "unknown")
        self._prefix = self._config.get("mqtt", {}).get("topicPrefix", "meinwetter")

        mqtt_conf = self._config.get("mqtt", {})
        if mqtt_conf.get("enabled") and MQTT_AVAILABLE:
            self._setup_mqtt(mqtt_conf)
            self.bind(weewx.NEW_LOOP_PACKET, self.new_loop_packet)
            log.info("MeinWetterLocalMQTT: verbunden mit %s:%s",
                     mqtt_conf.get("broker"), mqtt_conf.get("port", 1883))
        else:
            log.info("MeinWetterLocalMQTT: MQTT deaktiviert oder paho-mqtt fehlt")

    def _load_config(self) -> dict:
        try:
            return json.loads(Path(self._config_path).read_text())
        except Exception as e:
            log.error("MeinWetterLocalMQTT: config.json nicht lesbar: %s", e)
            return {}

    def _setup_mqtt(self, mqtt_conf: dict):
        broker     = mqtt_conf.get("broker", "localhost")
        port       = int(mqtt_conf.get("port", 1883))
        username   = mqtt_conf.get("username")
        password   = mqtt_conf.get("password")
        retain     = mqtt_conf.get("retain", True)
        ha_disc    = mqtt_conf.get("haDiscovery", True)

        self._retain = retain
        status_topic = f"{self._prefix}/{self._station_id}/bridge/status"

        client = mqtt.Client(client_id=f"meinwetter-{self._station_id}")
        if username:
            client.username_pw_set(username, password)

        client.will_set(status_topic, "offline", retain=True)

        try:
            client.connect(broker, port, keepalive=60)
            client.loop_start()
            client.publish(status_topic, "online", retain=True)

            if ha_disc:
                self._publish_ha_discovery(client)

            self._client = client
        except Exception as e:
            log.error("MeinWetterLocalMQTT: Verbindung fehlgeschlagen: %s", e)

    def _publish_ha_discovery(self, client: "mqtt.Client"):
        sid   = self._station_id.replace("-", "_")
        name  = self._config.get("displayName", "MeinWetter Station")

        for field, meta in HA_SENSORS.items():
            unique_id = f"meinwetter_{sid}_{field}"
            config_topic = f"homeassistant/sensor/{unique_id}/config"
            state_topic  = f"{self._prefix}/{self._station_id}/{field}"

            payload = {
                "name":               f"{name} {meta['name']}",
                "unique_id":          unique_id,
                "state_topic":        state_topic,
                "unit_of_measurement": meta["unit"],
                "icon":               meta["icon"],
                "device": {
                    "identifiers":     [f"meinwetter_{sid}"],
                    "name":            name,
                    "manufacturer":    "MeinWetter.jetzt",
                    "model":           self._config.get("stationType", "Wetterstation"),
                },
            }
            if meta.get("device_class"):
                payload["device_class"] = meta["device_class"]

            client.publish(config_topic, json.dumps(payload), retain=True)

    def new_loop_packet(self, event):
        if not self._client:
            return

        packet   = event.packet
        state    = {}
        thresholds = self._config.get("mqtt", {}).get("covThresholds", {})

        for weewx_field, api_field in FIELD_MAP.items():
            val = packet.get(weewx_field)
            if val is None:
                continue
            fval = to_float(val)
            if fval is None or math.isnan(fval):
                continue

            threshold = thresholds.get(api_field, DEFAULT_THRESHOLDS.get(api_field, 0.0))
            prev = self._prev.get(api_field)
            if prev is not None and abs(fval - prev) < threshold:
                continue

            self._prev[api_field] = fval
            state[api_field] = round(fval, 4)

            try:
                topic = f"{self._prefix}/{self._station_id}/{api_field}"
                self._client.publish(topic, str(round(fval, 4)), retain=self._retain)
            except Exception as e:
                log.debug("MeinWetterLocalMQTT: publish error: %s", e)

        if state:
            try:
                self._client.publish(
                    f"{self._prefix}/{self._station_id}/state",
                    json.dumps(state),
                    retain=self._retain,
                )
            except Exception as e:
                log.debug("MeinWetterLocalMQTT: state publish error: %s", e)

    def shutDown(self):
        if self._client:
            try:
                self._client.publish(
                    f"{self._prefix}/{self._station_id}/bridge/status",
                    "offline", retain=True
                )
                self._client.loop_stop()
                self._client.disconnect()
            except Exception:
                pass
