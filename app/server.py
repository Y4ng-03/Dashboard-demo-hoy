"""

server.py — Servidor Flask Dashboard 4.0 · Línea 4 Empresas Polar

Proporciona la interfaz web corporativa y la API REST en tiempo real con

soporte completo para bitácora y comentarios de paradas de línea.

"""

import sys

import os
import re
import csv

import io

import gzip

import time

import random

import threading

from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(__file__))

import logging
# Silenciar logs ruidosos de werkzeug y sondeo continuo en la terminal
logging.getLogger('werkzeug').setLevel(logging.ERROR)
logging.getLogger('urllib3').setLevel(logging.ERROR)
try:
    import flask.cli
    flask.cli.show_server_banner = lambda *args: None
except Exception:
    pass

from flask import Flask, jsonify, render_template, request, Response, send_from_directory, send_file, session, redirect, url_for

from flask_cors import CORS

from db import (

    init_db,

    get_kpis,

    get_serie_temporal,

    get_paradas_recientes,

    justificar_parada,

    registrar_parada,

    get_lote_activo,

    cambiar_lote,

    get_historial_lotes,

    get_connection,

    sembrar_datos_prueba_completos,

    insertar_inspeccion,
    insertar_inspecciones_batch,
    limpiar_inspecciones_camara_turno,
    ajustar_inspecciones_camara_turno,

    turno_actual,

    registrar_corte,
    validar_tickets_no_duplicados,

    get_cortes_linea,

    eliminar_corte,
    editar_corte,
    get_corte_por_id,

    get_kpis_linea_manual,

    normalizar_linea,

    METADATOS_LINEAS,

    PROGRAMA_SEMANAL_PRODUCCION,

    get_plan_semanal,

    get_meta_programada_dia_turno,

    resembrar_cortes_minalba,

    set_override_estado_linea,

    limpiar_datos_para_produccion_real,

    CATALOGO_SKUS_MINALBA,

    get_catalogo_skus,
    verificar_usuario,
    get_usuario_por_id,

    LINEAS_BASE_OFICIALES,

    get_linea_base,

    get_estado_envolvedora,

    registrar_ticket_envolvedora,

    get_kpis_gerencia,

    get_cat_cpp_linea,

    validar_horario_registro,

    validar_cupo_diario_paletas,

    info_turno_actual,
    get_estado_programacion_turno,
    get_config_lineas_frontend,
    parsear_payload_qr,
    generar_firma_ticket,
    verificar_ticket_duplicado,
    detectar_salto_tickets,
    generar_svg_qr_ticket,
    registrar_talonario_qr,
    listar_talonarios_qr,
    get_cajas_por_paleta_sku,
    calcular_paletas_por_rangos_tickets,
    get_resumen_reporte_tiempos,
    guardar_reporte_tiempos_turno
)
import json

_base_app_dir = os.path.dirname(os.path.abspath(__file__))

app = Flask(

    __name__,

    template_folder=os.path.join(_base_app_dir, "templates"),

    static_folder=os.path.join(_base_app_dir, "static")

)

app.config["TEMPLATES_AUTO_RELOAD"] = True

app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

def _cargar_secret_key():
    """Clave de sesión: variable de entorno > archivo local persistente (aleatorio) > efímera.
    Ya no se usa una clave fija publicada en el código fuente."""
    env_key = os.environ.get("FLASK_SECRET_KEY")
    if env_key:
        return env_key
    import secrets as _secrets
    ruta = os.path.join(os.path.dirname(_base_app_dir), "data", ".flask_secret")
    try:
        if os.path.exists(ruta):
            with open(ruta, "r", encoding="utf-8") as f:
                val = f.read().strip()
            if len(val) >= 32:
                return val
        os.makedirs(os.path.dirname(ruta), exist_ok=True)
        val = _secrets.token_hex(32)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(ruta, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(val)
        return val
    except Exception:
        return _secrets.token_hex(32)

app.secret_key = _cargar_secret_key()
# Seguridad: login obligatorio, sesión 2 h, rate limiting, roles, CORS restringido (ver seguridad.py)
from seguridad import init_seguridad, csv_safe_cell, validar_archivo_importacion
init_seguridad(app)
# Optimización: OpenTelemetry, negociación WebP/AVIF, caché TTL, Brotli/Gzip, cola de trabajos
from optimizacion import init_optimizacion, convertir_imagen_moderna, paginar_lista
init_optimizacion(app)

# ── Modo de Operación: PRODUCCIÓN REAL POR DEFECTO ───────────────────────────

# _sim_activo es False para evitar generación de lecturas sintéticas

_sim_activo = False

_sim_thread = None

# ── Middleware Dual para Cámara Baumer XF200 (TCP 2351 + HTTP REST Poller 8080) ───

from tcp_gateway import GatewayWatchdog, handle_client

from baumer_client import start_baumer_poller, get_camera_status, reset_camera_baseline

try:

    _shared_watchdog = GatewayWatchdog(linea="L4", timeout_s=30.0)

    threading.Thread(target=_shared_watchdog.loop, daemon=True).start()

except Exception as _e:

    print("[WATCHDOG WARN]", _e)

_gateway_thread = None

def _run_tcp_gateway():
    if os.environ.get("TCP_GATEWAY_ENABLED", "1").strip().lower() in ("0", "false", "no"):
        print("[TCP GATEWAY] Deshabilitado por configuración (TCP_GATEWAY_ENABLED=0).")
        return
    try:
        import socket
        bind_host = os.environ.get("TCP_GATEWAY_HOST", "0.0.0.0").strip() or "0.0.0.0"
        bind_port = int(os.environ.get("TCP_GATEWAY_PORT", "2351"))
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((bind_host, bind_port))
        srv.listen(5)
        while True:
            conn, addr = srv.accept()
            threading.Thread(target=handle_client, args=(conn, addr, _shared_watchdog, "L4", True), daemon=True).start()
    except OSError as e:
        print(f"[TCP GATEWAY] Puerto 2351 ocupado o gestionado externamente ({e}). Continuando servidor web.")
    except Exception as e:
        print(f"[TCP GATEWAY] Error en middleware TCP: {e}")

def start_tcp_gateway():

    global _gateway_thread

    if _gateway_thread is None or not _gateway_thread.is_alive():

        _gateway_thread = threading.Thread(target=_run_tcp_gateway, daemon=True)

        _gateway_thread.start()

def _sincronizar_contadores_camara_turno(passes, fails, causa=None):
    """Sincroniza el contador del turno actual en L4 con los contadores reales de la cámara Baumer,
    distribuyendo las marcas de tiempo en el turno para evitar picos artificiales de cadencia."""
    now = datetime.now()
    from db import info_turno_actual
    info_t = info_turno_actual(now)
    dt_ini = datetime.strptime(info_t.get("inicio_prod_ts", f"{now.strftime('%Y-%m-%d')} 14:30:00"), "%Y-%m-%d %H:%M:%S")
    turno = turno_actual()
    lote = get_lote_activo()
    lote_id = lote["id"] if lote else 1

    kpis = get_kpis(510, linea="L4")
    db_ok = int(kpis.get("conformes_camara") or kpis.get("conformes", 0))
    db_nok = int(kpis.get("rechazos", 0))

    delta_ok = max(0, int(passes) - db_ok)
    delta_nok = max(0, int(fails) - db_nok)

    if delta_ok == 0 and delta_nok == 0:
        return 0, 0

    span_sec = max(60.0, (now - dt_ini).total_seconds() - 5.0)
    rows_to_insert = []

    if delta_ok > 0:
        step_ok = span_sec / float(delta_ok + 1)
        for i in range(delta_ok):
            ts_item = (dt_ini + timedelta(seconds=step_ok * (i + 1))).strftime("%Y-%m-%d %H:%M:%S")
            rows_to_insert.append((ts_item, "OK", None, "L4", turno, lote_id))

    if delta_nok > 0:
        step_nok = span_sec / float(delta_nok + 1)
        causa_txt = causa or "Contar superficies 1"
        for i in range(delta_nok):
            ts_item = (dt_ini + timedelta(seconds=step_nok * (i + 1))).strftime("%Y-%m-%d %H:%M:%S")
            rows_to_insert.append((ts_item, "NOK", causa_txt, "L4", turno, lote_id))

    if rows_to_insert:
        conn = get_connection()
        conn.executemany(
            "INSERT INTO inspecciones (timestamp, resultado, causa_nok, linea, turno, lote_id) VALUES (?, ?, ?, ?, ?, ?)",
            rows_to_insert
        )
        conn.commit()
        conn.close()
        if _shared_watchdog and delta_ok > 0:
            _shared_watchdog.registrar_pulso()

    return delta_ok, delta_nok

def _on_baumer_event(event_type, passes, fails, causa, count=1):
    now = datetime.now()
    from db import info_turno_actual, get_estado_programacion_turno
    info_t = info_turno_actual(now)

    # 1. Durante el tiempo de limpieza programado (06:00 a 07:30 a.m.) no se registran paquetes
    if info_t.get("en_limpieza") and event_type in ("OK", "NOK"):
        return

    # 2. Registrar pulsos de cámara en vivo
    turno = turno_actual()

    if event_type == "INIT":
        d_ok, d_nok = _sincronizar_contadores_camara_turno(passes, fails, causa)
        if d_ok or d_nok:
            _kpi_cache_clear()
        print(f"[BAUMER SYNC] Cámara Baumer vinculada. Contadores de hardware: OK={passes}, NOK={fails} (Sincronizados +{d_ok} OK, +{d_nok} NOK).")
        return

    elif event_type == "OK":
        insertar_inspecciones_batch("OK", None, "L4", turno, count=max(1, int(count)))
        _kpi_cache_clear()
        if _shared_watchdog:
            _shared_watchdog.registrar_pulso()

    elif event_type == "NOK":
        # Registrar rechazo real si la línea está operando (no reiniciar el watchdog para permitir detección de parada)
        insertar_inspecciones_batch("NOK", causa or "Contar superficies 1", "L4", turno, count=max(1, int(count)))
        _kpi_cache_clear()

CAUSAS_NOK_SIM = [

    "Termoencogible roto",

    "Etiqueta desplazada",

    "Envase inclinado",

    "Fill bajo",

    "Doble tapado",
    "Tapa mal posicionada",

    "Arruga en sellado"

]

def _avanzar_simulacion_ticket_linea(linea):
    """Avanza la producción simulada de líneas manuales agregando una paleta al último corte."""
    try:
        conn = get_connection()
        cur = conn.execute("""
            SELECT id, paletas_corte, paletas_acumuladas, ticket_fin, cajas_por_paleta, cajas_conformes
            FROM cortes_produccion
            WHERE linea=? AND DATE(timestamp) = DATE('now', 'localtime')
            ORDER BY id DESC LIMIT 1
        """, (linea,))
        row = cur.fetchone()
        if row:
            cid = row["id"]
            pal_corte = int(row["paletas_corte"] or 0)
            pal_acum = int(row["paletas_acumuladas"] or 0)
            t_fin = int(row["ticket_fin"] or 600000)
            cpp = max(1, int(row["cajas_por_paleta"] or 90))
            conn.execute("""
                UPDATE cortes_produccion
                SET paletas_corte = paletas_corte + 1,
                    paletas_acumuladas = paletas_acumuladas + 1,
                    ticket_fin = ticket_fin + 1,
                    cajas_conformes = (paletas_corte + 1) * cajas_por_paleta,
                    timestamp = datetime('now', 'localtime')
                WHERE id = ?
            """, (cid,))
            conn.commit()
        conn.close()
    except Exception as e:
        print(f"[SIMULADOR ERROR TICKET {linea}]", e)

def _continuous_sim_loop():
    """Mantiene todas las líneas con generación continua de datos para pruebas."""
    global _sim_activo
    contador = 0
    while True:
        if _sim_activo:
            # 1. Línea 4: pulsos de inspección continua (~24 u/min)
            try:
                resultado = "OK" if random.random() < 0.965 else "NOK"
                causa = None if resultado == "OK" else random.choice(CAUSAS_NOK_SIM)
                lote = get_lote_activo()
                insertar_inspeccion(resultado, causa, "L4", turno_actual(), lote.get("id"))
                _kpi_cache_clear()
            except Exception as e:
                print("[SIMULADOR BG ERROR L4]", e)

            # 2. Líneas 1, 2 y 3: avance periódico de tickets cada ~25s (10 iteraciones de 2.5s)
            contador += 1
            if contador % 10 == 0:
                lin_sim = ["L1", "L2", "L3"][(contador // 10) % 3]
                _avanzar_simulacion_ticket_linea(lin_sim)
                _kpi_cache_clear()

        time.sleep(2.5)

def start_continuous_sim():

    global _sim_thread

    if _sim_thread is None or not _sim_thread.is_alive():

        _sim_thread = threading.Thread(target=_continuous_sim_loop, daemon=True)

        _sim_thread.start()

# ══════════════════════════════════════════════════════════════════════════════
# MÓDULO DE AUTENTICACIÓN Y CONTROL DE ACCESO (POLAR / MINALBA)
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/terminos")
@app.route("/terms")
def pagina_terminos():
    return render_template(
        "legal.html",
        titulo="Términos del Servicio",
        seccion="terminos",
        fecha_doc="2026-11-22",
    )


@app.route("/privacidad")
@app.route("/privacy")
def pagina_privacidad():
    return render_template(
        "legal.html",
        titulo="Política de Privacidad y Protección de Datos",
        seccion="privacidad",
        fecha_doc="2026-12-01",
    )


@app.route("/cookies")
def pagina_cookies():
    return render_template(
        "legal.html",
        titulo="Política de Cookies y Almacenamiento Local",
        seccion="cookies",
        fecha_doc="2026-12-01",
    )


@app.route("/")

@app.route("/gerencia")

@app.route("/linea/<string:linea_id>")

def index(linea_id=None):

    # Solo se aceptan identificadores conocidos (evita inyectar texto en la plantilla)
    linea_id = str(linea_id or "GERENCIA").upper()
    if linea_id in ("1", "2", "3", "4"):
        linea_id = "L" + linea_id
    if linea_id not in ("GERENCIA", "L1", "L2", "L3", "L4"):
        linea_id = "GERENCIA"

    fecha_hoy = datetime.now().strftime("%d/%m/%Y")
    lineas_config_json = json.dumps(get_config_lineas_frontend(), ensure_ascii=False)
    ssr_boot_json = json.dumps(
        {
            "linea_inicial": linea_id,
            "fecha_hoy": fecha_hoy,
            "turno_actual": turno_actual(),
            "ts_servidor": int(time.time()),
        },
        ensure_ascii=False,
    )
    return render_template(
        "index.html",
        linea_inicial=linea_id,
        fecha_hoy=fecha_hoy,
        user=session.get("user"),
        lineas_config_json=lineas_config_json,
        ssr_boot_json=ssr_boot_json,
    )

@app.route("/api/linea/<linea_id>/toggle_estado", methods=["POST"])
def api_linea_toggle_estado(linea_id):
    """
    Alterna o fija el estado operativo dinámico de una línea:
    - 'activar' -> Fija override en 'ACTIVA'
    - 'detener' -> Fija override en 'DETENIDA'
    - 'auto'    -> Restaura el comportamiento automático del plan oficial
    - Sin parámetro 'accion' -> Alterna entre ACTIVA y DETENIDA
    """
    from db import (
        normalizar_linea,
        get_override_estado_linea,
        set_override_estado_linea,
        get_estado_programacion_turno
    )
    lin = normalizar_linea(linea_id)
    data = request.get_json(silent=True) or {}
    accion = data.get("accion")

    actual = get_override_estado_linea(lin)
    prog_actual = get_estado_programacion_turno(lin)
    esta_corriendo = prog_actual.get("programada", True)

    if accion == "activar":
        nuevo = "ACTIVA"
    elif accion == "detener":
        nuevo = "DETENIDA"
    elif accion == "auto":
        nuevo = "AUTO"
    else:
        nuevo = "DETENIDA" if esta_corriendo else "ACTIVA"

    set_override_estado_linea(lin, nuevo)
    prog_nuevo = get_estado_programacion_turno(lin)

    return jsonify({
        "success": True,
        "linea": lin,
        "estado_override": nuevo,
        "programada": prog_nuevo.get("programada", False),
        "estado": prog_nuevo.get("estado", "PARADA"),
        "badge": prog_nuevo.get("badge", "PARADA"),
        "motivo": prog_nuevo.get("motivo", "")
    })

@app.route("/api/linea/arranque", methods=["GET", "POST"])
def api_linea_arranque():
    """Consulta o actualiza el registro de hora, ticket y operador de arranque de línea."""
    from db import get_registro_arranque, set_registro_arranque, OPERADORES_ARRANQUE
    if request.method == "POST":
        data = request.get_json() or {}
        linea = data.get("linea", "L1")
        hora = (data.get("hora") or "").strip()
        if not hora:
            return jsonify({"success": False, "error": "Debe indicar la hora de arranque (hh:mm)"}), 400
        responsable = (data.get("responsable") or "").strip() or OPERADORES_ARRANQUE[0]
        turno = data.get("turno") or request.args.get("turno")
        fecha_str = data.get("fecha") or request.args.get("fecha")
        ticket_arranque = data.get("ticket_arranque")
        res = set_registro_arranque(
            linea,
            hora,
            responsable,
            turno_code=turno,
            fecha_str=fecha_str,
            ticket_arranque=ticket_arranque,
        )
        # Si un supervisor registra arranque en una línea, activarla de inmediato en Dashboard y Envolvedora
        try:
            set_override_estado_linea(linea, "ACTIVA", "Arranque registrado por supervisor")
        except Exception:
            pass
        _KPI_CACHE.clear()
        return jsonify({"success": True, "arranque": res})
    linea = request.args.get("linea", "L1")
    turno = request.args.get("turno")
    fecha_str = request.args.get("fecha")
    res = get_registro_arranque(linea, turno_code=turno, fecha_str=fecha_str)
    return jsonify({"success": True, "arranque": res, "operadores": OPERADORES_ARRANQUE})

@app.route("/api/linea2/formato", methods=["GET", "POST"])
@app.route("/api/linea4/formato", methods=["GET", "POST"])
@app.route("/api/linea/<linea_id>/formato", methods=["GET", "POST"])
def api_linea_formato(linea_id=None):
    """
    Consulta o conmuta el formato activo de producción en Línea 2 (600ml / 1.5L) y Línea 4 (500ml / 1L).
    Permite cambiar en caliente los CPP, cadencias, velocidad nominal y metas oficiales.
    """
    from db import get_formato_linea2, set_formato_linea2, get_formato_linea4, set_formato_linea4, normalizar_linea
    if not linea_id:
        linea_id = "L4" if "/linea4/" in request.path else "L2"
    lin = normalizar_linea(linea_id)
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        formato = data.get("formato") or data.get("sku") or request.form.get("formato")
        fecha = data.get("fecha") or request.args.get("fecha")
        turno = data.get("turno") or request.args.get("turno")
        hora_cambio = data.get("hora_cambio") or request.form.get("hora_cambio")
        if turno and str(turno).upper() == "ACTUAL":
            turno = None
        usr_sess = session.get("user") or {}
        usuario = usr_sess.get("username") or usr_sess.get("nombre") or ""
        if lin == "L2":
            res = set_formato_linea2(formato, fecha_str=fecha, turno_filtro=turno, hora_cambio=hora_cambio, usuario=usuario)
            try:
                from plc_client import sinoptico_simulador
                sinoptico_simulador.invalidar_cache_config()
            except Exception:
                pass
            _KPI_CACHE.clear()
            return jsonify(res)
        if lin == "L4":
            res = set_formato_linea4(formato, fecha_str=fecha, turno_filtro=turno, hora_cambio=hora_cambio, usuario=usuario)
            try:
                from plc_client import sinoptico_simulador
                sinoptico_simulador.invalidar_cache_config()
            except Exception:
                pass
            _KPI_CACHE.clear()
            return jsonify(res)
        return jsonify({"success": False, "error": f"Línea {lin} no admite conmutación de formatos múltiples"}), 400

    fecha_q = request.args.get("fecha")
    turno_q = request.args.get("turno")
    if turno_q and str(turno_q).upper() == "ACTUAL":
        turno_q = None
    if lin == "L2":
        return jsonify({"success": True, **get_formato_linea2(fecha_str=fecha_q, turno_filtro=turno_q)})
    if lin == "L4":
        return jsonify({"success": True, **get_formato_linea4(fecha_str=fecha_q, turno_filtro=turno_q)})
    return jsonify({"success": True, "linea": lin})


@app.route("/api/linea/<linea_id>/formato/cambio/<int:cambio_id>", methods=["DELETE"])
def api_eliminar_cambio_formato(linea_id, cambio_id):
    """Elimina un evento de cambio de formato / cierre de producción registrado por error."""
    from db import eliminar_cambio_formato, normalizar_linea
    lin = normalizar_linea(linea_id)
    res = eliminar_cambio_formato(cambio_id, linea=lin)
    if res.get("success"):
        try:
            from plc_client import sinoptico_simulador
            sinoptico_simulador.invalidar_cache_config()
        except Exception:
            pass
        _KPI_CACHE.clear()
        return jsonify(res)
    return jsonify(res), 404

# ── CACHÉ TTL EN MEMORIA PARA ENDPOINTS DE KPIs DE ALTA FRECUENCIA ──────────
_KPI_CACHE_LOCK = threading.Lock()
_KPI_CACHE: dict[tuple, tuple[float, bytes]] = {}
_KPI_CACHE_MAX_ITEMS = 64


def _kpi_cache_get(key: tuple, ttl_s: float):
    now = time.monotonic()
    with _KPI_CACHE_LOCK:
        entry = _KPI_CACHE.get(key)
        if entry and (now - entry[0]) < ttl_s:
            return entry[1]
    return None


def _kpi_cache_set(key: tuple, payload_bytes: bytes):
    now = time.monotonic()
    with _KPI_CACHE_LOCK:
        if len(_KPI_CACHE) >= _KPI_CACHE_MAX_ITEMS:
            # Purgar entradas expiradas o la más antigua
            oldest_key = min(_KPI_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _KPI_CACHE.pop(oldest_key, None)
        _KPI_CACHE[key] = (now, payload_bytes)


def _kpi_cache_clear():
    with _KPI_CACHE_LOCK:
        _KPI_CACHE.clear()


@app.after_request
def _invalidar_cache_kpi_en_escritura(response):
    if request.method in ("POST", "PUT", "DELETE", "PATCH") and request.path.startswith("/api/") and response.status_code < 400:
        _kpi_cache_clear()
        p = request.path
        if not p.startswith(("/api/auth/", "/api/simulador/", "/api/plc/ping", "/api/camara/", "/api/sistema/actualizar-github")):
            try:
                from db import programar_sync_db_github
                programar_sync_db_github(motivo=f"{request.method} {p}", delay_seg=20.0)
            except Exception:
                pass
    return response


@app.route("/api/sistema/actualizar-github", methods=["POST"])
def api_sistema_actualizar_github():
    """Descarga cambios de origin/main de forma segura (solo Admin/Gerencia)."""
    from db import actualizar_codigo_desde_github
    res = actualizar_codigo_desde_github()
    if res.get("success") and res.get("updated"):
        _kpi_cache_clear()
    return jsonify(res), (200 if res.get("success") else 500)


@app.route("/api/gerencia/kpis")
def api_gerencia_kpis():

    """Retorna los datos ejecutivos consolidando las 4 líneas de producción."""

    turno = request.args.get("turno")

    fecha = request.args.get("fecha")

    cache_key = ("gerencia_kpis", turno or "", fecha or "", bool(_sim_activo))
    cached = _kpi_cache_get(cache_key, ttl_s=2.5)
    if cached is not None:
        return Response(cached, mimetype="application/json")

    resp = get_kpis_gerencia(turno_filtro=turno, fecha_str=fecha)

    resp["simulador_activo"] = _sim_activo

    out = jsonify(resp)
    _kpi_cache_set(cache_key, out.get_data())
    return out

@app.route("/favicon.ico")

def favicon():

    return send_from_directory(os.path.join(app.root_path, "static"), "favicon.ico", mimetype="image/vnd.microsoft.icon")

@app.route("/api/kpis_bundle")

def api_kpis_bundle():

    """Retorna en una sola llamada los KPIs, serie temporal y paradas para máxima velocidad."""

    ventana = int(request.args.get("ventana", 60))

    linea = request.args.get("linea", "L4")

    res = int(request.args.get("res", 30))

    turno = request.args.get("turno")

    fecha = request.args.get("fecha")

    cache_key = ("kpis_bundle", ventana, linea, res, turno or "", fecha or "", bool(_sim_activo))
    cached = _kpi_cache_get(cache_key, ttl_s=2.0)
    if cached is not None:
        return Response(cached, mimetype="application/json")

    kpis = get_kpis(ventana, linea, turno_filtro=turno, fecha_str=fecha)

    kpis["simulador_activo"] = _sim_activo

    kpis["camara_baumer"] = get_camera_status()

    serie = get_serie_temporal(ventana, linea, res, turno_filtro=turno, fecha_str=fecha)

    paradas = get_paradas_recientes(ventana if ventana >= 60 else 60, linea)

    out = jsonify({

        "kpis": kpis,

        "serie": serie,

        "paradas": paradas

    })
    _kpi_cache_set(cache_key, out.get_data())
    return out

@app.route("/api/kpis")

def api_kpis():

    ventana = int(request.args.get("ventana", 60))

    linea = request.args.get("linea", "L4")

    turno = request.args.get("turno")

    fecha = request.args.get("fecha")

    kpis = get_kpis(ventana, linea, turno_filtro=turno, fecha_str=fecha)

    kpis["simulador_activo"] = _sim_activo

    kpis["camara_baumer"] = get_camera_status()

    return jsonify(kpis)

@app.route("/camara")
def vista_camara():
    """Interfaz Cockpit en Tiempo Real de la Cámara Baumer VeriSens XF200."""
    return render_template("camara.html", user=session.get("user"))

@app.route("/api/camara/sincronizar", methods=["POST"])
def api_camara_sincronizar():
    """Sincroniza los contadores de paquetes del dashboard con el hardware de la cámara Baumer."""
    status = get_camera_status()
    if not status.get("conectada"):
        return jsonify({"success": False, "error": "Cámara Baumer (10.0.0.55) no conectada o fuera de línea"}), 400

    passes = status.get("pases_acumulados", 0)
    fails = status.get("fallas_acumuladas", 0)

    delta_ok, delta_nok = _sincronizar_contadores_camara_turno(
        passes, fails, status.get("ultima_causa") or "Rechazo de visión"
    )

    return jsonify({
        "success": True,
        "delta_ok": delta_ok,
        "delta_nok": delta_nok,
        "total_camara": passes + fails,
        "message": f"Sincronizados exitosamente {delta_ok} paquetes OK y {delta_nok} rechazos desde hardware Baumer (Total en turno: {passes} OK / {fails} NOK)."
    })

@app.route("/api/camara/status")
def api_camara_status():
    """Estado en tiempo real de la conexión con la cámara Baumer VeriSens."""
    return jsonify(get_camera_status())

@app.route("/api/camara/limpiar_turno", methods=["POST"])
def api_camara_limpiar_turno():
    """Limpia únicamente las inspecciones de la cámara para el turno y fecha indicados (no borra cortes ni paradas)."""
    data = request.get_json(silent=True) or {}
    linea = data.get("linea", "L4")
    turno = data.get("turno")
    fecha = data.get("fecha")
    cnt = limpiar_inspecciones_camara_turno(linea=linea, turno=turno, fecha_str=fecha)
    try:
        reset_camera_baseline()
    except Exception as e:
        print(f"[CAMARA] Error reseteando baseline de hardware: {e}")
    _kpi_cache_clear()
    return jsonify({
        "success": True,
        "eliminadas": cnt,
        "message": f"Conteo de cámara de {linea} eliminado ({cnt} inspecciones borradas). Tus cortes y paradas siguen intactos."
    })


@app.route("/api/camara/ajustar_turno", methods=["POST"])
def api_camara_ajustar_turno():
    """Edita el conteo OK/NOK de la cámara Baumer para el turno y fecha seleccionados sin tocar cortes ni paradas."""
    data = request.get_json(silent=True) or {}
    linea = data.get("linea", "L4")
    turno = data.get("turno")
    fecha = data.get("fecha")
    try:
        ok_count = int(data.get("ok", 0))
        nok_count = int(data.get("nok", 0))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Los conteos OK y NOK deben ser números enteros."}), 400
    if ok_count < 0 or nok_count < 0 or ok_count > 50000 or nok_count > 50000:
        return jsonify({"success": False, "error": "Valores fuera de rango permitido (0 a 50000)."}), 400
    causa_nok = str(data.get("causa_nok") or "Ajuste manual cámara").strip()
    res = ajustar_inspecciones_camara_turno(
        linea=linea, ok_count=ok_count, nok_count=nok_count,
        turno=turno, fecha_str=fecha, causa_nok=causa_nok,
    )
    try:
        reset_camera_baseline()
    except Exception as e:
        print(f"[CAMARA] Error reseteando baseline tras ajuste: {e}")
    _kpi_cache_clear()
    return jsonify({
        "success": True,
        **res,
        "message": f"Conteo de cámara de {res['linea']} actualizado a {res['ok']} OK / {res['nok']} NOK ({res['turno']} · {res['fecha']})."
    })

@app.route("/api/camara/imagen")

def api_camara_imagen():

    """Retorna la última imagen de inspección en vivo de la cámara Baumer (negocia WebP/AVIF en redes lentas)."""

    img_path = os.path.join(app.root_path, "static", "img", "live_camera.bmp")
    if not os.path.exists(img_path):
        img_path = os.path.join(app.root_path, "static", "img", "empty_preview.png")
    if not os.path.exists(img_path):
        return ("No hay imagen disponible aún", 404)

    fmt_req = (request.args.get("format") or "").strip().lower()
    accept = (request.headers.get("Accept") or "").lower()
    fmt_target = None
    if fmt_req in ("webp", "avif"):
        fmt_target = fmt_req
    elif "image/avif" in accept and img_path.endswith(".png"):
        fmt_target = "avif"
    elif "image/webp" in accept:
        fmt_target = "webp"

    if fmt_target:
        raw, mime = convertir_imagen_moderna(img_path, fmt=fmt_target)
        if raw:
            return Response(raw, mimetype=mime, headers={"Vary": "Accept", "Cache-Control": "no-cache"})

    mime_orig = "image/bmp" if img_path.endswith(".bmp") else "image/png"
    return send_file(img_path, mimetype=mime_orig)

@app.route("/api/serie")

def api_serie():

    ventana = int(request.args.get("ventana", 60))

    linea = request.args.get("linea", "L4")

    res = int(request.args.get("res", 30))

    turno = request.args.get("turno")
    fecha = request.args.get("fecha")
    return jsonify(get_serie_temporal(ventana, linea, res, turno_filtro=turno, fecha_str=fecha))

@app.route("/api/paradas")

def api_paradas():

    ventana = int(request.args.get("ventana", 480))
    linea = request.args.get("linea", "L4")
    page = request.args.get("page", type=int)
    per_page = request.args.get("per_page", type=int)
    paginate = request.args.get("paginate") == "1"
    rows = get_paradas_recientes(ventana, linea)
    if page is not None or per_page is not None or paginate:
        items, meta = paginar_lista(rows, page=page or 1, per_page=per_page or 50)
        resp = jsonify({"paradas": items, "items": items, "pagination": meta})
    else:
        items, meta = paginar_lista(rows, page=None, per_page=None)
        resp = jsonify(items)
    resp.headers["X-Total-Count"] = str(meta["total"])
    resp.headers["X-Page"] = str(meta["page"])
    resp.headers["X-Per-Page"] = str(meta["per_page"])
    return resp

@app.route("/api/paradas/comentar", methods=["POST"])

def api_comentar_parada():

    """Documenta o edita los motivos y observaciones de una parada."""

    data = request.get_json() or {}

    parada_id = data.get("parada_id")

    causa = data.get("causa", "Sin especificar").strip()

    tipo_parada = data.get("tipo_parada", "Operativa").strip()

    operador = data.get("operador", "Operador Línea 4").strip()

    comentarios = data.get("comentarios", "").strip()

    inicio = data.get("inicio")

    fin = data.get("fin")

    if not parada_id:

        return jsonify({"success": False, "error": "ID de parada requerido"}), 400

    justificar_parada(

        parada_id=parada_id,

        causa=causa,

        tipo_parada=tipo_parada,

        operador=operador,

        comentarios=comentarios,

        inicio=inicio,

        fin=fin

    )

    return jsonify({

        "success": True,

        "message": f"Parada #{parada_id} documentada y justificada exitosamente"

    })

@app.route("/api/paradas/manual", methods=["POST"])

def api_parada_manual():

    """Permite registrar una parada manualmente si el operador lo requiere."""

    data = request.get_json() or {}

    inicio = data.get("inicio") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    fin = data.get("fin")

    causa = data.get("causa", "Parada manual").strip()

    tipo_parada = data.get("tipo_parada", "Operativa").strip()

    operador = data.get("operador", "Operador Línea 4").strip()

    comentarios = data.get("comentarios", "").strip()

    linea = normalizar_linea(data.get("linea") or "L4")
    dur_min_raw = data.get("duracion_min")
    dur_s = None
    try:
        if dur_min_raw not in (None, ""):
            val_m = float(dur_min_raw)
            if val_m > 0:
                dur_s = val_m * 60.0
    except (TypeError, ValueError):
        dur_s = None

    p_id = registrar_parada(

        inicio=inicio,

        fin=fin,

        causa=causa,

        linea=linea,

        turno=turno_actual(),

        duracion_s=dur_s,

        tipo_parada=tipo_parada,

        comentarios=comentarios,

        operador=operador

    )

    _KPI_CACHE.clear()

    return jsonify({"success": True, "parada_id": p_id})

@app.route("/api/simulador/sembrar", methods=["POST"])

def api_simulador_sembrar():

    """Genera datos históricos realistas de las últimas horas para pruebas inmediatas."""

    count = sembrar_datos_prueba_completos("L4")

    return jsonify({

        "success": True,

        "message": f"Se generaron {count} inspecciones y 4 paradas con horas y comentarios para pruebas.",

        "count": count

    })

@app.route("/api/simulador/toggle", methods=["POST"])

def api_simulador_toggle():

    """Enciende o apaga la generación continua de paquetes en tiempo real."""

    global _sim_activo

    _sim_activo = not _sim_activo

    if _sim_activo:
        # Modo Demostración / Simulación Activo:
        # 1. Asegurar estado ACTIVA en todas las líneas para simulación
        for lin in ["L1", "L2", "L3", "L4"]:
            set_override_estado_linea(lin, "ACTIVA", "Modo Simulacion")

        # 2. Sembrar historial vivo de inspecciones y paradas para Línea 4
        sembrar_datos_prueba_completos("L4")

        # 3. Sembrar cortes demostrativos con tickets oficiales para Líneas 1, 2, 3 y 4
        resembrar_cortes_minalba(forzar_todo=True)

        # 4. Iniciar el hilo continuo de generación de paquetes (24 u/min) y tickets
        start_continuous_sim()
    else:
        # Modo Produccion Real Activo:
        # Limpiar datos sinteticos para dejar la base de datos en 0 lista para produccion real de planta
        for lin in ["L1", "L2", "L3", "L4"]:
            set_override_estado_linea(lin, "AUTO")

        limpiar_datos_para_produccion_real(linea=None, limpiar_cortes=True, limpiar_inspecciones=True, limpiar_paradas=True)

    return jsonify({

        "success": True,

        "simulador_activo": _sim_activo,

        "estado": "ACTIVO (Demostración en vivo a ~24 u/min)" if _sim_activo else "PRODUCCIÓN REAL (Esperando planta)"

    })

@app.route("/api/lotes", methods=["GET"])

def api_lotes():

    return jsonify({

        "activo": get_lote_activo(),

        "historial": get_historial_lotes(limit=10)

    })

@app.route("/api/lotes/cambiar", methods=["POST"])

def api_cambiar_lote():

    data = request.get_json() or {}

    codigo = data.get("codigo", "").strip()

    producto = data.get("producto", "").strip()

    meta = int(data.get("meta_programada", 2880))

    vel = float(data.get("velocidad_nominal", 25.0))

    modelo_ia = data.get("modelo_ia", "Sparkling").strip()

    if not codigo or not producto:

        return jsonify({"success": False, "error": "Código y Producto requeridos"}), 400

    new_id = cambiar_lote(codigo, producto, meta, vel, modelo_ia)

    return jsonify({

        "success": True,

        "message": f"Lote {codigo} activado con éxito",

        "lote_id": new_id

    })

@app.route("/api/exportar/csv")

def api_exportar_csv():

    """Exporta reporte completo de inspecciones y bitácora de paradas con horas y causas."""

    ventana = int(request.args.get("ventana", 480))

    linea = request.args.get("linea", "L4")

    conn = get_connection()

    # 1. Paradas con detalles

    cur_p = conn.execute("""

        SELECT id, inicio, fin, duracion_s, causa, tipo_parada, justificada, operador, comentarios

        FROM paradas

        WHERE linea=? AND inicio >= datetime('now',? || ' minutes','localtime')

        ORDER BY id DESC

    """, (linea, f"-{ventana}"))

    output = io.StringIO()

    writer = csv.writer(output)

    writer.writerow(["=== BITACORA DE PARADAS DE LINEA ==="])

    writer.writerow(["ID", "Hora_Parada", "Hora_Reanudacion", "Duracion_Seg", "Causa_Motivo", "Tipo_TPM", "Operador", "Comentarios"])

    for p in cur_p.fetchall():

        writer.writerow([

            p["id"], p["inicio"], p["fin"] or "En Curso", p["duracion_s"] or "",

            csv_safe_cell(p["causa"]), csv_safe_cell(p["tipo_parada"]), csv_safe_cell(p["operador"] or ""), csv_safe_cell(p["comentarios"] or "")

        ])

    writer.writerow([])

    writer.writerow(["=== REGISTRO DE INSPECCIONES OPTICAS ==="])

    writer.writerow(["ID", "Fecha_Hora", "Resultado", "Causa_NOK", "Turno", "Codigo_SKU", "Producto"])

    cur_i = conn.execute("""

        SELECT i.id, i.timestamp, i.resultado, i.causa_nok, i.turno, l.codigo AS sku, l.producto

        FROM inspecciones i

        LEFT JOIN lotes l ON l.id = i.lote_id

        WHERE i.linea=? AND i.timestamp >= datetime('now',? || ' minutes','localtime')

        ORDER BY i.id DESC

    """, (linea, f"-{ventana}"))

    for r in cur_i.fetchall():

        writer.writerow([r["id"], r["timestamp"], csv_safe_cell(r["resultado"]), csv_safe_cell(r["causa_nok"] or ""), csv_safe_cell(r["turno"] or ""), csv_safe_cell(r["sku"] or ""), csv_safe_cell(r["producto"] or "")])

    conn.close()

    filename = f"reporte_L4_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"

    return Response(

        output.getvalue(),

        mimetype="text/csv",

        headers={"Content-Disposition": f"attachment;filename={filename}"}

    )

@app.route("/api/manual/kpis")

def api_manual_kpis():

    linea = request.args.get("linea", "L1")

    turno = request.args.get("turno")

    fecha = request.args.get("fecha")

    cache_key = ("manual_kpis", linea, turno or "", fecha or "", bool(_sim_activo))
    cached = _kpi_cache_get(cache_key, ttl_s=2.5)
    if cached is not None:
        return Response(cached, mimetype="application/json")

    resp = get_kpis_linea_manual(linea, turno_filtro=turno, fecha_str=fecha)

    resp["simulador_activo"] = _sim_activo

    out = jsonify(resp)
    _kpi_cache_set(cache_key, out.get_data())
    return out

@app.route("/api/manual/linea_base")

def api_manual_linea_base():

    linea = request.args.get("linea", "L1")

    sku = request.args.get("sku")

    producto = request.args.get("producto")

    return jsonify({

        "linea": normalizar_linea(linea),

        "linea_base": get_linea_base(linea=linea, sku=sku, producto=producto),

        "todas": LINEAS_BASE_OFICIALES

    })

@app.route("/api/manual/cortes")

def api_manual_cortes():

    linea = request.args.get("linea", "L1")
    page = request.args.get("page", type=int)
    per_page = request.args.get("per_page", type=int)
    limit = int(request.args.get("limit", 200 if (page or per_page) else 50))
    rows = get_cortes_linea(linea, limit=limit)
    items, meta = paginar_lista(rows, page=page, per_page=per_page)
    resp = jsonify({
        "linea": normalizar_linea(linea),
        "cortes": items,
        "pagination": meta,
    })
    resp.headers["X-Total-Count"] = str(meta["total"])
    resp.headers["X-Page"] = str(meta["page"])
    resp.headers["X-Per-Page"] = str(meta["per_page"])
    return resp

@app.route("/api/manual/corte", methods=["POST"])

def api_manual_corte_guardar():

    data = request.get_json() or {}

    linea = data.get("linea", "L1")

    # Admite hora y fecha manual del operador o timestamp completo

    fecha_in = data.get("fecha")

    hora_in = data.get("hora")

    ts = data.get("timestamp")

    if fecha_in and hora_in:

        h = hora_in.strip()

        if len(h) == 5:

            h += ":00"

        ts = f"{fecha_in.strip()} {h}"

    elif ts:

        ts = ts.strip()

        if len(ts) == 16:

            ts += ":00"

    else:

        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    turno = data.get("turno") or turno_actual()

    lote = data.get("lote", "").strip()

    producto = data.get("producto", "").strip()

    meta_paletas = float(data.get("meta_paletas", 24.0))

    paletas_corte = float(data.get("paletas_corte", 0.0))

    ticket_inicio = data.get("ticket_inicio")

    ticket_fin = data.get("ticket_fin")

    ticket_inicio_2 = data.get("ticket_inicio_2")

    ticket_fin_2 = data.get("ticket_fin_2")

    # Si no se envió ticket_inicio pero sí ticket_fin, tomar automáticamente (último ticket + 1) o el ticket de arranque
    if ticket_inicio in (None, "") and ticket_fin not in (None, ""):
        try:
            from db import get_connection, get_registro_arranque
            lin_base = normalizar_linea(linea)
            fecha_base = (fecha_in or ts[:10]).strip()[:10]
            t_cod_base = "T2" if "T2" in str(turno).upper() else "T1"
            conn_b = get_connection()
            if lin_base == "L4" and producto:
                row_ult = conn_b.execute(
                    """
                    SELECT COALESCE(ticket_fin_2, ticket_inicio_2, ticket_fin, ticket_pico, ticket_inicio) AS ult_tkt
                    FROM cortes_produccion
                    WHERE linea=? AND turno=? AND DATE(timestamp)=DATE(?)
                      AND UPPER(TRIM(producto)) = UPPER(TRIM(?))
                      AND (ticket_fin_2 IS NOT NULL OR ticket_inicio_2 IS NOT NULL OR ticket_fin IS NOT NULL OR ticket_pico IS NOT NULL OR ticket_inicio IS NOT NULL)
                    ORDER BY timestamp DESC, id DESC
                    LIMIT 1
                    """,
                    (lin_base, turno, fecha_base, producto),
                ).fetchone()
            else:
                row_ult = conn_b.execute(
                    """
                    SELECT COALESCE(ticket_fin_2, ticket_inicio_2, ticket_fin, ticket_pico, ticket_inicio) AS ult_tkt
                    FROM cortes_produccion
                    WHERE linea=? AND turno=? AND DATE(timestamp)=DATE(?)
                      AND (ticket_fin_2 IS NOT NULL OR ticket_inicio_2 IS NOT NULL OR ticket_fin IS NOT NULL OR ticket_pico IS NOT NULL OR ticket_inicio IS NOT NULL)
                    ORDER BY timestamp DESC, id DESC
                    LIMIT 1
                    """,
                    (lin_base, turno, fecha_base),
                ).fetchone()
            conn_b.close()
            if row_ult and row_ult["ult_tkt"] is not None:
                ticket_inicio = int(row_ult["ult_tkt"]) + 1
            else:
                arr_b = get_registro_arranque(lin_base, turno_code=t_cod_base, fecha_str=fecha_base)
                if arr_b and arr_b.get("ticket_arranque") is not None:
                    ticket_inicio = arr_b.get("ticket_arranque")
        except Exception:
            pass

    try:

        calc_t, t_ini, t_fin, t_ini_2, t_fin_2 = calcular_paletas_por_rangos_tickets(
            ticket_inicio, ticket_fin, ticket_inicio_2, ticket_fin_2
        )

        if calc_t is not None and paletas_corte <= 0:

            paletas_corte = calc_t

    except Exception:

        t_ini = None
        t_ini_2 = None
        t_fin_2 = None

    lin_norm = normalizar_linea(linea)

    def_cajas = METADATOS_LINEAS.get(lin_norm, {}).get("cajas_por_paleta", 72)

    cajas_x_paleta = int(data.get("cajas_por_paleta") or def_cajas)

    cajas_mermas = int(data.get("cajas_mermas", 0))

    min_oper = float(data.get("minutos_operativos", 60.0))

    min_parada = float(data.get("minutos_parada", 0.0))

    causa_parada = data.get("causa_parada")

    operador = data.get("operador", "Operador Polar").strip()

    observaciones = data.get("observaciones", "").strip()

    cajas_pico = int(data.get("cajas_pico", 0) or 0)

    lpos = data.get("lpos") or []

    if not lote or not producto:

        return jsonify({"success": False, "error": "Lote y Producto son obligatorios"}), 400

    # Validar que los tickets no hayan sido registrados previamente en otro corte de la misma línea, fecha y formato/presentación
    ok_tkt, err_tkt = validar_tickets_no_duplicados(
        linea=linea,
        fecha_str=(fecha_in or ts[:10]),
        ticket_inicio=ticket_inicio,
        ticket_fin=ticket_fin,
        ticket_inicio_2=ticket_inicio_2,
        ticket_fin_2=ticket_fin_2,
        ticket_pico=data.get("ticket_pico"),
        producto=producto,
        cajas_por_paleta=cajas_x_paleta,
    )
    if not ok_tkt:
        return jsonify({"success": False, "duplicado": False, "error": err_tkt}), 409

    hora_arranque = data.get("hora_arranque")
    prev_arr = None
    if hora_arranque:
        try:
            from db import get_registro_arranque
            fecha_arr = (fecha_in or ts[:10]).strip()[:10]
            t_cod_arr = "T2" if "T2" in str(turno).upper() else "T1"
            prev_arr = get_registro_arranque(linea, turno_code=t_cod_arr, fecha_str=fecha_arr)
        except Exception:
            prev_arr = None

    new_id = registrar_corte(

        linea=linea,

        timestamp=ts,

        turno=turno,

        lote=lote,

        producto=producto,

        meta_paletas=meta_paletas,

        paletas_corte=paletas_corte,

        ticket_inicio=ticket_inicio,

        ticket_fin=ticket_fin,

        ticket_inicio_2=ticket_inicio_2,

        ticket_fin_2=ticket_fin_2,

        cajas_por_paleta=cajas_x_paleta,

        cajas_mermas=cajas_mermas,

        minutos_operativos=min_oper,

        minutos_parada=min_parada,

        causa_parada=causa_parada,

        operador=operador,

        observaciones=observaciones,

        lpos=lpos,

        cajas_pico=cajas_pico,

        ticket_pico=data.get("ticket_pico")

    )

    if hora_arranque:
        try:
            from db import set_registro_arranque
            fecha_arr = (fecha_in or ts[:10]).strip()[:10]
            t_cod_arr = "T2" if "T2" in str(turno).upper() else "T1"
            t_arr_prev = prev_arr.get("ticket_arranque") if prev_arr else None
            t_arr_arg = t_arr_prev if t_arr_prev is not None else t_ini
            set_registro_arranque(
                linea,
                hora_arranque,
                operador,
                turno_code=t_cod_arr,
                fecha_str=fecha_arr,
                ticket_arranque=t_arr_arg,
            )
        except Exception:
            pass
    paletas_int = int(round(paletas_corte))
    pico_msg = f" (+{cajas_pico} cajas pico)" if cajas_pico > 0 else ""
    _KPI_CACHE.clear()

    return jsonify({

        "success": True,

        "message": f"Corte #{new_id} de {paletas_int} paletas{pico_msg} registrado exitosamente para {linea}",

        "corte_id": new_id,

        "kpis": get_kpis_linea_manual(linea)

    })

@app.route("/api/manual/corte/<int:corte_id>", methods=["GET", "PUT", "DELETE"])
def api_manual_corte_gestion(corte_id):
    if request.method == "GET":
        corte = get_corte_por_id(corte_id)
        if not corte:
            return jsonify({"success": False, "error": f"Corte #{corte_id} no encontrado"}), 404
        return jsonify({"success": True, "corte": corte})

    if request.method == "PUT":
        data = request.get_json(silent=True) or {}
        corte_prev = get_corte_por_id(corte_id)
        if not corte_prev:
            return jsonify({"success": False, "error": f"Corte #{corte_id} no encontrado"}), 404
        ok_tkt, err_tkt = validar_tickets_no_duplicados(
            linea=data.get("linea") or corte_prev.get("linea"),
            fecha_str=(data.get("timestamp") or corte_prev.get("timestamp") or "")[:10],
            ticket_inicio=data.get("ticket_inicio") if "ticket_inicio" in data else corte_prev.get("ticket_inicio"),
            ticket_fin=data.get("ticket_fin") if "ticket_fin" in data else corte_prev.get("ticket_fin"),
            ticket_inicio_2=data.get("ticket_inicio_2") if "ticket_inicio_2" in data else corte_prev.get("ticket_inicio_2"),
            ticket_fin_2=data.get("ticket_fin_2") if "ticket_fin_2" in data else corte_prev.get("ticket_fin_2"),
            ticket_pico=data.get("ticket_pico") if "ticket_pico" in data else corte_prev.get("ticket_pico"),
            excluir_corte_id=corte_id,
            producto=data.get("producto") if "producto" in data else corte_prev.get("producto"),
            cajas_por_paleta=data.get("cajas_por_paleta") if "cajas_por_paleta" in data else corte_prev.get("cajas_por_paleta"),
        )
        if not ok_tkt:
            return jsonify({"success": False, "error": err_tkt}), 409
        actualizado = editar_corte(corte_id, **data)
        if not actualizado:
            return jsonify({"success": False, "error": f"Corte #{corte_id} no encontrado"}), 404
        _KPI_CACHE.clear()
        return jsonify({
            "success": True,
            "message": f"Corte #{corte_id} actualizado exitosamente",
            "corte": actualizado,
            "kpis": get_kpis_linea_manual(actualizado["linea"]),
        })

    eliminar_corte(corte_id)
    _KPI_CACHE.clear()
    return jsonify({"success": True, "message": f"Corte #{corte_id} eliminado"})

@app.route("/api/manual/exportar/csv")

def api_manual_exportar_csv():

    linea = request.args.get("linea", "L1")

    cortes = get_cortes_linea(linea, limit=300)

    output = io.StringIO()

    writer = csv.writer(output)

    writer.writerow([f"=== CORTE DE PRODUCCION Y CONCILIACION DE PALETAS - LINEA {linea} ==="])

    writer.writerow([f"Generado el: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"])

    writer.writerow([])

    writer.writerow([

        "ID", "Fecha_Hora", "Turno", "Lote", "Producto", "Meta_Paletas",

        "Paletas_Corte", "Paletas_Acumuladas", "Ticket_Inicio", "Ticket_Fin", "Ticket_Inicio_2", "Ticket_Fin_2", "Cajas_x_Paleta", "Cajas_Conformes",

        "Cajas_Mermas", "Min_Operativos", "Min_Parada", "Causa_Parada", "Operador", "Observaciones"

    ])

    for c in reversed(cortes):

        writer.writerow([

            c["id"], c["timestamp"], csv_safe_cell(c["turno"]), csv_safe_cell(c["lote"]), csv_safe_cell(c["producto"]),

            int(round(float(c["meta_paletas"] or 0))),

            int(round(float(c["paletas_corte"] or 0))),

            int(round(float(c["paletas_acumuladas"] or 0))),

            c.get("ticket_inicio") if c.get("ticket_inicio") is not None else "",

            c.get("ticket_fin") if c.get("ticket_fin") is not None else "",

            c.get("ticket_inicio_2") if c.get("ticket_inicio_2") is not None else "",

            c.get("ticket_fin_2") if c.get("ticket_fin_2") is not None else "",

            c["cajas_por_paleta"], c["cajas_conformes"], c["cajas_mermas"],

            c["minutos_operativos"], c["minutos_parada"], csv_safe_cell(c["causa_parada"] or ""),

            csv_safe_cell(c["operador"]), csv_safe_cell(c["observaciones"] or "")

        ])

    filename = f"cortes_{linea}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"

    return Response(

        output.getvalue(),

        mimetype="text/csv",

        headers={"Content-Disposition": f"attachment;filename={filename}"}

    )

@app.route("/api/plan-semanal")

def api_plan_semanal():

    """Retorna la matriz oficial completa del Plan Semanal de Producción y metas por turno."""

    fecha = request.args.get("fecha") or datetime.now().strftime("%Y-%m-%d")

    plan = get_plan_semanal(fecha_str=fecha)

    metas_hoy = {

        lin: get_meta_programada_dia_turno(lin, fecha)

        for lin in ["L1", "L2", "L3", "L4"]

    }

    return jsonify({

        "success": True,

        "plan_semanal": plan,

        "metas_fecha_activa": metas_hoy,

        "fecha_consulta": fecha

    })

@app.route("/api/plan-semanal/guardar", methods=["POST"])
def api_guardar_plan_semanal():
    """Actualiza el plan semanal directamente en la base de datos SQLite (data/produccion.db)."""
    try:
        from db import guardar_plan_semanal_db
        nuevo_plan = request.get_json(force=True)
        if not nuevo_plan or "lineas" not in nuevo_plan:
            return jsonify({"success": False, "error": "Estructura de plan inválida"}), 400
        plan_actualizado = guardar_plan_semanal_db(nuevo_plan)
        _KPI_CACHE.clear()
        fecha = request.args.get("fecha") or datetime.now().strftime("%Y-%m-%d")
        metas_hoy = {
            lin: get_meta_programada_dia_turno(lin, fecha)
            for lin in ["L1", "L2", "L3", "L4"]
        }
        return jsonify({
            "success": True,
            "message": "Plan semanal guardado directamente en la base de datos SQLite (data/produccion.db)",
            "plan_semanal": plan_actualizado,
            "metas_fecha_activa": metas_hoy
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/api/plan-semanal/importar", methods=["POST"])
def api_importar_plan_semanal():
    """
    Importa y extrae automáticamente el Plan Semanal de Producción desde:
    - Una imagen (.png, .jpg, .jpeg, .webp) vía OCR inteligente sin datos hardcodeados
    - Un archivo Excel (.xlsx) o CSV (.csv)
    Actualiza directamente las tablas plan_semanal_meta y plan_semanal_detalle en SQLite.
    """
    try:
        import base64
        import db as db_mod
        from plan_powerbi_service import parsear_plan_desde_imagen, parsear_plan_desde_excel_o_csv

        file_bytes = None
        filename = ""

        if "archivo" in request.files and request.files["archivo"]:
            f_obj = request.files["archivo"]
            filename = os.path.basename(f_obj.filename or "plan_subido.png")
            file_bytes = f_obj.read()
        elif "file" in request.files and request.files["file"]:
            f_obj = request.files["file"]
            filename = os.path.basename(f_obj.filename or "plan_subido.png")
            file_bytes = f_obj.read()
        else:
            payload = request.get_json(silent=True) or {}
            b64_str = payload.get("file_base64") or payload.get("image_base64") or ""
            filename = os.path.basename(str(payload.get("filename") or "captura_plan.png"))
            if b64_str:
                if len(b64_str) > 20 * 1024 * 1024:
                    return jsonify({"success": False, "error": "Archivo base64 demasiado grande (máx. 15 MB)."}), 413
                if "," in b64_str:
                    b64_str = b64_str.split(",", 1)[1]
                file_bytes = base64.b64decode(b64_str, validate=True)

        if not file_bytes:
            return jsonify({"success": False, "error": "No se recibió ningún archivo o imagen para procesar."}), 400
        if len(file_bytes) > 15 * 1024 * 1024:
            return jsonify({"success": False, "error": "El archivo supera el tamaño máximo permitido (15 MB)."}), 413

        ext = os.path.splitext(filename.lower())[1]
        exts_excel = {".xlsx", ".csv"}
        ok_archivo, err_archivo = validar_archivo_importacion(filename, file_bytes)
        if not ok_archivo:
            return jsonify({"success": False, "error": err_archivo}), 400

        if ext in exts_excel:
            plan_actualizado = parsear_plan_desde_excel_o_csv(file_bytes, filename, db_mod)
            origen_msg = f"Excel/CSV ({filename})"
        else:
            plan_actualizado = parsear_plan_desde_imagen(file_bytes, filename, db_mod)
            origen_msg = f"Imagen OCR ({filename})"

        _KPI_CACHE.clear()

        fecha = request.args.get("fecha") or datetime.now().strftime("%Y-%m-%d")
        metas_hoy = {
            lin: get_meta_programada_dia_turno(lin, fecha)
            for lin in ["L1", "L2", "L3", "L4"]
        }
        tot_sem = plan_actualizado.get("total_semana") or (plan_actualizado.get("totales_diarios_planta") or {}).get("total", 0)
        pdn_sem = plan_actualizado.get("pdn_semana") or tot_sem

        return jsonify({
            "success": True,
            "message": f"Plan Semanal {plan_actualizado.get('semana')} extraído desde {origen_msg} y actualizado en SQLite ({tot_sem:,} cajas · PDN {pdn_sem:,} cajas).",
            "resumen_importacion": {
                "semana": plan_actualizado.get("semana"),
                "fuente": origen_msg,
                "total_semana": tot_sem,
                "pdn_semana": pdn_sem
            },
            "plan_semanal": plan_actualizado,
            "metas_fecha_activa": metas_hoy
        })
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception:
        return jsonify({"success": False, "error": "Error interno procesando el archivo del plan semanal."}), 500

@app.route("/api/powerbi/excel")
def api_powerbi_excel():
    """
    Descarga el libro Excel (.xlsx) multi-hoja estructurado para Power BI Desktop y Gerencia Minalba.
    Incluye Programa_Semanal_Minalba, Fact_Plan_Semanal, KPIs_Ejecutivos_Lineas,
    Fact_Cortes_Produccion, Fact_Paradas_Bitacora, Fact_Inspecciones_Calidad y Dim_Catalogo_SKUs.
    """
    try:
        import db as db_mod
        from plan_powerbi_service import generar_workbook_powerbi_excel
        fecha = request.args.get("fecha") or datetime.now().strftime("%Y-%m-%d")
        linea = request.args.get("linea")
        wb_bytes = generar_workbook_powerbi_excel(db_mod, fecha_str=fecha, linea_id=linea)
        fname = f"Reporte_Produccion_Minalba_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
        return Response(
            wb_bytes,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment;filename={fname}"}
        )
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/api/plan-semanal/linea/<string:linea_id>")

def api_plan_linea(linea_id):

    """Retorna el desglose del plan semanal y meta de turno para una línea específica."""

    lin = normalizar_linea(linea_id)

    fecha = request.args.get("fecha") or datetime.now().strftime("%Y-%m-%d")

    meta_info = get_meta_programada_dia_turno(lin, fecha)

    return jsonify({

        "success": True,

        "linea": lin,

        "meta_turno": meta_info,

        "metadatos": METADATOS_LINEAS.get(lin, {})

    })

@app.route("/api/manual/resembrar", methods=["POST"])

def api_manual_resembrar():

    """Restaura los cortes oficiales Minalba para Líneas 1, 2 y 3 (solo pruebas)."""

    resembrar_cortes_minalba(forzar_todo=True)

    return jsonify({

        "success": True,

        "message": "Cortes oficiales Minalba resembrados exitosamente para Líneas 1, 2 y 3."

    })

@app.route("/api/sistema/limpiar-todo", methods=["POST"])

def api_sistema_limpiar_todo():

    """Vacía todos los datos de prueba y deja la BD en 0 para iniciar producción real."""

    global _sim_activo

    _sim_activo = False

    limpiar_datos_para_produccion_real(linea=None, limpiar_cortes=True, limpiar_inspecciones=True, limpiar_paradas=True)

    return jsonify({

        "success": True,

        "message": "Sistema restablecido para Producción Real. Todos los datos de prueba fueron eliminados.",

        "modo": "PRODUCCION_REAL",

        "simulador_activo": False

    })

@app.route("/api/sistema/limpiar-linea/<string:linea_id>", methods=["POST"])

def api_sistema_limpiar_linea(linea_id):

    """Limpia los datos de una línea específica para reiniciar su turno real."""

    lin = normalizar_linea(linea_id)

    limpiar_datos_para_produccion_real(linea=lin, limpiar_cortes=True, limpiar_inspecciones=True, limpiar_paradas=True)

    return jsonify({

        "success": True,

        "message": f"Datos de Línea {lin} reiniciados para turno real.",

        "linea": lin

    })

@app.route("/api/sistema/modo")

def api_sistema_modo():

    return jsonify({

        "modo": "PRODUCCION_REAL" if not _sim_activo else "SIMULACION",

        "simulador_activo": _sim_activo,

        "descripcion": "Operación con datos reales de cámara Baumer y cortes de talonario" if not _sim_activo else "Modo pruebas con generación sintética activa"

    })

# ══════════════════════════════════════════════════════════════════════════════

# MÓDULO ENVOLVEDORA (CORTE RÁPIDO POR TICKETS EN PLANTA)

# ══════════════════════════════════════════════════════════════════════════════

@app.route("/envolvedora")

def vista_envolvedora():

    """Interfaz táctil móvil y envolvedora para operadores de envolvedoras."""

    linea = request.args.get("linea", "L4")

    u_sess = session.get("user") or {}
    es_solo_env = str(u_sess.get("rol") or "").strip().lower() in ("operador", "envolvedora")
    return render_template("envolvedora.html", linea_activa=normalizar_linea(linea), user=u_sess, es_solo_envolvedora=es_solo_env)

@app.route("/api/skus")

def api_skus():

    """Retorna el catálogo oficial de 11 SKUs de Planta Minalba (RP06)."""

    linea = request.args.get("linea")

    return jsonify({
        "success": True,
        "planta": "RP06 - San Pedro",
        "total_skus": len(CATALOGO_SKUS_MINALBA),
        "skus": get_catalogo_skus(linea),
        "lineas_config": get_config_lineas_frontend()
    })

@app.route("/api/envolvedora/estado")
def api_envolvedora_estado():
    """Retorna el estado de tickets, turno y acumulados para las envolvedoras de paletas."""
    linea = request.args.get("linea")
    sku = request.args.get("sku")
    turno = request.args.get("turno")
    fecha = request.args.get("fecha")
    estado = get_estado_envolvedora(linea, sku=sku, turno_filtro=turno, fecha_str=fecha)
    return jsonify({
        "success": True,
        "data": estado
    })

@app.route("/api/envolvedora/ticket", methods=["POST"])
def api_envolvedora_registrar_ticket():
    """
    Registra un ticket (o rango de tickets) en la envolvedora con estampado automático de hora,
    cálculo de paletas y cajas, soporte de pico de cierre e impacto inmediato en el Dashboard general.
    """
    data = request.get_json() or {}
    linea = data.get("linea", "L4")
    ticket_inicio = data.get("ticket_inicio") or data.get("ticket")
    ticket_fin = data.get("ticket_fin")
    ticket_inicio_2 = data.get("ticket_inicio_2")
    ticket_fin_2 = data.get("ticket_fin_2")
    sku = data.get("sku")
    producto = data.get("producto")
    operador = data.get("operador", "Operador Envolvedora").strip()
    observaciones = data.get("observaciones", "").strip()
    lote = data.get("lote")
    turno = data.get("turno")
    ignorar_cierre = bool(data.get("ignorar_cierre", False))
    permitir_duplicado = bool(data.get("permitir_duplicado") or data.get("nuevo_talonario"))
    cajas_pico = data.get("cajas_pico", 0)
    ticket_pico = data.get("ticket_pico")
    qr_codigo = data.get("qr_codigo")

    if not ticket_inicio and not ticket_fin:
        return jsonify({"success": False, "error": "Debe suministrar al menos un número de ticket de la paleta."}), 400

    try:
        resultado = registrar_ticket_envolvedora(
            linea=linea,
            ticket_inicio=ticket_inicio,
            ticket_fin=ticket_fin,
            ticket_inicio_2=ticket_inicio_2,
            ticket_fin_2=ticket_fin_2,
            sku=sku,
            producto=producto,
            operador=operador,
            observaciones=observaciones,
            lote=lote,
            turno=turno,
            ignorar_cierre_2230=ignorar_cierre,
            cajas_pico=cajas_pico,
            ticket_pico=ticket_pico,
            qr_codigo=qr_codigo,
            validar_duplicado=not permitir_duplicado
        )
        _KPI_CACHE.clear()
        return jsonify(resultado)
    except Exception as e:
        err_msg = str(e)
        return jsonify({
            "success": False,
            "error": err_msg,
            "is_duplicate": ("ya fue registrado previamente" in err_msg)
        }), 400


@app.route("/api/envolvedora/scan", methods=["POST"])
def api_envolvedora_scan():
    """
    Endpoint para procesar lecturas de códigos QR (cámara móvil con jsQR o escáner físico USB/Bluetooth).
    Soporta formato payload compacto Polar: 'MINALBA|L4|1016691|101001|FIRMA', URLs directas o número serial.
    Modos:
      - 'single': Paleta única por escaneo (1 ticket = 1 paleta instantánea).
      - 'range': Escaneo de ticket inicial y final.
    """
    data = request.get_json() or {}
    raw_qr = (data.get("qr_text") or data.get("qr") or data.get("codigo") or "").strip()
    linea = data.get("linea")
    sku = data.get("sku")
    cajas_pico = data.get("cajas_pico", 0)
    operador = (data.get("operador") or "Operador Escáner QR").strip()
    observaciones = (data.get("observaciones") or "").strip()
    modo = data.get("modo", "single")
    ticket_inicio = data.get("ticket_inicio")
    ticket_fin = data.get("ticket_fin")
    ignorar_cierre = bool(data.get("ignorar_cierre", False))

    if not raw_qr and not ticket_inicio:
        return jsonify({"success": False, "error": "No se recibió código QR ni número de ticket."}), 400

    parsed = parsear_payload_qr(raw_qr) if raw_qr else {"valido": False}

    if parsed and parsed.get("valido"):
        ticket_num = parsed["ticket"]
        linea = linea or parsed.get("linea")
        sku = sku or parsed.get("sku")
        qr_codigo = raw_qr
    elif parsed and parsed.get("ticket") and parsed.get("firma"):
        # QR con firma que NO coincide: alterado, falsificado o de otro sistema -> se rechaza
        return jsonify({"success": False, "error": "Firma del QR inválida: el ticket fue alterado o no pertenece a este sistema."}), 400
    elif parsed and parsed.get("ticket"):
        ticket_num = parsed["ticket"]
        linea = linea or parsed.get("linea")
        sku = sku or parsed.get("sku")
        qr_codigo = raw_qr
    else:
        # Extraer dígitos para compatibilidad con lectores USB que envían solo el número de ticket
        if "http://" in raw_qr or "https://" in raw_qr or "/" in raw_qr:
            return jsonify({"success": False, "error": f"El código QR escaneado no pertenece a un ticket válido de Planta San Pedro: '{raw_qr}'"}), 400

        digits = "".join([c for c in raw_qr if c.isdigit()])
        if digits and len(digits) <= 12:
            ticket_num = int(digits)
            qr_codigo = raw_qr
        elif ticket_inicio:
            ticket_num = int(ticket_inicio)
            qr_codigo = None
        else:
            return jsonify({"success": False, "error": f"Formato de QR no reconocido: '{raw_qr}'"}), 400

    if modo == "single":
        t_ini = ticket_num
        t_fin = ticket_num
    else:
        t_ini = int(ticket_inicio) if ticket_inicio else ticket_num
        t_fin = int(ticket_fin) if ticket_fin else ticket_num

    try:
        resultado = registrar_ticket_envolvedora(
            linea=linea or "L4",
            ticket_inicio=t_ini,
            ticket_fin=t_fin,
            sku=sku,
            operador=operador,
            observaciones=observaciones,
            ignorar_cierre_2230=ignorar_cierre,
            cajas_pico=cajas_pico,
            qr_codigo=qr_codigo,
            validar_duplicado=not bool(ignorar_cierre or data.get("permitir_duplicado") or data.get("nuevo_talonario"))
        )
        return jsonify({
            "success": True,
            "parsed": parsed,
            "ticket": ticket_num,
            "resultado": resultado
        })
    except Exception as e:
        err_msg = str(e)
        return jsonify({
            "success": False,
            "error": err_msg,
            "is_duplicate": ("ya fue registrado previamente" in err_msg)
        }), 400


@app.route("/t/<linea>/<sku>/<ticket>/<firma>")
def redirigir_qr_ticket(linea, sku, ticket, firma):
    """
    Redirección ultracorta para códigos QR escaneados con cámara nativa de smartphones.
    Abre la interfaz de envolvedora precargando los datos del ticket con confirmación asistida.
    """
    lin = normalizar_linea(linea)
    return redirect(f"/envolvedora?linea={lin}&sku={sku}&ticket={ticket}&firma={firma}&auto=1")


@app.route("/tickets")
@app.route("/tickets/imprimir")
def vista_tickets_imprimir():
    """Vista de generación e impresión de talonarios oficiales de tickets con QR para Planta Minalba."""
    linea = request.args.get("linea", "L1")
    return render_template(
        "tickets_imprimir.html",
        linea_activa=normalizar_linea(linea),
        skus=get_catalogo_skus(),
        user=session.get("user")
    )


@app.route("/api/tickets/generar")
def api_tickets_generar():
    """
    Genera una serie de tickets correlativos con código QR dinámico integrado en formato SVG Data URI.
    Parámetros:
      - linea: L1, L2, L3, L4
      - sku: código del producto
      - desde: número de ticket inicial (ej. 101001)
      - cantidad: cantidad de tickets (por defecto 10, max 200)
    """
    try:
        linea = normalizar_linea(request.args.get("linea", "L4"))
        sku = request.args.get("sku", "1016691")
        try:
            desde = int(request.args.get("desde", 100001))
        except Exception:
            desde = 100001
        try:
            cantidad = min(200, max(1, int(request.args.get("cantidad", 10))))
        except Exception:
            cantidad = 10

        # Buscar SKU en catálogo oficial
        sku_data = None
        for s in CATALOGO_SKUS_MINALBA:
            if str(s.get("codigo")) == str(sku).strip() or str(s.get("sku")) == str(sku).strip():
                sku_data = s
                break

        if not sku_data:
            meta_lin = METADATOS_LINEAS.get(linea, {})
            sku_data = {
                "codigo": sku,
                "sku": sku,
                "descripcion": meta_lin.get("producto_default", f"PRODUCTO {linea}"),
                "cajas_por_paleta": meta_lin.get("cajas_por_paleta", 90),
                "linea": linea
            }

        host_base = request.host_url.rstrip("/")
        tickets = []
        for i in range(cantidad):
            num = desde + i
            qr_uri, payload, firma = generar_svg_qr_ticket(linea, sku_data["codigo"], num, host_base=host_base)
            direct_url = f"{host_base}/t/{linea}/{sku_data['codigo']}/{num}/{firma}"
            tickets.append({
                "numero": num,
                "numero_formateado": f"{num:06d}",
                "linea": linea,
                "linea_nombre": f"LINEA {linea.replace('L', '')}",
                "codigo": sku_data["codigo"],
                "descripcion": sku_data["descripcion"],
                "cajas_por_paleta": sku_data["cajas_por_paleta"],
                "qr_svg": qr_uri,
                "firma": firma,
                "payload": payload,
                "url": direct_url
            })

        return jsonify({
            "success": True,
            "linea": linea,
            "sku": sku_data["codigo"],
            "producto": sku_data["descripcion"],
            "cajas_por_paleta": sku_data["cajas_por_paleta"],
            "total": len(tickets),
            "tickets": tickets
        })
    except Exception as e:
        return jsonify({"success": False, "error": f"Error al generar lote de tickets: {str(e)}"}), 500


@app.route("/api/tickets/qr_imagen")
def api_ticket_qr_imagen():
    """Genera al vuelo el código QR SVG de un ticket individual."""
    try:
        linea = request.args.get("linea", "L4")
        sku = request.args.get("sku", "1016691")
        ticket = request.args.get("ticket", "100001")
        host_base = request.host_url.rstrip("/")
        svg_uri, _, _ = generar_svg_qr_ticket(linea, sku, ticket, host_base=host_base)
        if svg_uri.startswith("data:image/svg+xml"):
            import urllib.parse
            _, encoded = svg_uri.split(",", 1)
            svg_raw = urllib.parse.unquote(encoded)
            return Response(svg_raw, mimetype="image/svg+xml")
        return Response(svg_uri, mimetype="image/svg+xml")
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/tickets/talonarios", methods=["GET", "POST"])
def api_tickets_talonarios():
    """Permite listar o registrar talonarios oficiales de tickets con QR."""
    if request.method == "POST":
        data = request.get_json() or {}
        linea = data.get("linea", "L4")
        sku = data.get("sku")
        producto = data.get("producto")
        ticket_desde = data.get("ticket_desde")
        ticket_hasta = data.get("ticket_hasta")
        cajas_por_paleta = data.get("cajas_por_paleta")
        emitido_por = data.get("emitido_por", "Supervisor SIAT")
        observaciones = data.get("observaciones", "")
        if not sku or not ticket_desde or not ticket_hasta:
            return jsonify({"success": False, "error": "Faltan campos obligatorios: SKU, ticket inicial y final."}), 400
        try:
            tid = registrar_talonario_qr(
                linea=linea,
                sku=sku,
                producto=producto,
                ticket_desde=ticket_desde,
                ticket_hasta=ticket_hasta,
                cajas_por_paleta=cajas_por_paleta,
                emitido_por=emitido_por,
                observaciones=observaciones
            )
            return jsonify({"success": True, "id": tid, "message": "Talonario QR registrado exitosamente."})
        except Exception as e:
            return jsonify({"success": False, "error": str(e)}), 400
    else:
        linea = request.args.get("linea")
        page = request.args.get("page", type=int)
        per_page = request.args.get("per_page", type=int)
        talonarios = listar_talonarios_qr(linea, limit=200 if (page or per_page) else 50)
        items, meta = paginar_lista(talonarios, page=page, per_page=per_page)
        resp = jsonify({"success": True, "talonarios": items, "pagination": meta})
        resp.headers["X-Total-Count"] = str(meta["total"])
        resp.headers["X-Page"] = str(meta["page"])
        resp.headers["X-Per-Page"] = str(meta["per_page"])
        return resp

@app.route("/api/reporte/tiempos", methods=["GET", "POST"])
def api_reporte_tiempos():
    """Consulta o actualiza tiempos operativos, paradas, limpieza y ZP estilo hoja REPORTE."""
    if request.method == "POST":
        data = request.get_json() or {}
        fecha = data.get("fecha") or datetime.now().strftime("%Y-%m-%d")
        turno = data.get("turno") or "ACTUAL"
        u_act = (session.get("user") or {}).get("nombre") or data.get("actualizado_por") or "Supervisor"
        items = data.get("lineas")
        try:
            if isinstance(items, list):
                res = None
                for it in items:
                    res = guardar_reporte_tiempos_turno(
                        linea=it.get("linea"),
                        fecha_str=fecha,
                        turno_code=turno,
                        tiempo_operativo_min=it.get("tiempo_operativo_min"),
                        tiempo_paradas_min=it.get("tiempo_paradas_min"),
                        tiempo_limpieza_min=it.get("tiempo_limpieza_min", 0.0),
                        zp_cargado_min=it.get("zp_cargado_min", 0.0),
                        velocidad_nominal_cj_min=it.get("velocidad_nominal_cj_min"),
                        observaciones=it.get("observaciones", ""),
                        actualizado_por=u_act,
                    )
                _KPI_CACHE.clear()
                return jsonify(res or get_resumen_reporte_tiempos(fecha_str=fecha, turno_filtro=turno))
            res = guardar_reporte_tiempos_turno(
                linea=data.get("linea"),
                fecha_str=fecha,
                turno_code=turno,
                tiempo_operativo_min=data.get("tiempo_operativo_min"),
                tiempo_paradas_min=data.get("tiempo_paradas_min"),
                tiempo_limpieza_min=data.get("tiempo_limpieza_min", 0.0),
                zp_cargado_min=data.get("zp_cargado_min", 0.0),
                velocidad_nominal_cj_min=data.get("velocidad_nominal_cj_min"),
                observaciones=data.get("observaciones", ""),
                actualizado_por=u_act,
            )
            _KPI_CACHE.clear()
            return jsonify(res)
        except Exception as e:
            return jsonify({"success": False, "error": str(e)}), 400
    fecha = request.args.get("fecha") or datetime.now().strftime("%Y-%m-%d")
    turno = request.args.get("turno") or "ACTUAL"
    return jsonify(get_resumen_reporte_tiempos(fecha_str=fecha, turno_filtro=turno))


@app.route("/api/status")

def api_status():

    lote = get_lote_activo()

    return jsonify({

        "status": "online",

        "sistema": "Dashboard 4.0 · Empresas Polar · Planta Minalba",

        "modo": "PRODUCCION_REAL" if not _sim_activo else "SIMULACION",

        "linea": "L4",

        "version": "4.5.0",

        "simulador_activo": _sim_activo,

        "lote_actual": lote.get("codigo"),

        "producto": lote.get("producto"),

        "programa_semana": PROGRAMA_SEMANAL_PRODUCCION["semana"],

        "lineas_activas": ["L1", "L2", "L3", "L4"]

    })


@app.route("/api/inspecciones")
def api_inspecciones_paginadas():
    """Lista paginada de inspecciones ópticas."""
    linea = normalizar_linea(request.args.get("linea", "L4"))
    page = max(1, request.args.get("page", default=1, type=int))
    per_page = min(200, max(1, request.args.get("per_page", default=50, type=int)))
    offset = (page - 1) * per_page
    conn = get_connection()
    total = conn.execute("SELECT COUNT(*) FROM inspecciones WHERE linea=?", (linea,)).fetchone()[0]
    rows = [dict(r) for r in conn.execute(
        """SELECT i.id, i.timestamp, i.resultado, i.causa_nok, i.linea, i.turno, i.lote_id
           FROM inspecciones i
           WHERE i.linea=?
           ORDER BY i.id DESC LIMIT ? OFFSET ?""",
        (linea, per_page, offset),
    ).fetchall()]
    conn.close()
    pages = max(1, (total + per_page - 1) // per_page)
    resp = jsonify({
        "success": True,
        "linea": linea,
        "inspecciones": rows,
        "pagination": {"total": total, "page": page, "per_page": per_page, "pages": pages, "paginated": True},
    })
    resp.headers["X-Total-Count"] = str(total)
    resp.headers["X-Page"] = str(page)
    resp.headers["X-Per-Page"] = str(per_page)
    return resp


@app.route("/api/auditoria")
def api_auditoria_seguridad():
    """Bitácora paginada de eventos de seguridad (solo admin, gerencia o supervisor)."""
    evento = str(request.args.get("evento") or "").strip()
    page = max(1, request.args.get("page", default=1, type=int))
    per_page = min(200, max(1, request.args.get("per_page", default=50, type=int)))
    offset = (page - 1) * per_page
    conn = get_connection()
    total = conn.execute(
        "SELECT COUNT(*) FROM auditoria_seguridad WHERE (? = '' OR evento = ?)",
        (evento, evento),
    ).fetchone()[0]
    rows = [dict(r) for r in conn.execute(
        """SELECT id, timestamp, evento, usuario, rol, ip, ruta, metodo, detalle
           FROM auditoria_seguridad
           WHERE (? = '' OR evento = ?)
           ORDER BY id DESC LIMIT ? OFFSET ?""",
        (evento, evento, per_page, offset),
    ).fetchall()]
    conn.close()
    pages = max(1, (total + per_page - 1) // per_page)
    resp = jsonify({
        "success": True,
        "auditoria": rows,
        "pagination": {"total": total, "page": page, "per_page": per_page, "pages": pages, "paginated": True},
    })
    resp.headers["X-Total-Count"] = str(total)
    resp.headers["X-Page"] = str(page)
    resp.headers["X-Per-Page"] = str(per_page)
    return resp

def _verificar_seguridad_hardware_usb():
    r"""
    Verificación opcional de llave de despliegue en modo USB portable.
    En servidores corporativos / VM / Servicio de Windows (SERVER_MODE=1) se omite automáticamente.
    """
    if (
        os.environ.get("AGY_DEV_BYPASS") == "1"
        or os.environ.get("SERVER_MODE", "").strip().lower() in ("1", "true", "yes")
    ):
        return

    is_usb = False
    drive_letter = os.path.splitdrive(os.path.abspath(__file__))[0]
    try:
        import ctypes
        drive_type = ctypes.windll.kernel32.GetDriveTypeW(drive_letter + "\\")
        # DRIVE_REMOVABLE = 2
        is_usb = (drive_type == 2)
    except Exception:
        is_usb = False

    # Verificar llave de autenticidad en la raíz del USB o en la carpeta raíz
    key_root = os.path.join(drive_letter + "\\", ".minalba_usb_security.key")
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    key_local = os.path.join(project_root, ".minalba_usb_security.key")
    has_key = os.path.exists(key_root) or os.path.exists(key_local)

    if not has_key and not is_usb:
        print("\n" + "=" * 74)
        print("  [ACCESO RESTRINGIDO - SEGURIDAD INDUSTRIAL EMPRESAS POLAR]")
        print("  PLANTA MINALBA SAN PEDRO (RP06) · SISTEMA DE CONCILIACIÓN 4.0")
        print("=" * 74)
        print(f"  [ERROR]: Llave de seguridad no encontrada en ({drive_letter}).")
        print("  Para despliegue en servidor/VM corporativo configure SERVER_MODE=1.")
        print("=" * 74 + "\n")
        time.sleep(3)
        sys.exit(1)
    else:
        print(f"[SEGURIDAD MINALBA] Ejecución autorizada ({'USB' if is_usb else 'PC Local'}).")

def _evitar_suspension_windows():
    """
    Evita que Windows entre en suspension (Sleep / Standby) mientras el Dashboard
    esta activo, permitiendo que la pantalla se apague por ahorro de energia sin
    detener el servidor web, el poller de la camara Baumer ni la red Net Polar.
    """
    try:
        import ctypes
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        ES_AWAYMODE_REQUIRED = 0x00000040

        def _keepawake_loop():
            while True:
                try:
                    ctypes.windll.kernel32.SetThreadExecutionState(
                        ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED
                    )
                except Exception:
                    pass
                time.sleep(30)

        t = threading.Thread(target=_keepawake_loop, daemon=True, name="KeepAwakeThread")
        t.start()
        print("[ENERGIA] Prevencion de suspension de Windows activada (AwayMode y SystemRequired activos).")
    except Exception as _e_pwr:
        print(f"[ENERGIA WARN] No se pudo activar control de suspension: {_e_pwr}")

def _obtener_ips_red_local():
    """Detecta las IPs IPv4 activas de la PC para mostrarlas en consola sin depender de IPs fijas."""
    ips = []
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.3)
        try:
            s.connect(("192.168.208.1", 80))
            ip_lan = s.getsockname()[0]
            if ip_lan and not ip_lan.startswith("127."):
                ips.append(ip_lan)
        except Exception:
            pass
        finally:
            s.close()
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    return ips


# ══════════════════════════════════════════════════════════════════════════════
# MÓDULO SINÓPTICO SCADA (4 LÍNEAS DE ENVASADO + BANCO DE PRUEBAS PLC S7-300)
# ══════════════════════════════════════════════════════════════════════════════

from plc_client import banco_pruebas_plc, sinoptico_simulador


@app.route("/sinoptico")
def vista_sinoptico():
    """Vista General SCADA Sinóptico de las 4 Líneas de Envasado y Monitor PLC en Vivo."""
    return render_template("sinoptico.html", user=session.get("user"), linea_activa="ALL")


@app.route("/sinoptico/<linea_id>")
def vista_sinoptico_linea(linea_id):
    """Página dedicada SCADA por línea (L1..L4) o apartado Nivel de Agua & CIP."""
    lin = str(linea_id or "").strip().upper()
    if lin == "AGUA":
        lin = "CIP"
    if lin not in ("L1", "L2", "L3", "L4", "CIP"):
        return redirect("/sinoptico")
    return render_template("sinoptico.html", user=session.get("user"), linea_activa=lin)


@app.route("/api/sinoptico/estado", methods=["GET"])
def api_sinoptico_estado():
    """Retorna el estado en tiempo real de las 4 líneas (L1 alimentada en vivo por DB2 real si está conectado)."""
    incluir_plc = request.args.get("incluir_plc", "1") == "1"
    forzar_plc = request.args.get("forzar_plc", "0") == "1"
    plc_data = banco_pruebas_plc.leer_estado(forzar=forzar_plc) if incluir_plc else None
    data = sinoptico_simulador.obtener_sinoptico(plc_real=plc_data)
    if incluir_plc:
        data["banco_pruebas"] = plc_data
    return jsonify(data)


@app.route("/api/sinoptico/plc_prueba", methods=["GET"])
def api_sinoptico_plc_prueba():
    """Lectura directa (100% solo lectura) del PLC de pruebas Siemens CPU 313C (192.168.208.69)."""
    forzar = request.args.get("forzar", "0") == "1"
    return jsonify(banco_pruebas_plc.leer_estado(forzar=forzar))


@app.route("/api/sinoptico/plc_escanear", methods=["GET", "POST"])
def api_sinoptico_plc_escanear():
    """Fuerza el autodescubrimiento y lectura en vivo de TODOS los bloques DB del PLC (solo lectura)."""
    snap = banco_pruebas_plc.escanear_todos_dbs()
    return jsonify({
        "ok": bool(snap.get("conectado")),
        "cpu_estado": snap.get("cpu_estado"),
        "ip": snap.get("ip"),
        "latencia_ms": snap.get("latencia_ms"),
        "total_dbs_escaneados": snap.get("total_dbs_escaneados", 0),
        "dbs_escaneados": snap.get("dbs_escaneados", []),
        "cambios_live": snap.get("cambios_live", []),
        "cip_y_agua": snap.get("cip_y_agua"),
        "error": snap.get("error"),
    })


@app.route("/api/sinoptico/cip_agua", methods=["GET"])
def api_sinoptico_cip_agua():
    """Retorna estado CIP en vivo por línea (L1..L4), indicadores de agua y ciclos CIP del día (solo lectura PLC)."""
    from db import get_ciclos_cip_plc, PLC_TAG_CATEGORIAS, PLC_TAG_ROLES
    snap = banco_pruebas_plc.leer_estado()
    fecha_q = request.args.get("fecha")
    linea_q = request.args.get("linea")
    cip_agua = snap.get("cip_y_agua") or {}
    historial = get_ciclos_cip_plc(fecha_str=fecha_q, linea=linea_q, limit=80)
    return jsonify({
        "ok": True,
        "conectado": bool(snap.get("conectado")),
        "cip_y_agua": cip_agua,
        "historial": historial,
        "categorias": PLC_TAG_CATEGORIAS,
        "roles": PLC_TAG_ROLES,
    })


@app.route("/api/sinoptico/plc_snapshot", methods=["GET"])
def api_sinoptico_plc_snapshot():
    """Descarga una foto completa (JSON) de todos los DBs escaneados, bits, palabras, ASCII, cambios en vivo y CIP/Agua."""
    snap = banco_pruebas_plc.leer_estado()
    payload = {
        "ok": True,
        "generado_en": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "solo_lectura": True,
        "ip": snap.get("ip"),
        "rack": snap.get("rack"),
        "slot": snap.get("slot"),
        "conectado": bool(snap.get("conectado")),
        "cpu_estado": snap.get("cpu_estado"),
        "cpu_info": snap.get("cpu_info"),
        "bloques": snap.get("bloques"),
        "total_dbs_escaneados": snap.get("total_dbs_escaneados", 0),
        "dbs_escaneados": snap.get("dbs_escaneados", []),
        "cambios_live": snap.get("cambios_live", []),
        "cip_y_agua": snap.get("cip_y_agua"),
    }
    resp = jsonify(payload)
    if request.args.get("download") in ("1", "true", "yes"):
        ts_fn = datetime.now().strftime("%Y%m%d_%H%M%S")
        resp.headers["Content-Disposition"] = f'attachment; filename="plc_dbs_snapshot_{ts_fn}.json"'
    return resp


@app.route("/api/sinoptico/plc_paradas", methods=["GET"])
def api_sinoptico_plc_paradas():
    """Consulta el historial persistente de paradas del PLC desde SQLite."""
    from db import get_paradas_plc_recientes
    linea = request.args.get("linea")
    fecha = request.args.get("fecha")
    limit = int(request.args.get("limit", 80))
    return jsonify({"ok": True, "paradas": get_paradas_plc_recientes(linea=linea, fecha_str=fecha, limit=limit)})


@app.route("/api/sinoptico/plc_paradas/<int:parada_id>/clasificar", methods=["POST"])
def api_sinoptico_plc_parada_clasificar(parada_id):
    """Permite al supervisor clasificar/documentar una parada PLC en SQLite (sin escribir en el PLC)."""
    from db import clasificar_parada_plc
    p = request.get_json(silent=True) or {}
    causa_wcm = str(p.get("causa_wcm") or "").strip()
    observaciones = str(p.get("observaciones") or "").strip()
    usuario = str(session.get("user") or p.get("clasificado_por") or "Supervisor")
    updated = clasificar_parada_plc(parada_id, causa_wcm=causa_wcm, observaciones=observaciones, clasificado_por=usuario)
    banco_pruebas_plc.recargar_historial_paradas()
    return jsonify({"ok": bool(updated), "parada": updated})


@app.route("/api/sinoptico/plc_tags", methods=["GET", "POST"])
def api_sinoptico_plc_tags():
    """Consulta o guarda variables/tags dinámicos del PLC ordenados por línea, equipo y categoría."""
    from db import (
        get_plc_tags, guardar_plc_tag, get_plc_codigos_parada,
        get_resumen_plc_tags_por_linea, PLC_TAG_CATEGORIAS, PLC_TAG_ROLES,
    )
    if request.method == "POST":
        p = request.get_json(silent=True) or {}
        if not str(p.get("nombre") or "").strip():
            return jsonify({"ok": False, "error": "El nombre de la variable es obligatorio"}), 400
        saved = guardar_plc_tag(
            nombre=p.get("nombre"),
            db_numero=int(p.get("db_numero", 2)),
            byte_offset=int(p.get("byte_offset", 0)),
            tipo=p.get("tipo", "INT"),
            bit_offset=p.get("bit_offset"),
            rol=p.get("rol", "otro"),
            codigo_asociado=p.get("codigo_asociado"),
            descripcion=p.get("descripcion", ""),
            escala=p.get("escala", 1.0),
            activo=p.get("activo", 1),
            plc_id=p.get("plc_id", "banco_l1"),
            tag_id=p.get("id"),
            linea=p.get("linea"),
            equipo_id=p.get("equipo_id"),
            categoria=p.get("categoria"),
            orden=p.get("orden"),
        )
        banco_pruebas_plc.recargar_tags()
        lin_resp = request.args.get("linea") or p.get("linea_filtro")
        return jsonify({
            "ok": True,
            "tag": saved,
            "tags": get_plc_tags(linea=lin_resp),
            "resumen_por_linea": get_resumen_plc_tags_por_linea(),
            "categorias": PLC_TAG_CATEGORIAS,
            "roles": PLC_TAG_ROLES,
        })
    lin_q = request.args.get("linea")
    return jsonify({
        "ok": True,
        "tags": get_plc_tags(linea=lin_q),
        "codigos_parada": get_plc_codigos_parada(),
        "resumen_por_linea": get_resumen_plc_tags_por_linea(),
        "categorias": PLC_TAG_CATEGORIAS,
        "roles": PLC_TAG_ROLES,
    })


@app.route("/api/sinoptico/plc_tags/<int:tag_id>", methods=["DELETE"])
def api_sinoptico_plc_tag_delete(tag_id):
    from db import eliminar_plc_tag, get_plc_tags, get_resumen_plc_tags_por_linea
    eliminar_plc_tag(tag_id)
    banco_pruebas_plc.recargar_tags()
    lin_q = request.args.get("linea")
    return jsonify({
        "ok": True,
        "tags": get_plc_tags(linea=lin_q),
        "resumen_por_linea": get_resumen_plc_tags_por_linea(),
    })


@app.route("/api/sinoptico/plc_codigos", methods=["POST"])
def api_sinoptico_plc_codigos():
    from db import guardar_plc_codigo_parada, get_plc_codigos_parada
    p = request.get_json(silent=True) or {}
    if p.get("codigo") in (None, "") or not str(p.get("descripcion") or "").strip():
        return jsonify({"ok": False, "error": "Código y descripción son obligatorios"}), 400
    saved = guardar_plc_codigo_parada(
        codigo=int(p.get("codigo")),
        descripcion=p.get("descripcion"),
        nivel=p.get("nivel", "critico"),
        equipo_afectado=p.get("equipo_afectado", "l1_llenadora"),
    )
    banco_pruebas_plc.recargar_tags()
    return jsonify({"ok": True, "codigo": saved, "codigos_parada": get_plc_codigos_parada()})


@app.route("/api/sinoptico/plc_codigos/<int:codigo>", methods=["DELETE"])
def api_sinoptico_plc_codigo_delete(codigo):
    from db import eliminar_plc_codigo_parada, get_plc_codigos_parada
    eliminar_plc_codigo_parada(codigo)
    banco_pruebas_plc.recargar_tags()
    return jsonify({"ok": True, "codigos_parada": get_plc_codigos_parada()})


@app.route("/api/sinoptico/plc_tags/importar", methods=["POST"])
def api_sinoptico_plc_tags_importar():
    """Importación masiva de 100..1000+ tags/alarmas PLC desde CSV o Excel (.xlsx) con validación estricta."""
    from db import importar_plc_tags_masivo, get_plc_tags, get_plc_codigos_parada, get_resumen_plc_tags_por_linea
    from seguridad import MAX_UPLOAD_BYTES
    registros = []
    linea_def = (request.form.get("linea") or request.args.get("linea") or "").strip().upper() or None
    equipo_def = (request.form.get("equipo_id") or request.args.get("equipo_id") or "").strip() or None
    if linea_def not in ("L1", "L2", "L3", "L4"):
        linea_def = None
    if request.files and "archivo" in request.files:
        f = request.files["archivo"]
        fname = os.path.basename(f.filename or "").strip()
        ext = os.path.splitext(fname.lower())[1]
        if ext in (".awl", ".scl", ".txt", ".db", ".src"):
            # Fuente de DB exportada de STEP 7: se calculan offsets, tipos y nombres automáticamente
            import plc_symbols
            raw_src = f.read(2_000_001)
            if len(raw_src) > 2_000_000:
                return jsonify({"ok": False, "error": "Archivo demasiado grande (máx. 2 MB)."}), 400
            mm = re.search(r"(?:^|[^0-9])DB\s*[_-]?(\d+)", fname, re.I)
            res_src = plc_symbols.importar_fuente_texto(
                plc_symbols._decodificar(raw_src),
                int(mm.group(1)) if mm else None,
                linea_default=linea_def,
                equipo_default=equipo_def,
            )
            banco_pruebas_plc.recargar_tags()
            return jsonify({
                "ok": True,
                **res_src,
                "tags": get_plc_tags(linea=linea_def),
                "codigos_parada": get_plc_codigos_parada(),
                "resumen_por_linea": get_resumen_plc_tags_por_linea(),
            })
        if ext not in (".xlsx", ".csv"):
            return jsonify({"ok": False, "error": "Tipo de archivo no permitido. Use .awl/.scl/.txt (fuente STEP 7), .xlsx o .csv."}), 400
        raw_bytes = f.read(MAX_UPLOAD_BYTES + 1)
        ok_file, err_file = validar_archivo_importacion(fname, raw_bytes)
        if not ok_file:
            return jsonify({"ok": False, "error": err_file or "Archivo inválido."}), 400
        if ext == ".xlsx":
            try:
                import openpyxl
                wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
                try:
                    ws = wb.active
                    rows = list(ws.iter_rows(values_only=True))
                finally:
                    wb.close()
                if rows:
                    headers = [str(h or "").strip() for h in rows[0]]
                    for row in rows[1:5001]:
                        if any(c is not None and str(c).strip() != "" for c in row):
                            registros.append(dict(zip(headers, row)))
            except Exception:
                return jsonify({"ok": False, "error": "Error leyendo el archivo Excel (.xlsx)."}), 400
        else:
            text = raw_bytes.decode("utf-8-sig", errors="replace")
            sample = text[:2048]
            delim = ";" if sample.count(";") > sample.count(",") else ","
            reader = csv.DictReader(io.StringIO(text), delimiter=delim)
            for idx, row in enumerate(reader):
                if idx >= 5000:
                    break
                registros.append(row)
    else:
        payload = request.get_json(silent=True) or {}
        if not linea_def and str(payload.get("linea") or "").strip().upper() in ("L1", "L2", "L3", "L4"):
            linea_def = str(payload.get("linea")).strip().upper()
        if not equipo_def and str(payload.get("equipo_id") or "").strip():
            equipo_def = str(payload.get("equipo_id")).strip()
        regs_raw = payload.get("registros") or []
        if not isinstance(regs_raw, list) or len(regs_raw) > 5000:
            return jsonify({"ok": False, "error": "Lista de registros inválida o excede el límite (5000)."}), 400
        registros = regs_raw

    res = importar_plc_tags_masivo(registros, linea_default=linea_def, equipo_default=equipo_def)
    banco_pruebas_plc.recargar_tags()
    return jsonify({
        "ok": True,
        **res,
        "tags": get_plc_tags(linea=linea_def),
        "codigos_parada": get_plc_codigos_parada(),
        "resumen_por_linea": get_resumen_plc_tags_por_linea(),
    })


@app.route("/api/sinoptico/plc_prueba/config", methods=["POST"])
def api_sinoptico_plc_config():
    """Permite cambiar IP, Rack, Slot o número de DB a consultar en el monitor de pruebas."""
    payload = request.get_json(silent=True) or {}
    try:
        banco_pruebas_plc.configurar(
            ip=payload.get("ip"),
            rack=payload.get("rack"),
            slot=payload.get("slot"),
            db_numero=payload.get("db_numero"),
        )
        return jsonify({"ok": True, "estado": banco_pruebas_plc.leer_estado(forzar=True)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/sinoptico/simulador/toggle", methods=["POST"])
def api_sinoptico_sim_toggle():
    """Inicia o pausa la simulación SCADA de las 4 líneas."""
    payload = request.get_json(silent=True) or {}
    activar = payload.get("activar") if "activar" in payload else None
    estado = sinoptico_simulador.toggle_simulacion(activar=activar)
    return jsonify({"ok": True, "simulacion_activa": estado})


@app.route("/api/sinoptico/simulador/falla", methods=["POST"])
def api_sinoptico_sim_falla():
    """Inyecta una falla simulada en un equipo específico para demostración en vivo."""
    payload = request.get_json(silent=True) or {}
    res = sinoptico_simulador.inyectar_falla(
        linea_id=str(payload.get("linea", "")),
        equipo_id=str(payload.get("equipo_id", "")),
        causa=payload.get("causa")
    )
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route("/api/sinoptico/simulador/restablecer", methods=["POST"])
def api_sinoptico_sim_restablecer():
    """Restablece un equipo o toda una línea de una falla simulada."""
    payload = request.get_json(silent=True) or {}
    res = sinoptico_simulador.restablecer_equipo(
        linea_id=str(payload.get("linea", "")),
        equipo_id=payload.get("equipo_id")
    )
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route("/api/sinoptico/simulador/auto_sync", methods=["POST"])
def api_sinoptico_sim_auto_sync():
    """Activa/desactiva la subida automática SIMULADA de paletas desde Paletizado al Dashboard."""
    payload = request.get_json(silent=True) or {}
    activar = payload.get("activar") if "activar" in payload else None
    vel_sim = payload.get("velocidad_sim") if "velocidad_sim" in payload else None
    res = sinoptico_simulador.configurar_auto_sync(activar=activar, velocidad_sim=vel_sim)
    return jsonify(res)


@app.route("/api/sinoptico/simulador/forzar_paleta", methods=["POST"])
def api_sinoptico_sim_forzar_paleta():
    """Simula de inmediato el cierre de 1 paleta en Paletizado y la envía al Dashboard (etiquetada [SIM-SCADA])."""
    payload = request.get_json(silent=True) or {}
    res = sinoptico_simulador.forzar_paleta_simulada(linea_id=str(payload.get("linea", "L1")))
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route("/api/sinoptico/simulador/limpiar_dashboard", methods=["POST"])
def api_sinoptico_sim_limpiar_dashboard():
    """Elimina exclusivamente los registros [SIM-SCADA] de prueba del Dashboard sin tocar datos reales."""
    payload = request.get_json(silent=True) or {}
    res = sinoptico_simulador.limpiar_simulacion_dashboard(linea_id=payload.get("linea"))
    return jsonify(res)


@app.route("/api/sinoptico/equipo/config", methods=["POST"])
def api_sinoptico_equipo_config():
    """Guarda en SQLite los parámetros nominales y reales editados para un equipo del sinóptico."""
    payload = request.get_json(silent=True) or {}
    try:
        res = sinoptico_simulador.guardar_config_equipo(
            linea_id=str(payload.get("linea", "")),
            equipo_id=str(payload.get("equipo_id", "")),
            payload=payload,
        )
        return jsonify(res), (200 if res.get("ok") else 400)
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": f"Valor numérico inválido: {e}"}), 400


@app.route("/api/sinoptico/equipo/config/reset", methods=["POST"])
def api_sinoptico_equipo_config_reset():
    """Restaura los valores nominales/Curva V por defecto de un equipo."""
    payload = request.get_json(silent=True) or {}
    res = sinoptico_simulador.restablecer_config_equipo(
        linea_id=str(payload.get("linea", "")),
        equipo_id=str(payload.get("equipo_id", "")),
    )
    return jsonify(res), (200 if res.get("ok") else 400)


_servicios_fondo_iniciados = False
_servicios_fondo_lock = threading.Lock()


def iniciar_servicios_fondo():
    """Inicializa BD, receptor TCP (si está habilitado) y poller HTTP Baumer una sola vez."""
    global _servicios_fondo_iniciados
    with _servicios_fondo_lock:
        if _servicios_fondo_iniciados:
            return
        init_db()
        start_tcp_gateway()
        img_save_path = os.path.join(app.root_path, "static", "img", "live_camera.bmp")
        os.makedirs(os.path.dirname(img_save_path), exist_ok=True)
        if os.environ.get("BAUMER_POLLER_ENABLED", "1").strip().lower() not in ("0", "false", "no"):
            start_baumer_poller(
                on_inspection_callback=_on_baumer_event,
                watchdog=_shared_watchdog,
                save_image_path=img_save_path,
            )
        try:
            from db import iniciar_auto_pull_github
            iniciar_auto_pull_github(intervalo_seg=180)
        except Exception as _e_pull:
            print(f"[GIT-PULL] No se pudo iniciar auto-pull: {_e_pull}")
        _servicios_fondo_iniciados = True


if __name__ == "__main__":
    _evitar_suspension_windows()
    _verificar_seguridad_hardware_usb()
    iniciar_servicios_fondo()

    host_bind = os.environ.get("DASHBOARD_HOST", "0.0.0.0").strip() or "0.0.0.0"
    port_bind = int(os.environ.get("DASHBOARD_PORT", "5000"))
    wsgi_threads = max(4, int(os.environ.get("WSGI_THREADS", "16")))

    ips_locales = _obtener_ips_red_local()
    urls_red = " · ".join(f"http://{ip}:{port_bind}" for ip in ips_locales) if ips_locales else f"http://{host_bind}:{port_bind}"

    print("\n" + "=" * 65)
    print("  DASHBOARD 4.0 · EMPRESAS POLAR · PLANTA MINALBA")
    print("  MODO PRODUCCIÓN REAL (100% OPERATIVO)")
    print(f"  • Web Cockpit:  http://localhost:{port_bind}")
    print(f"  • Red Polar:    {urls_red}")
    print("  • Cámara L4:    HTTP http://10.0.0.55:8080 (Baumer VeriSens XF200)")
    print("  • Receptor TCP: TCP 2351 (IP allowlist activa)")
    print("  • Líneas 1-3:   Conciliación Manual por Talonario de Tickets")
    print("  • Simulación:   DESACTIVADA (Datos Reales de Planta)")
    print("=" * 65 + "\n")

    try:
        from waitress import serve as _waitress_serve
        print(f"[WSGI] Iniciando servidor de producción Waitress ({host_bind}:{port_bind}, threads={wsgi_threads})")
        _waitress_serve(app, host=host_bind, port=port_bind, threads=wsgi_threads)
    except ImportError:
        print("[WSGI WARN] Waitress no instalado; usando servidor WSGI integrado (instale 'waitress' para producción).")
        app.run(host=host_bind, port=port_bind, debug=False, threaded=True)

