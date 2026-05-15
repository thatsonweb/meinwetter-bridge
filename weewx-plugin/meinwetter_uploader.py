# MeinWetter.jetzt Uploader – WeeWX Plugin
# Copyright (C) 2024 MeinWetter.jetzt
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""WeeWX service that uploads archive records to MeinWetter.jetzt cloud."""

import json
import logging
import time
from pathlib import Path
from typing import Optional

import requests
import weewx
import weewx.engine
from weeutil.weeutil import to_float

log = logging.getLogger(__name__)

# Mapping: WeeWX field name → MeinWetter API field name
FIELD_MAP = {
    "outTemp":          "temp_out",
    "inTemp":           "temp_in",
    "extraTemp1":       "temp_extra_1",
    "extraTemp2":       "temp_extra_2",
    "extraTemp3":       "temp_extra_3",
    "soilTemp1":        "soil_temp_1",
    "soilTemp2":        "soil_temp_2",
    "outHumidity":      "humidity_out",
    "inHumidity":       "humidity_in",
    "soilMoist1":       "soil_moisture_1",
    "pressure":         "pressure",
    "barometer":        "barometer",
    "windSpeed":        "wind_speed",
    "windDir":          "wind_dir",
    "windGust":         "wind_gust",
    "rain":             "rain",
    "rainRate":         "rain_rate",
    "UV":               "uv",
    "radiation":        "solar_radiation",
    "pm2_5":            "pm2_5",
    "co2":              "co2",
    "lightning_strike_count": "lightning_count",
    "snow_depth":       "snow_depth",
}

TIMEOUT = 10
RETRY_CODES = {500, 502, 503, 504}


class MeinWetterUploader(weewx.engine.StdService):
    """Uploads NEW_ARCHIVE_RECORD events to the MeinWetter.jetzt ingest API."""

    def __init__(self, engine, config_dict):
        super().__init__(engine, config_dict)
        self._config_path = config_dict.get("MeinWetter", {}).get(
            "config_path", "/etc/meinwetter/config.json"
        )
        self._config     = self._load_config()
        self._session    = requests.Session()
        self._ingest_url = config_dict.get("MeinWetter", {}).get(
            "ingest_url", "https://meinwetter.jetzt"
        )
        self.bind(weewx.NEW_ARCHIVE_RECORD, self.new_archive_record)
        log.info("MeinWetterUploader initialisiert (stationId=%s)", self._config.get("stationId", "?"))

    def _load_config(self) -> dict:
        try:
            return json.loads(Path(self._config_path).read_text())
        except Exception as e:
            log.error("MeinWetterUploader: config.json nicht lesbar: %s", e)
            return {}

    def new_archive_record(self, event):
        if not self._config:
            return
        api_key    = self._config.get("apiKey")
        station_id = self._config.get("stationId")
        if not api_key or not station_id:
            return

        payload: dict = {}
        for weewx_field, api_field in FIELD_MAP.items():
            val = event.record.get(weewx_field)
            if val is not None:
                converted = to_float(val)
                if converted is not None:
                    payload[api_field] = round(converted, 4)

        if not payload:
            return

        url = f"{self._ingest_url}/api/ingest/{station_id}"
        try:
            resp = self._session.post(
                url,
                json=payload,
                headers={"X-API-Key": api_key},
                timeout=TIMEOUT,
            )
            if resp.status_code == 429:
                log.debug("MeinWetterUploader: Rate limit – übersprungen")
                return
            if resp.status_code == 401:
                log.error("MeinWetterUploader: Ungültiger API-Key (401)")
                return
            if resp.status_code not in (200, 201, 204):
                log.warning("MeinWetterUploader: HTTP %s für %s", resp.status_code, url)
        except requests.exceptions.Timeout:
            log.debug("MeinWetterUploader: Timeout – übersprungen")
        except requests.exceptions.ConnectionError:
            log.debug("MeinWetterUploader: Verbindungsfehler – übersprungen")
        except Exception as e:
            log.debug("MeinWetterUploader: Unbekannter Fehler: %s", e)
