#!/usr/bin/env python3
"""MeinWetter.jetzt Bridge — lokale UI (minimal: Aktivierung + Status)."""

import json
import os
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

CONFIG_DIR  = Path("/etc/meinwetter")
CONFIG_JSON = CONFIG_DIR / "config.json"
UI_STATE    = CONFIG_DIR / "ui_state.json"
MQTT_JSON   = CONFIG_DIR / "mqtt.json"
PORT        = int(os.environ.get("PORT", "8765"))
INGEST_URL  = os.environ.get("INGEST_URL", "https://meinwetter.jetzt")
BROWSER_URL = os.environ.get("BROWSER_URL", "https://meinwetter.jetzt")

_lock          = threading.Lock()
_SSE_CONNECTED = False
_ecowitt_count = 0   # Anzahl empfangener Pushes (für Status-Seite)

# Batch-Puffer
_batch_interval_min: int = 0   # 0 = sofort
_batch_buffer: list      = []
_batch_lock              = threading.Lock()

# Lokale IP (wird beim Start gesetzt)
_local_ip: str = "?"


# ─────────────────────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────────────────────

def read_config() -> dict:
    try:    return json.loads(CONFIG_JSON.read_text())
    except: return {}

def read_ui_state() -> dict:
    try:    return json.loads(UI_STATE.read_text())
    except: return {"status": "starting"}


# ─────────────────────────────────────────────────────────────────────────────
# Rückkanal: Bridge → Portal
# ─────────────────────────────────────────────────────────────────────────────

def _report_to_portal(report_type: str, payload: dict, command_id: str = ""):
    config    = read_config()
    bridge_id = config.get("bridgeId", "")
    api_key   = config.get("apiKey",   "")
    if not bridge_id or not api_key:
        return
    body = json.dumps({"type": report_type, "payload": payload, "commandId": command_id})
    req  = urllib.request.Request(
        f"{INGEST_URL}/api/bridge/report/{bridge_id}",
        data=body.encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Bridge-Id":  bridge_id,
            "X-Api-Key":    api_key,
        },
    )
    try:
        urllib.request.urlopen(req, timeout=5)
        print(f"[Report] → {report_type} gesendet")
    except Exception as exc:
        print(f"[Report] Fehler bei {report_type}: {exc}")


# ─────────────────────────────────────────────────────────────────────────────
# Ecowitt LAN-API + Ingest-Forwarding
# ─────────────────────────────────────────────────────────────────────────────

_gw_info_cache: dict = {}

def _fetch_gateway_info(ip: str) -> dict:
    if ip in _gw_info_cache:
        return _gw_info_cache[ip]
    info: dict = {"mac": "", "firmware": ""}
    try:
        req = urllib.request.Request(f"http://{ip}/get_network_info", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=2) as r:
            data = json.loads(r.read(2048))
            mac  = data.get("sta_mac") or data.get("mac") or data.get("eth_mac") or ""
            if mac: info["mac"] = mac.upper().replace("-", ":")
    except Exception: pass
    try:
        req = urllib.request.Request(f"http://{ip}/get_device_info", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=1.5) as r:
            data = json.loads(r.read(2048))
            fw   = data.get("fw") or data.get("firmware") or data.get("version") or ""
            if fw: info["firmware"] = str(fw)
    except Exception: pass
    if info["mac"]: _gw_info_cache[ip] = info
    return info

def query_lan_api(gateway_ip: str) -> list:
    for path in ["/get_sensors_info", "/api/v1/sensors"]:
        try:
            req = urllib.request.Request(f"http://{gateway_ip}{path}", headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=3) as r:
                data    = json.loads(r.read())
                sensors = (data.get("sensor_array") or data.get("sensors")
                           or data.get("data", {}).get("sensor_array") or [])
                if sensors: return sensors
        except Exception: pass
    return []

def _do_ingest_single(fields: dict, sensors: list, gateway_ip: str = ""):
    """Sendet einen einzelnen Datensatz sofort an den Ingest-Endpoint."""
    config    = read_config()
    bridge_id = config.get("bridgeId", "")
    api_key   = config.get("apiKey",   "")
    if not bridge_id or not api_key:
        return 503, "Bridge nicht aktiviert"

    gw_info = _fetch_gateway_info(gateway_ip) if gateway_ip else {}
    payload = {
        "passkey":          fields.get("PASSKEY", fields.get("passkey", "")),
        "stationtype":      fields.get("stationtype", ""),
        "gateway_mac":      gw_info.get("mac",      ""),
        "gateway_ip":       gateway_ip,
        "gateway_firmware": gw_info.get("firmware", ""),
        "sensors":          sensors,
        "data":             fields,
    }
    body = json.dumps(payload).encode("utf-8")
    req  = urllib.request.Request(
        f"{INGEST_URL}/api/ingest/bridge/{bridge_id}",
        data=body,
        headers={"Content-Type": "application/json", "X-API-Key": api_key},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status, ""
    except urllib.error.HTTPError as exc:
        return exc.code, exc.reason
    except Exception as exc:
        return 500, str(exc)

def forward_to_ingest(fields: dict, sensors: list, gateway_ip: str = ""):
    """Leitet Ecowitt-Push an Ingest weiter — sofort oder gepuffert."""
    global _batch_interval_min, _batch_buffer

    if _batch_interval_min > 0:
        gw_info = _fetch_gateway_info(gateway_ip) if gateway_ip else {}
        entry = {
            "ts":               time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "passkey":          fields.get("PASSKEY", fields.get("passkey", "")),
            "stationtype":      fields.get("stationtype", ""),
            "gateway_mac":      gw_info.get("mac",      ""),
            "gateway_ip":       gateway_ip,
            "gateway_firmware": gw_info.get("firmware", ""),
            "sensors":          sensors,
            "data":             fields,
        }
        with _batch_lock:
            _batch_buffer.append(entry)
        return 200, ""
    else:
        return _do_ingest_single(fields, sensors, gateway_ip)


# ─────────────────────────────────────────────────────────────────────────────
# Batch-Puffer Flush
# ─────────────────────────────────────────────────────────────────────────────

def _flush_batch():
    global _batch_buffer
    with _batch_lock:
        if not _batch_buffer:
            return
        items = list(_batch_buffer)
        _batch_buffer = []

    config    = read_config()
    bridge_id = config.get("bridgeId", "")
    api_key   = config.get("apiKey",   "")
    if not bridge_id or not api_key:
        return

    body = json.dumps({"batch": items}).encode("utf-8")
    req  = urllib.request.Request(
        f"{INGEST_URL}/api/ingest/bridge/{bridge_id}/batch",
        data=body,
        headers={"Content-Type": "application/json", "X-API-Key": api_key},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            print(f"[Batch] {len(items)} Messung(en) übertragen → {r.status}")
    except Exception as exc:
        print(f"[Batch] Fehler beim Flush: {exc}")
        with _batch_lock:
            _batch_buffer = items + _batch_buffer

def _batch_flush_worker():
    """Hintergrund-Thread: leert den Puffer alle N Minuten."""
    while True:
        with _lock:
            interval_min = _batch_interval_min
        if interval_min > 0:
            time.sleep(interval_min * 60)
            _flush_batch()
        else:
            time.sleep(30)


# ─────────────────────────────────────────────────────────────────────────────
# SSE-Client: Befehle vom Portal empfangen
# ─────────────────────────────────────────────────────────────────────────────

def _sse_command_listener():
    global _SSE_CONNECTED
    while True:
        config    = read_config()
        bridge_id = config.get("bridgeId", "")
        api_key   = config.get("apiKey",   "")
        if not bridge_id or not api_key:
            time.sleep(15)
            continue

        url = f"{INGEST_URL}/api/bridge/commands/stream"
        try:
            req = urllib.request.Request(url, headers={
                "X-Bridge-Id": bridge_id,
                "X-Api-Key":   api_key,
                "Accept":      "text/event-stream",
                "Cache-Control": "no-cache",
            })
            with urllib.request.urlopen(req, timeout=120) as response:
                event_type: str       = ""
                data_parts: list[str] = []
                _SSE_CONNECTED = True
                print("[SSE] ✓ Verbindung zum Portal hergestellt")

                # IP direkt nach Connect melden
                threading.Thread(
                    target=_report_to_portal,
                    args=("ip_report", {"localIp": _local_ip, "port": PORT}),
                    daemon=True,
                ).start()

                for raw_line in response:
                    line = raw_line.decode("utf-8").rstrip("\r\n")
                    if line.startswith("event:"):
                        event_type = line[6:].strip()
                    elif line.startswith("data:"):
                        data_parts.append(line[5:].strip())
                    elif line == "" and event_type and data_parts:
                        _handle_command(event_type, "\n".join(data_parts))
                        event_type = ""
                        data_parts = []
        except Exception as exc:
            print(f"[SSE] Verbindung unterbrochen: {exc}")
        _SSE_CONNECTED = False
        print("[SSE] Reconnect in 15 s …")
        time.sleep(15)

def _handle_command(event: str, data_str: str):
    if event != "command": return
    try:
        cmd = json.loads(data_str)
    except Exception:
        return
    t          = cmd.get("type", "")
    payload    = cmd.get("payload", {})
    command_id = cmd.get("commandId", "")
    print(f"[SSE] Befehl: {t}")

    if t == "ecowitt_discover":
        threading.Thread(target=_do_ecowitt_discovery, args=(command_id,), daemon=True).start()
    elif t == "ecowitt_configure":
        threading.Thread(target=_do_ecowitt_configure, args=(payload, command_id), daemon=True).start()
    elif t == "usb_scan":
        threading.Thread(target=_do_usb_scan, args=(command_id,), daemon=True).start()
    elif t == "usb_configure":
        threading.Thread(target=_do_usb_configure, args=(payload, command_id), daemon=True).start()
    elif t == "mqtt_configure":
        _do_mqtt_configure(payload, command_id)
    elif t == "update_config":
        _do_update_config(payload, command_id)
    elif t == "rotate_api_key":
        _do_rotate_api_key(payload, command_id)


# ─────────────────────────────────────────────────────────────────────────────
# SSE-Command-Implementierungen
# ─────────────────────────────────────────────────────────────────────────────

def _do_ecowitt_discovery(command_id: str = ""):
    """UDP-Broadcast auf Port 59387 — Ecowitt-GW im LAN finden."""
    CMD       = b'\xff\xff\x12\x00\x04\x16'
    PORT_DISC = 59387
    devices   = []
    print("[Discovery] UDP-Broadcast starten …")
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(3.0)
        sock.bind(("", 0))
        sock.sendto(CMD, ("255.255.255.255", PORT_DISC))
        while True:
            try:
                data, addr = sock.recvfrom(256)
                ip = addr[0]
                model = _parse_ecowitt_model(data) or "Ecowitt GW"
                if not any(d["ip"] == ip for d in devices):
                    gw_info = _fetch_gateway_info(ip)
                    devices.append({
                        "ip":       ip,
                        "model":    model,
                        "mac":      gw_info.get("mac", ""),
                        "firmware": gw_info.get("firmware", ""),
                    })
                    print(f"[Discovery] Gefunden: {model} @ {ip}")
            except socket.timeout:
                break
    except Exception as exc:
        print(f"[Discovery] Fehler: {exc}")
    finally:
        if sock:
            try: sock.close()
            except: pass

    print(f"[Discovery] {len(devices)} Gerät(e) gefunden")
    _report_to_portal("discovery_result", {"devices": devices}, command_id)

def _parse_ecowitt_model(data: bytes) -> str | None:
    try:
        if len(data) > 6 and data[0] == 0xFF and data[1] == 0xFF:
            model = data[5:len(data)-1].decode("ascii", errors="ignore").strip("\x00 ")
            if model and model.isprintable() and len(model) > 2:
                return model
    except Exception:
        pass
    return None

def _do_ecowitt_configure(payload: dict, command_id: str = ""):
    """Ecowitt-GW auf Bridge-Upload-Server umstellen via LAN-API."""
    ip              = payload.get("ip", "")
    upload_host     = payload.get("uploadHost", _local_ip)
    upload_port     = int(payload.get("uploadPort", PORT))
    upload_path     = payload.get("uploadPath", "/ecowitt")
    upload_interval = int(payload.get("uploadInterval", 60))

    if not ip:
        _report_to_portal("ack", {"success": False, "error": "IP fehlt"}, command_id)
        return

    print(f"[Configure] GW @ {ip} → {upload_host}:{upload_port}{upload_path}")
    params = urllib.parse.urlencode({
        "SERVER":  upload_host,
        "PORT":    upload_port,
        "BAROMIN": upload_path,
        "PASSKEY": "",
        "UPLOAD":  upload_interval,
        "enabled": 1,
    })
    try:
        req = urllib.request.Request(
            f"http://{ip}/set_customized_server",
            data=params.encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            print(f"[Configure] GW @ {ip} → OK ({r.status})")
            _report_to_portal("ack", {"success": True, "ip": ip}, command_id)
    except Exception as exc:
        print(f"[Configure] Fehler: {exc}")
        _report_to_portal("ack", {"success": False, "error": str(exc), "ip": ip}, command_id)

def _do_usb_scan(command_id: str = ""):
    """lsusb ausführen und Ergebnis melden."""
    print("[USB] Scanne USB-Geräte …")
    devices = []
    try:
        result = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=5)
        for line in result.stdout.strip().splitlines():
            line = line.strip()
            if not line or "hub" in line.lower():
                continue
            parts   = line.split(":", 1)
            bus_dev = parts[0].strip()
            rest    = parts[1].strip() if len(parts) > 1 else ""
            id_desc = rest.split(" ", 1)
            usb_id  = id_desc[0].strip() if id_desc else ""
            desc    = id_desc[1].strip() if len(id_desc) > 1 else ""
            devices.append({"busDevice": bus_dev, "id": usb_id, "description": desc})
        print(f"[USB] {len(devices)} Gerät(e) gefunden")
    except FileNotFoundError:
        print("[USB] lsusb nicht verfügbar")
    except Exception as exc:
        print(f"[USB] Fehler: {exc}")
    _report_to_portal("usb_scan_result", {"devices": devices}, command_id)

def _do_usb_configure(payload: dict, command_id: str = ""):
    """Stationstyp für WeeWX schreiben."""
    driver_type = payload.get("driverType", "")
    if not driver_type:
        _report_to_portal("ack", {"success": False, "error": "driverType fehlt"}, command_id)
        return
    try:
        (CONFIG_DIR / "station_type").write_text(driver_type)
        print(f"[USB] Stationstyp gesetzt: {driver_type}")
        _report_to_portal("ack", {"success": True, "driverType": driver_type}, command_id)
    except Exception as exc:
        print(f"[USB] Fehler: {exc}")
        _report_to_portal("ack", {"success": False, "error": str(exc)}, command_id)

def _do_mqtt_configure(payload: dict, command_id: str = ""):
    """MQTT-Konfiguration lokal speichern (inkl. Passwort — bleibt lokal)."""
    try:
        MQTT_JSON.write_text(json.dumps(payload, indent=2))
        print(f"[MQTT] Konfiguration gespeichert (enabled={payload.get('enabled', False)})")
        _report_to_portal("ack", {"success": True, "mqttEnabled": payload.get("enabled", False)}, command_id)
    except Exception as exc:
        print(f"[MQTT] Fehler: {exc}")
        _report_to_portal("ack", {"success": False, "error": str(exc)}, command_id)

def _do_update_config(payload: dict, command_id: str = ""):
    """batchIntervalMin + gwUploadIntervalSec in config.json aktualisieren."""
    global _batch_interval_min
    try:
        config = read_config()
        if "batchIntervalMin" in payload:
            config["batchIntervalMin"] = int(payload["batchIntervalMin"])
        if "gwUploadIntervalSec" in payload:
            config["gwUploadIntervalSec"] = int(payload["gwUploadIntervalSec"])
        CONFIG_JSON.write_text(json.dumps(config, indent=2))
        with _lock:
            _batch_interval_min = config.get("batchIntervalMin", 0)
        print(f"[Config] batchIntervalMin={_batch_interval_min}, gwUploadIntervalSec={config.get('gwUploadIntervalSec',60)}")
        _report_to_portal("ack", {"success": True}, command_id)
    except Exception as exc:
        print(f"[Config] Fehler: {exc}")
        _report_to_portal("ack", {"success": False, "error": str(exc)}, command_id)

def _do_rotate_api_key(payload: dict, command_id: str = ""):
    """Neuen API-Key in config.json schreiben."""
    new_key = payload.get("newApiKey", "")
    if not new_key:
        return
    try:
        config = read_config()
        config["apiKey"] = new_key
        CONFIG_JSON.write_text(json.dumps(config, indent=2))
        print("[Key] API-Key rotiert ✓")
        _report_to_portal("ack", {"success": True}, command_id)
    except Exception as exc:
        print(f"[Key] Fehler: {exc}")


# ─────────────────────────────────────────────────────────────────────────────
# mDNS
# ─────────────────────────────────────────────────────────────────────────────

def _start_mdns():
    try:
        from zeroconf import ServiceInfo, Zeroconf  # type: ignore
        try:    ip_str = socket.gethostbyname(socket.gethostname())
        except: ip_str = "127.0.0.1"
        info = ServiceInfo(
            "_http._tcp.local.",
            "MeinWetter Bridge._http._tcp.local.",
            addresses=[socket.inet_aton(ip_str)],
            port=PORT,
            properties={"path": "/"},
            server="meinwetter.local.",
        )
        zc = Zeroconf()
        zc.register_service(info)
        print(f"[mDNS] ✓ meinwetter.local:{PORT}")
    except ImportError:
        print("[mDNS] zeroconf nicht installiert")
    except Exception as exc:
        print(f"[mDNS] Fehler: {exc}")


# ─────────────────────────────────────────────────────────────────────────────
# QR-Code
# ─────────────────────────────────────────────────────────────────────────────

def make_qr_svg(url: str) -> str:
    try:
        import io
        import qrcode                   # type: ignore
        import qrcode.image.svg         # type: ignore
        qr  = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage)
        buf = io.BytesIO()
        qr.save(buf)
        svg = buf.getvalue().decode("utf-8")
        start = svg.find("<svg")
        return f'<div style="margin:20px auto;width:200px">{svg[start:] if start >= 0 else ""}</div>'
    except Exception:
        return ""


# ─────────────────────────────────────────────────────────────────────────────
# HTML-Seiten
# ─────────────────────────────────────────────────────────────────────────────

_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0 }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
       background: #fafaf9; min-height: 100vh;
       display: flex; flex-direction: column; align-items: center;
       justify-content: center; padding: 24px }
.logo { display: inline-block; text-align: center; margin-bottom: 28px; line-height: 1 }
.logo .wordmark { font-size: 1.5rem; display: block; white-space: nowrap; margin-bottom: 4px }
.logo .light { font-weight: 300; color: #374151 }
.logo .bold  { font-weight: 800; color: #374151 }
.logo .amber { font-weight: 800; color: #d97706 }
.logo .sub   { display: block; font-size: 3.375rem; font-weight: 800; color: #9ca3af;
               letter-spacing: 0.02em; text-transform: uppercase }
.card { background: white; border-radius: 14px; padding: 32px; max-width: 420px;
        width: 100%; box-shadow: 0 2px 12px rgba(0,0,0,.08); text-align: center }
h2 { font-size: 20px; font-weight: 700; margin-bottom: 10px; color: #111 }
p  { color: #666; line-height: 1.6; font-size: 14px; margin-bottom: 10px }
.code { font-family: monospace; font-size: 28px; letter-spacing: 4px;
        background: #fef3c7; padding: 14px 24px; border-radius: 10px;
        display: inline-block; margin: 16px 0; color: #92400e; font-weight: 700 }
.btn { display: inline-block; margin-top: 20px; padding: 14px 32px;
       background: #d97706; color: white; text-decoration: none;
       border-radius: 10px; font-weight: 700; font-size: 16px; width: 100% }
.btn:hover { background: #b45309 }
.link { font-size: 12px; color: #999; margin-top: 16px; word-break: break-all }
.link a { color: #d97706 }
.badge { display: inline-flex; align-items: center; gap: 6px; font-size: 12px;
         padding: 4px 12px; border-radius: 99px; margin-top: 16px }
.badge.green { background: #f0fdf4; color: #166534; border: 1px solid #bbf7d0 }
.badge.amber { background: #fffbeb; color: #92400e; border: 1px solid #fde68a }
.dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; flex-shrink: 0 }
.dot.green { background: #22c55e }
.dot.amber { background: #f59e0b }
"""

def _page(content: str) -> bytes:
    return f"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MeinWetter.jetzt Bridge</title>
<style>{_CSS}</style>
</head>
<body>
<div class="logo">
  <span class="wordmark"><span class="light">Mein</span><span class="bold">Wetter</span><span class="amber">.jetzt</span></span>
  <span class="sub">Bridge</span>
</div>
{content}
</body>
</html>""".encode("utf-8")


def render_pending(code: str, activate_url: str) -> bytes:
    qr = make_qr_svg(activate_url)
    return _page(f"""
<div class="card">
  <h2>Bridge aktivieren</h2>
  <p>Scanne den QR-Code oder klicke den Link, um diese Bridge mit deinem Account zu verbinden.</p>
  <div class="code">{code}</div>
  {qr}
  <a class="btn" href="{activate_url}" target="_blank">Jetzt verbinden →</a>
  <p class="link">
    Oder öffne: <a href="{activate_url}">{activate_url}</a>
  </p>
</div>""")


def render_connected(bridge_name: str, account_name: str) -> bytes:
    portal_url = f"{BROWSER_URL}/dashboard/bridges"
    with _lock:
        sse = _SSE_CONNECTED
        cnt = _ecowitt_count
        bat = _batch_interval_min
    sse_badge = (
        '<span class="badge green"><span class="dot green"></span>Portal-Verbindung aktiv</span>'
        if sse else
        '<span class="badge amber"><span class="dot amber"></span>Portal-Verbindung wird aufgebaut …</span>'
    )
    push_info = (
        f'<p style="margin-top:12px;font-size:13px;color:#888">{cnt} Ecowitt-Push(es) empfangen</p>'
        if cnt else ''
    )
    batch_info = (
        f'<p style="margin-top:4px;font-size:12px;color:#aaa">Batch-Intervall: {bat} Min</p>'
        if bat > 0 else
        '<p style="margin-top:4px;font-size:12px;color:#aaa">Übertragung: sofort</p>'
    )
    return _page(f"""
<div class="card">
  <h2>✓ Verbunden</h2>
  <p><strong>{bridge_name}</strong><br>
  <span style="color:#999;font-size:13px">{account_name}</span></p>
  {sse_badge}
  {push_info}
  {batch_info}
  <a class="btn" href="{portal_url}" target="_blank">Portal öffnen →</a>
</div>""")


# ─────────────────────────────────────────────────────────────────────────────
# HTTP Handler
# ─────────────────────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args): pass  # kein Log-Spam

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path

        if path == "/health":
            body = json.dumps({"status": "ok", "sse": _SSE_CONNECTED}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        # /info — gibt die lokale IP der Bridge zurück (für Portal-Vorschlag)
        if path == "/info":
            body = json.dumps({"ip": _local_ip, "port": PORT}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        state = read_ui_state()
        if state.get("status") == "connected":
            body = render_connected(
                state.get("bridgeName",  "Meine Bridge"),
                state.get("accountName", ""),
            )
        elif state.get("status") == "pending":
            body = render_pending(state.get("code", ""), state.get("url", ""))
        else:
            body = _page('<div class="card"><h2>Bridge startet …</h2><p>Einen Moment bitte.</p></div>')

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path   = urllib.parse.urlparse(self.path).path
        length = int(self.headers.get("Content-Length", 0))
        body   = self.rfile.read(length).decode("utf-8", errors="replace")

        if path != "/ecowitt":
            self.send_response(404)
            self.end_headers()
            return

        fields     = dict(urllib.parse.parse_qsl(body, keep_blank_values=True))
        gateway_ip = self.client_address[0]

        print(f"[Ecowitt] Push von {gateway_ip} – {fields.get('stationtype','?')} "
              f"PASSKEY={fields.get('PASSKEY','?')[:8]}… ({len(fields)} Felder)")

        sensors     = query_lan_api(gateway_ip)
        status_code, err = forward_to_ingest(fields, sensors, gateway_ip)

        with _lock:
            global _ecowitt_count
            _ecowitt_count += 1

        if status_code < 400:
            print(f"[Ecowitt] → Ingest {status_code} ✓")
        else:
            print(f"[Ecowitt] → Ingest {status_code} ✗  {err}")

        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")


# ─────────────────────────────────────────────────────────────────────────────
# Start
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    # Lokale IP ermitteln
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        _local_ip = s.getsockname()[0]
        s.close()
    except Exception:
        _local_ip = "?"

    # Batch-Intervall aus config.json laden
    _cfg = read_config()
    _batch_interval_min = int(_cfg.get("batchIntervalMin", 0))

    # Threads starten
    threading.Thread(target=_sse_command_listener, daemon=True).start()
    threading.Thread(target=_batch_flush_worker,   daemon=True).start()
    _start_mdns()

    print(f"[Bridge] UI:      http://{_local_ip}:{PORT}")
    print(f"[Bridge] Ecowitt: http://{_local_ip}:{PORT}/ecowitt")
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
