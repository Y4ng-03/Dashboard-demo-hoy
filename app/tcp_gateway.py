"""
tcp_gateway.py — Middleware TCP Socket Server Robusto
Escucha en 10.0.0.58:PORT los mensajes de la cámara Baumer VeriSens XF200
e inserta cada resultado en la base de datos SQLite con detector de paradas Watchdog.

Protocolo Baumer Data Output (cadena típica):
  "OK\r\n"  |  "NOK;Termoencogible_roto\r\n" | "1\r\n" | "0;Causa\r\n"

Ejecutar en la PC Gateway (10.0.0.58):
    python app/tcp_gateway.py --host 0.0.0.0 --port 2351
"""
import socket
import threading
import sys
import os
import argparse
import time
import ipaddress
from datetime import datetime

sys.path.insert(0, os.path.dirname(__file__))
from db import init_db, insertar_inspeccion, registrar_parada, get_lote_activo, turno_actual

TCP_MAX_BUFFER_BYTES = 4096
TCP_CLIENT_TIMEOUT_S = 30.0


def get_tcp_gateway_allowed_ips() -> set:
    """Retorna el conjunto de IPs autorizadas para enviar tramas al receptor TCP 2351."""
    baumer_ip = os.getenv("BAUMER_IP", "10.0.0.55").strip()
    raw = os.getenv("TCP_GATEWAY_ALLOWED_IPS", f"{baumer_ip},127.0.0.1,::1")
    allowed = set()
    for part in raw.split(","):
        cand = part.strip()
        if not cand:
            continue
        try:
            allowed.add(str(ipaddress.ip_address(cand)))
        except ValueError:
            continue
    return allowed


def es_ip_tcp_gateway_permitida(ip_remota: str) -> bool:
    """Verifica si la IP remota está en la lista blanca del receptor TCP 2351."""
    if not ip_remota:
        return False
    try:
        ip_norm = str(ipaddress.ip_address(str(ip_remota).strip()))
    except ValueError:
        return False
    return ip_norm in get_tcp_gateway_allowed_ips()


def parse_baumer(raw: str):
    """
    Parsea la cadena enviada por la cámara Baumer.
    Formatos soportados:
      - "OK"
      - "NOK"
      - "NOK;Causa"
      - "1"  (1=OK, 0=NOK según config Baumer Data Output)
      - "0;Causa"
      - "PASS" / "FAIL"
    """
    raw = raw.strip()
    if not raw:
        return None, None
    raw_upper = raw.upper()

    if raw_upper in ("OK", "1", "PASS"):
        return "OK", None
    if raw_upper.startswith("NOK") or raw_upper.startswith("0") or raw_upper.startswith("FAIL"):
        parts = raw.split(";", 1)
        causa = parts[1].strip() if len(parts) > 1 else "Termoencogible_roto"
        # Limpiar causas comunes
        causa = causa.replace("_", " ")
        return "NOK", causa
    return None, None


class GatewayWatchdog:
    """Detecta paradas automáticamente si la cámara no emite datos por > TIMEOUT_PARADA s tras iniciar producción."""
    def __init__(self, linea="L4", timeout_s=5.0):
        self.linea = linea
        self.timeout_s = timeout_s
        self.ultimo_ts = None
        self.primer_pulso_recibido = False
        self.parada_activa = False
        self.inicio_parada = None
        self.lock = threading.Lock()
        self._running = True

    def registrar_pulso(self):
        with self.lock:
            ahora = datetime.now()
            if not self.primer_pulso_recibido:
                self.primer_pulso_recibido = True
                self.ultimo_ts = time.time()
                print(f"  [BAUMER XF200] Primer pulso recibido. Monitoreo en vivo iniciado para Línea {self.linea}.")
                return

            if self.parada_activa and self.inicio_parada:
                duracion = (ahora - self.inicio_parada).total_seconds()
                if duracion >= 2.0:
                    fin_str = ahora.strftime("%Y-%m-%d %H:%M:%S")
                    ini_str = self.inicio_parada.strftime("%Y-%m-%d %H:%M:%S")
                    registrar_parada(
                        ini_str, fin_str,
                        causa="Parada detectada por timeout de línea",
                        linea=self.linea,
                        turno=turno_actual(),
                        duracion_s=duracion,
                        tipo_parada="Operativa"
                    )
                    print(f"  [PARADA CERRADA] Duración: {duracion:.1f} s ({ini_str} -> {fin_str})")
                self.parada_activa = False
                self.inicio_parada = None
            self.ultimo_ts = time.time()

    def loop(self):
        while self._running:
            time.sleep(1.0)
            with self.lock:
                if not self.primer_pulso_recibido or self.ultimo_ts is None:
                    continue
                silencio = time.time() - self.ultimo_ts
                if silencio > self.timeout_s and not self.parada_activa:
                    self.parada_activa = True
                    # El inicio de la parada fue hace self.timeout_s segundos
                    self.inicio_parada = datetime.fromtimestamp(self.ultimo_ts)
                    print(f"  [PARADA DETECTADA] Silencio de línea > {self.timeout_s}s desde {self.inicio_parada.strftime('%H:%M:%S')}")


def handle_client(conn, addr, watchdog, linea, verbose):
    """Gestiona cada conexión entrante de la cámara con lista blanca de IP y cota de buffer."""
    remote_ip = addr[0] if isinstance(addr, (tuple, list)) and addr else ""
    if not es_ip_tcp_gateway_permitida(remote_ip):
        if verbose:
            print(f"[TCP SEGURIDAD] Conexión rechazada desde IP no autorizada: {addr}")
        try:
            conn.close()
        except Exception:
            pass
        return

    if verbose:
        print(f"[TCP] Conexión establecida desde cámara/cliente autorizado: {addr}")
    buffer = ""

    try:
        conn.settimeout(TCP_CLIENT_TIMEOUT_S)
        while True:
            data = conn.recv(1024)
            if not data:
                break
            buffer += data.decode("utf-8", errors="replace")
            if len(buffer) > TCP_MAX_BUFFER_BYTES:
                if verbose:
                    print(f"[TCP SEGURIDAD] Trama sobredimensionada rechazada desde {addr}")
                break

            while "\n" in buffer or "\r" in buffer:
                line, buffer = buffer.replace("\r\n", "\n").split("\n", 1) if "\n" in buffer else (buffer, "")
                line = line.strip()
                if not line or len(line) > 256:
                    continue

                resultado, causa = parse_baumer(line)
                if resultado:
                    watchdog.registrar_pulso()
                    insertar_inspeccion(resultado, causa, linea, turno_actual())
                    if verbose:
                        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                        icon = "[OK]" if resultado == "OK" else "[NOK]"
                        print(f"  [{ts}] {icon} {resultado:<4} | {causa or 'Conforme'}")
                elif verbose:
                    print(f"  [?] Trama no reconocida: {line!r}")

    except (socket.timeout, ConnectionResetError, OSError) as e:
        if verbose:
            print(f"[TCP] Error de red, timeout o reinicio de socket: {e}")
    finally:
        conn.close()
        if verbose:
            print(f"[TCP] Desconectado: {addr}")


def start_gateway(host="0.0.0.0", port=2351, linea="L4", verbose=True):
    init_db()
    lote = get_lote_activo()
    watchdog = GatewayWatchdog(linea=linea, timeout_s=5.0)
    threading.Thread(target=watchdog.loop, daemon=True).start()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(5)

    print(f"\n{'='*60}")
    print(f"  TCP GATEWAY 4.0 · LÍNEA 4 EMPRESAS POLAR")
    print(f"  Escuchando en: {host}:{port}")
    print(f"  Lote Activo:   [{lote.get('codigo')}] {lote.get('producto')}")
    print(f"  Línea:         {linea} | Turno: {turno_actual()}")
    print(f"  Watchdog:      Detección de paradas activa (> 5s)")
    print(f"{'='*60}\n")

    while True:
        conn, addr = srv.accept()
        t = threading.Thread(target=handle_client, args=(conn, addr, watchdog, linea, verbose), daemon=True)
        t.start()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TCP Gateway 4.0 — Baumer VeriSens → SQLite")
    parser.add_argument("--host",    default="0.0.0.0")
    parser.add_argument("--port",    type=int, default=2351)
    parser.add_argument("--linea",   default="L4")
    parser.add_argument("--verbose", action="store_true", default=True)
    args = parser.parse_args()
    start_gateway(args.host, args.port, args.linea, args.verbose)
