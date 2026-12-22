"""
baumer_client.py — Conector HTTP / REST en Tiempo Real con Cámara Baumer VeriSens XF200
Extrae estadísticas (OK, NOK, Rechazos, Cadencia, Receta) y la imagen en vivo
directamente desde el servicio web de la cámara en http://10.0.0.55:8080.
Registra cada pulso de inspección en SQLite y alimenta el Watchdog de paradas.
Optimizado con HTTP Keep-Alive, timeout de 2.2s y endpoint last_image.bmp
para conteo caja por caja instantáneo sin retardo de imagen.
"""

import http.client
import base64
import json
import time
import os
import threading
import subprocess
from datetime import datetime

# Configuración de la cámara
BAUMER_IP = os.getenv("BAUMER_IP", "10.0.0.55")
BAUMER_PORT = int(os.getenv("BAUMER_PORT", 8080))
BAUMER_PATH = "/service/v1/processing/last_image.bmp?data=statistics,graphicalPrimitives,jobCheck,jobLiveData&dataContainer=embedded"
BAUMER_URL = f"http://{BAUMER_IP}:{BAUMER_PORT}{BAUMER_PATH}"
BAUMER_AUTO_RECONNECT_WIFI = os.getenv("BAUMER_AUTO_RECONNECT_WIFI", "0").strip().lower() in ("1", "true", "yes")

_estado_camara = {
    "conectada": False,
    "ip": BAUMER_IP,
    "port": BAUMER_PORT,
    "ultimo_frame": None,
    "ultimo_sync": None,
    "job_activo": None,
    "pases_acumulados": 0,
    "fallas_acumuladas": 0,
    "porcentaje_falla": 0.0,
    "ultimo_resultado": None,
    "ultima_causa": None,
    "error_mensaje": None,
    "wifi_ip": None,
    "diagnostico_red": None,
    "total_inspecciones": 0
}

_lock = threading.Lock()
_running = False
_thread = None
_last_wifi_retry = 0.0
_baseline_reset_requested = False


def get_camera_status():
    with _lock:
        return dict(_estado_camara)


def reset_camera_baseline():
    """Restablece los contadores base para que el próximo conteo arranque en cero."""
    global _baseline_reset_requested
    with _lock:
        _baseline_reset_requested = True
    print("[BAUMER CLIENT] Solicitud de reseteo de baseline recibida.")


def _obtener_ip_wifi_windows():
    """Lee la dirección IPv4 actual de la interfaz Wi-Fi en Windows sin requerir permisos de administrador."""
    try:
        res = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=3, encoding="cp850", errors="ignore")
        en_wifi = False
        for linea in res.stdout.splitlines():
            l_low = linea.lower()
            if "adaptador" in l_low or "adapter" in l_low:
                en_wifi = ("wi-fi" in l_low or "wifi" in l_low) and ("direct" not in l_low) and ("*" not in l_low)
                continue
            if en_wifi and "ipv4" in l_low and ":" in linea:
                return linea.split(":", 1)[1].strip()
    except Exception:
        pass
    return None


def _intentar_reconectar_wifi():
    """
    Reconexión Wi-Fi opcional hacia Ewon_Wifi_AP (solo si BAUMER_AUTO_RECONNECT_WIFI=1).
    Desactivada por defecto para evitar invocaciones de 'netsh wlan' en servidores/VM bajo EDR corporativo.
    """
    if os.getenv("BAUMER_AUTO_RECONNECT_WIFI", "1" if BAUMER_AUTO_RECONNECT_WIFI else "0").strip().lower() not in ("1", "true", "yes"):
        return
    global _last_wifi_retry
    ahora = time.time()
    if ahora - _last_wifi_retry < 25.0:
        return
    _last_wifi_retry = ahora
    try:
        wifi_ip = _obtener_ip_wifi_windows()
        res = subprocess.run(["netsh", "wlan", "show", "interfaces"], capture_output=True, text=True, timeout=3, errors="ignore")
        out_low = res.stdout.lower()
        diag = None

        if "desconectado" in out_low or "disconnected" in out_low:
            diag = "Wi-Fi desconectado — reconectando a Ewon_Wifi_AP..."
            subprocess.run(["netsh", "wlan", "connect", "name=Ewon_Wifi_AP"], capture_output=True, timeout=4)
        elif wifi_ip and wifi_ip.startswith("169.254."):
            diag = f"Wi-Fi en {wifi_ip} (Ewon sin DHCP) — reintentando reconexión..."
            print(f"[BAUMER WIFI] {diag}")
            subprocess.run(["netsh", "wlan", "disconnect"], capture_output=True, timeout=4)
            time.sleep(1.5)
            subprocess.run(["netsh", "wlan", "connect", "name=Ewon_Wifi_AP"], capture_output=True, timeout=4)
        elif wifi_ip and not wifi_ip.startswith("10.0.0."):
            diag = f"Wi-Fi en red distinta ({wifi_ip}, se requiere 10.0.0.x)"

        with _lock:
            _estado_camara["wifi_ip"] = wifi_ip
            _estado_camara["diagnostico_red"] = diag
            if diag:
                _estado_camara["error_mensaje"] = diag
    except Exception:
        pass


class _BaumerHttpClient:
    def __init__(self, ip=BAUMER_IP, port=BAUMER_PORT, timeout=2.2):
        self.ip = ip
        self.port = port
        self.timeout = timeout
        self.conn = None

    def close(self):
        if self.conn:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def fetch_frame(self):
        if not self.conn:
            self.conn = http.client.HTTPConnection(self.ip, self.port, timeout=self.timeout)
        try:
            self.conn.request(
                "GET",
                BAUMER_PATH,
                headers={
                    "User-Agent": "Dashboard4.0-BaumerConnector/1.0",
                    "Connection": "keep-alive"
                }
            )
            resp = self.conn.getresponse()
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            data = resp.read()
            pos = data.find(b"data:application/json;base64,")
            if pos == -1:
                return None, data
            end_0 = data.find(b"\x00", pos)
            if end_0 == -1:
                end_0 = data.find(b"\r", pos)
            if end_0 == -1:
                end_0 = pos + 4096
            b64_str = data[pos + len(b"data:application/json;base64,"):end_0]
            meta = json.loads(base64.b64decode(b64_str).decode("utf-8", errors="ignore"))
            return meta, data
        except Exception as e:
            self.close()
            raise e


def fetch_camera_frame(retries=1, timeout=2.2):
    """Función de consulta rápida con cierre limpio."""
    client = _BaumerHttpClient(timeout=timeout)
    try:
        return client.fetch_frame()
    finally:
        client.close()


def _baumer_polling_worker(on_inspection_callback=None, watchdog=None, save_image_path=None):
    global _running, _baseline_reset_requested
    client = _BaumerHttpClient(timeout=2.2)
    last_frame_id = None
    last_passes = None
    last_fails = None
    initial_sync_done = False
    consecutive_errors = 0

    print(f"[BAUMER CONNECTOR] Iniciando sondeo activo ultrarrápido en {BAUMER_IP}:{BAUMER_PORT}...")

    while _running:
        try:
            meta, raw_bmp = client.fetch_frame()
            if meta:
                consecutive_errors = 0
                stats = meta.get("statistics") or {}
                total_obj = stats.get("total") or {}

                # Extracción robusta de pases y fallas
                p_val = total_obj.get("passes")
                if isinstance(p_val, dict):
                    passes = p_val.get("value", 0)
                elif isinstance(p_val, (int, float)):
                    passes = int(p_val)
                else:
                    passes = 0

                f_val = total_obj.get("fails")
                if isinstance(f_val, dict):
                    fails = f_val.get("value", 0)
                    fail_pct = f_val.get("@perCent", 0.0)
                elif isinstance(f_val, (int, float)):
                    fails = int(f_val)
                    total_p = passes + fails
                    fail_pct = round((fails / total_p * 100.0), 2) if total_p > 0 else 0.0
                else:
                    fails = 0
                    fail_pct = 0.0

                ts_obj = meta.get("timeStamp") or {}
                ts_id = f"{ts_obj.get('sec')}_{ts_obj.get('usec')}" if ts_obj.get("sec") is not None else None
                frame_id = stats.get("frameId") or ts_id
                job = stats.get("activeJob", {}).get("value") or "Sparkling 500mL"
                last_res = "OK" if (total_obj.get("result", {}).get("value") or fails == 0) else "NOK"

                feat = stats.get("feature", {}) if isinstance(stats.get("feature"), dict) else {}
                causa = feat.get("name", "Rechazo de visión") if last_res == "NOK" else None

                with _lock:
                    _estado_camara["conectada"] = True
                    _estado_camara["ultimo_frame"] = frame_id
                    _estado_camara["ultimo_sync"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    _estado_camara["job_activo"] = job
                    _estado_camara["pases_acumulados"] = passes
                    _estado_camara["fallas_acumuladas"] = fails
                    _estado_camara["total_inspecciones"] = passes + fails
                    _estado_camara["porcentaje_falla"] = fail_pct
                    _estado_camara["ultimo_resultado"] = last_res
                    _estado_camara["ultima_causa"] = causa
                    _estado_camara["error_mensaje"] = None
                    _estado_camara["diagnostico_red"] = None
                    do_reset = _baseline_reset_requested
                    if do_reset:
                        _baseline_reset_requested = False

                # Si se solicitó reseteo manual de conteo
                if do_reset:
                    last_passes = passes
                    last_fails = fails
                    last_frame_id = frame_id
                    print(f"[BAUMER RESET] Baseline restablecido en hardware: OK={passes}, NOK={fails}")
                    time.sleep(0.2)
                    continue

                # Sincronización inicial acumulada
                if not initial_sync_done:
                    initial_sync_done = True
                    last_passes = passes
                    last_fails = fails
                    last_frame_id = frame_id
                    print(f"[BAUMER CONECTADO] Hardware Baumer XF200 en línea. Job: {job} | Pases base: {passes} | Fallas base: {fails}")
                    if on_inspection_callback:
                        try:
                            on_inspection_callback("INIT", passes, fails, None)
                        except Exception as cb_err:
                            print(f"[BAUMER CB ERROR INIT] {cb_err}")
                else:
                    # 1. Delta de Pases (Paquetes Aprobados OK)
                    if last_passes is not None:
                        if passes > last_passes:
                            delta_ok = passes - last_passes
                            if delta_ok > 500:
                                delta_ok = 1
                            if on_inspection_callback:
                                try:
                                    on_inspection_callback("OK", passes, fails, None, count=delta_ok)
                                except Exception as cb_err:
                                    print(f"[BAUMER CB ERROR OK] {cb_err}")
                            if watchdog:
                                try:
                                    watchdog.registrar_pulso()
                                except Exception:
                                    pass
                            last_passes = passes
                        elif passes < last_passes:
                            # Cámara reiniciada en hardware
                            last_passes = passes

                    # 2. Delta de Fallas (Rechazos NOK)
                    if last_fails is not None:
                        if fails > last_fails:
                            delta_nok = fails - last_fails
                            if delta_nok > 200:
                                delta_nok = 1
                            if on_inspection_callback:
                                try:
                                    on_inspection_callback("NOK", passes, fails, causa, count=delta_nok)
                                except Exception as cb_err:
                                    print(f"[BAUMER CB ERROR NOK] {cb_err}")
                            last_fails = fails
                        elif fails < last_fails:
                            last_fails = fails

                # Guardar imagen en vivo solo si cambió el frame
                if save_image_path and raw_bmp and (frame_id != last_frame_id):
                    last_frame_id = frame_id
                    try:
                        tmp_path = save_image_path + ".tmp"
                        with open(tmp_path, "wb") as img_f:
                            img_f.write(raw_bmp)
                        if os.path.exists(save_image_path):
                            os.remove(save_image_path)
                        os.rename(tmp_path, save_image_path)
                    except Exception:
                        pass

        except Exception as e:
            consecutive_errors += 1
            if consecutive_errors >= 4:
                with _lock:
                    _estado_camara["conectada"] = False
                    _estado_camara["error_mensaje"] = str(e)
            if consecutive_errors >= 6:
                _intentar_reconectar_wifi()
            time.sleep(0.5)

        time.sleep(0.3)

    client.close()


def start_baumer_poller(on_inspection_callback=None, watchdog=None, save_image_path=None):
    global _running, _thread
    if not _running:
        _running = True
        _thread = threading.Thread(
            target=_baumer_polling_worker,
            args=(on_inspection_callback, watchdog, save_image_path),
            daemon=True
        )
        _thread.start()


def stop_baumer_poller():
    global _running
    _running = False
