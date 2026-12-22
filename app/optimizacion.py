"""
optimizacion.py — Rendimiento, Observabilidad (OpenTelemetry), Compresión HTTP,
Negociación WebP/AVIF, Caché TTL, Pool stats, Cola de Trabajos y Paginación.
"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import gzip
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import threading
import time
from typing import Any
import uuid

from flask import g, jsonify, make_response, request, send_file, session

import db as db_mod

_brotli: Any = None
try:
    _brotli = importlib.import_module("brotli")
    BROTLI_DISPONIBLE = True
except ImportError:
    BROTLI_DISPONIBLE = False

otel_trace: Any = None
try:
    otel_trace = importlib.import_module("opentelemetry.trace")
except ImportError:
    otel_trace = None

TracerProvider: Any = None
_SpanProcessorBase: Any = object
try:
    _otel_sdk_trace = importlib.import_module("opentelemetry.sdk.trace")
    _otel_sdk_export = importlib.import_module("opentelemetry.sdk.trace.export")
    TracerProvider = getattr(_otel_sdk_trace, "TracerProvider", None)
    _SpanProcessorBase = getattr(_otel_sdk_export, "SpanProcessor", object)
    OTEL_SDK_DISPONIBLE = bool(otel_trace and TracerProvider is not None and _SpanProcessorBase is not object)
except ImportError:
    OTEL_SDK_DISPONIBLE = False


# ── OpenTelemetry & Telemetría en Memoria ─────────────────────────────────────
_TELEMETRIA_LOCK = threading.Lock()
_LATENCIAS_MS = deque(maxlen=500)
_RUTAS_STATS = {}
_TRACER: Any = None


if OTEL_SDK_DISPONIBLE:
    class _MemoryMetricsSpanProcessor(_SpanProcessorBase):
        def on_start(self, span, parent_context=None):
            pass

        def on_end(self, span):
            try:
                if span.start_time and span.end_time:
                    dur_ms = max(0.0, (span.end_time - span.start_time) / 1_000_000.0)
                    ruta = (span.attributes or {}).get("http.target", span.name)
                    with _TELEMETRIA_LOCK:
                        _LATENCIAS_MS.append(dur_ms)
                        st = _RUTAS_STATS.setdefault(ruta, {"count": 0, "total_ms": 0.0, "max_ms": 0.0})
                        st["count"] += 1
                        st["total_ms"] += dur_ms
                        if dur_ms > st["max_ms"]:
                            st["max_ms"] = dur_ms
            except Exception:
                pass

        def shutdown(self):
            pass

        def force_flush(self, timeout_millis=30000):
            return True


def _init_otel():
    global _TRACER
    if otel_trace is None:
        return None
    if OTEL_SDK_DISPONIBLE and TracerProvider is not None:
        provider = TracerProvider()
        provider.add_span_processor(_MemoryMetricsSpanProcessor())
        try:
            otel_trace.set_tracer_provider(provider)
        except Exception:
            pass
    _TRACER = otel_trace.get_tracer("dashboard4.server")
    return _TRACER


def _registrar_latencia_fallback(ruta, dur_ms):
    with _TELEMETRIA_LOCK:
        _LATENCIAS_MS.append(dur_ms)
        st = _RUTAS_STATS.setdefault(ruta, {"count": 0, "total_ms": 0.0, "max_ms": 0.0})
        st["count"] += 1
        st["total_ms"] += dur_ms
        if dur_ms > st["max_ms"]:
            st["max_ms"] = dur_ms


# ── Caché TTL de Respuestas API & Estáticos Comprimidos ─────────────────────────
_CACHE_LOCK = threading.Lock()
_API_CACHE = {}  # key -> {"ts": float, "body": bytes, "mimetype": str}
_API_CACHE_STATS = {"hits": 0, "misses": 0, "invalidations": 0}
_API_CACHE_TTL_S = 1.5
_RUTAS_CACHEABLES = (
    "/api/gerencia/kpis",
    "/api/kpis_bundle",
    "/api/manual/kpis",
    "/api/plan-semanal",
)

_STATIC_COMP_CACHE = {}  # (path, mtime_ns, encoding) -> bytes
_CAMARA_WEBP_CACHE = {}  # (path, mtime_ns, fmt) -> bytes


def invalidar_api_cache():
    with _CACHE_LOCK:
        if _API_CACHE:
            _API_CACHE.clear()
        _API_CACHE_STATS["invalidations"] += 1


# ── Cola de Trabajos en Segundo Plano (ThreadPoolExecutor acotado) ─────────────
_JOBS_LOCK = threading.Lock()
_JOBS_STORE = {}
_JOBS_ORDER = deque(maxlen=200)
_JOB_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dash-job")


def _ejecutar_job(job_id, tipo, params, db_path_snap):
    t0 = time.perf_counter()
    with _JOBS_LOCK:
        job = _JOBS_STORE.get(job_id)
        if not job:
            return
        job["status"] = "running"
        job["started_at"] = datetime.now().isoformat(timespec="seconds")

    try:
        if db_path_snap and str(db_mod.DB_PATH) != str(db_path_snap):
            db_mod.DB_PATH = Path(db_path_snap)

        summary = {}
        if tipo == "recalcular_kpis":
            fecha_s = params.get("fecha")
            res = db_mod.get_kpis_gerencia(fecha_str=fecha_s)
            summary = {
                "fecha": res.get("fecha_consulta"),
                "cajas_totales": res.get("cajas_totales", 0),
                "productividad_planta_pct": res.get("productividad_planta_pct", 0),
            }
            invalidar_api_cache()
        elif tipo == "exportar_powerbi":
            from plan_powerbi_service import generar_workbook_powerbi_excel
            fecha_s = params.get("fecha") or datetime.now().strftime("%Y-%m-%d")
            linea_s = params.get("linea")
            wb_bytes = generar_workbook_powerbi_excel(db_mod, fecha_str=fecha_s, linea_id=linea_s)
            summary = {"fecha": fecha_s, "linea": linea_s or "TODAS", "bytes": len(wb_bytes)}
        elif tipo == "auditoria_resumen":
            conn = db_mod.get_connection()
            total = conn.execute("SELECT COUNT(*) FROM auditoria_seguridad").fetchone()[0]
            rec = conn.execute(
                "SELECT evento, COUNT(*) AS cnt FROM auditoria_seguridad GROUP BY evento ORDER BY cnt DESC LIMIT 10"
            ).fetchall()
            conn.close()
            summary = {"total_eventos": total, "top_eventos": [dict(r) for r in rec]}
        else:
            raise ValueError(f"Tipo de trabajo no soportado: {tipo}")

        dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        with _JOBS_LOCK:
            job = _JOBS_STORE.get(job_id)
            if job:
                job["status"] = "completed"
                job["finished_at"] = datetime.now().isoformat(timespec="seconds")
                job["duration_ms"] = dur_ms
                job["result"] = summary
    except Exception as exc:
        dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        with _JOBS_LOCK:
            job = _JOBS_STORE.get(job_id)
            if job:
                job["status"] = "failed"
                job["finished_at"] = datetime.now().isoformat(timespec="seconds")
                job["duration_ms"] = dur_ms
                job["error"] = str(exc)


def encolar_trabajo(tipo, params=None, usuario="sistema"):
    tipos_validos = ("recalcular_kpis", "exportar_powerbi", "auditoria_resumen")
    if tipo not in tipos_validos:
        raise ValueError(f"Tipo inválido. Permitidos: {', '.join(tipos_validos)}")
    job_id = uuid.uuid4().hex[:16]
    registro = {
        "job_id": job_id,
        "tipo": tipo,
        "status": "queued",
        "usuario": usuario,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "started_at": None,
        "finished_at": None,
        "duration_ms": None,
        "result": None,
        "error": None,
    }
    with _JOBS_LOCK:
        if len(_JOBS_ORDER) == _JOBS_ORDER.maxlen:
            old_id = _JOBS_ORDER.popleft()
            _JOBS_STORE.pop(old_id, None)
        _JOBS_ORDER.append(job_id)
        _JOBS_STORE[job_id] = registro
    db_snap = str(db_mod.DB_PATH)
    _JOB_EXECUTOR.submit(_ejecutar_job, job_id, tipo, dict(params or {}), db_snap)
    return dict(registro)


# ── Utilidades de Paginación e Imágenes WebP/AVIF ─────────────────────────────
def paginar_lista(items, page=None, per_page=None, default_per_page=50, max_per_page=200):
    total = len(items)
    if page is None and per_page is None:
        return items, {"total": total, "page": 1, "per_page": total or default_per_page, "pages": 1, "paginated": False}
    p = max(1, int(page or 1))
    pp = min(max_per_page, max(1, int(per_page or default_per_page)))
    pages = max(1, (total + pp - 1) // pp)
    start = (p - 1) * pp
    slice_items = items[start:start + pp]
    return slice_items, {"total": total, "page": p, "per_page": pp, "pages": pages, "paginated": True}


def convertir_imagen_moderna(img_path, fmt="webp"):
    """Convierte BMP/PNG a WebP o AVIF en memoria cacheado por mtime_ns para redes lentas."""
    p = Path(img_path)
    if not p.exists():
        return None, None
    st = p.stat()
    fmt_l = "avif" if fmt == "avif" else "webp"
    key = (str(p.resolve()), st.st_mtime_ns, fmt_l)
    cached = _CAMARA_WEBP_CACHE.get(key)
    if cached is not None:
        return cached, f"image/{fmt_l}"

    try:
        from PIL import Image
        with Image.open(p) as im:
            im_c = im.convert("RGBA") if im.mode in ("P", "RGBA", "LA") else im.convert("RGB")
            buf = io.BytesIO()
            if fmt_l == "avif":
                im_c.save(buf, format="AVIF", quality=75)
            else:
                im_c.save(buf, format="WEBP", quality=82)
            raw = buf.getvalue()
        if len(_CAMARA_WEBP_CACHE) > 16:
            _CAMARA_WEBP_CACHE.clear()
        _CAMARA_WEBP_CACHE[key] = raw
        return raw, f"image/{fmt_l}"
    except Exception:
        return None, None


def _negociar_imagen_estatica(app):
    """Sirve .avif o .webp automáticamente si el navegador lo soporta al pedir /static/img/*.png."""
    p = request.path
    if request.method != "GET" or not p.startswith("/static/img/") or not p.lower().endswith(".png"):
        return None
    if "favicon" in p.lower():
        return None
    rel = p[len("/static/"):].lstrip("/")
    png_path = Path(app.static_folder or "") / rel
    accept = (request.headers.get("Accept") or "").lower()
    candidatos = []
    if "image/avif" in accept:
        candidatos.append((png_path.with_suffix(".avif"), "image/avif"))
    if "image/webp" in accept:
        candidatos.append((png_path.with_suffix(".webp"), "image/webp"))
    for cand_path, mime in candidatos:
        if cand_path.exists() and cand_path.is_file():
            resp = send_file(str(cand_path), mimetype=mime)
            resp.headers["Cache-Control"] = "public, max-age=604800, immutable"
            resp.headers["Vary"] = "Accept"
            return resp
    return None


def _comprimir_payload(data, encoding, static_key=None):
    if static_key is not None:
        cached = _STATIC_COMP_CACHE.get(static_key)
        if cached is not None:
            return cached
    if encoding == "br" and BROTLI_DISPONIBLE and _brotli is not None:
        comp = _brotli.compress(data, quality=5)
    else:
        buf = io.BytesIO()
        with gzip.GzipFile(mode="wb", fileobj=buf, compresslevel=6) as gz:
            gz.write(data)
        comp = buf.getvalue()
    if static_key is not None and len(_STATIC_COMP_CACHE) < 64:
        _STATIC_COMP_CACHE[static_key] = comp
    return comp


def init_optimizacion(app):
    """Registra OpenTelemetry, negociación WebP/AVIF, caché TTL, compresión HTTP, jobs y telemetría."""
    _init_otel()

    @app.before_request
    def _opt_before():
        g._req_t0 = time.perf_counter()
        trace_id = uuid.uuid4().hex
        if _TRACER is not None:
            try:
                ctx_mgr = _TRACER.start_as_current_span(
                    f"{request.method} {request.path}",
                    attributes={"http.method": request.method, "http.target": request.path},
                )
                span = ctx_mgr.__enter__()
                g._otel_ctx_mgr = ctx_mgr
                g._otel_span = span
                sc = span.get_span_context()
                if sc and sc.trace_id:
                    trace_id = format(sc.trace_id, "032x")
            except Exception:
                pass
        g._trace_id = trace_id

        # 1. Negociación WebP / AVIF transparente para /static/img/*.png
        img_resp = _negociar_imagen_estatica(app)
        if img_resp is not None:
            g._cache_status = "STATIC-OPT"
            return img_resp

        # 2. Invalidar caché TTL de lecturas en escrituras
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            invalidar_api_cache()
            return None

        # 3. Servir desde caché TTL para GET pesados (solo si usuario autenticado)
        if (
            request.method == "GET"
            and request.path in _RUTAS_CACHEABLES
            and not request.args.get("nocache")
            and session.get("user")
        ):
            db_key = str(Path(db_mod.DB_PATH).resolve())
            u_sess = session.get("user") or {}
            rol = str(u_sess.get("rol") or "")
            linea_asig = str(u_sess.get("linea_asignada") or "TODAS").upper()
            ck = (db_key, request.full_path, rol, linea_asig)
            now = time.time()
            with _CACHE_LOCK:
                entry = _API_CACHE.get(ck)
                if entry and (now - entry["ts"]) < _API_CACHE_TTL_S:
                    _API_CACHE_STATS["hits"] += 1
                    g._cache_status = "HIT"
                    resp = make_response(entry["body"], 200)
                    resp.headers["Content-Type"] = entry["mimetype"]
                    resp.headers["X-Cache"] = "HIT"
                    return resp
                _API_CACHE_STATS["misses"] += 1
            g._cache_key_store = ck
            g._cache_status = "MISS"
        return None

    @app.after_request
    def _opt_after(response):
        # 1. Guardar en caché TTL si correspondió MISS exitoso
        ck = getattr(g, "_cache_key_store", None)
        if ck is not None and response.status_code == 200 and "application/json" in (response.content_type or ""):
            try:
                body_bytes = response.get_data()
                with _CACHE_LOCK:
                    if len(_API_CACHE) > 128:
                        _API_CACHE.clear()
                    _API_CACHE[ck] = {
                        "ts": time.time(),
                        "body": body_bytes,
                        "mimetype": response.headers.get("Content-Type", "application/json"),
                    }
                response.headers.setdefault("X-Cache", "MISS")
            except Exception:
                pass
        elif getattr(g, "_cache_status", None):
            response.headers.setdefault("X-Cache", g._cache_status)

        # 2. Cabeceras de caché apropiadas según tipo de ruta (sin romper /logout ni static)
        p = request.path
        if p in ("/logout", "/login"):
            pass
        elif p in ("/favicon.ico", "/static/favicon.ico", "/static/img/favicon.ico") or p.startswith("/static/img/minalba_favicon."):
            response.headers["Cache-Control"] = "public, max-age=0, must-revalidate"
            response.headers.pop("Pragma", None)
            response.headers.pop("Expires", None)
        elif p.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=604800, immutable"
            response.headers.pop("Pragma", None)
            response.headers.pop("Expires", None)
        elif p.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "-1"
        else:
            # HTML: permite revalidación y no bloquea bfcache salvo al cerrar sesión (/logout envía no-store + Clear-Site-Data)
            response.headers.setdefault("Cache-Control", "private, no-cache, max-age=0, must-revalidate")

        # 3. ETag + 304 para archivos estáticos grandes
        if p.startswith("/static/") and response.status_code == 200 and not response.direct_passthrough:
            pass
        if p.startswith("/static/") and response.status_code == 200:
            try:
                rel = p[len("/static/"):].lstrip("/")
                fpath = Path(app.static_folder or "") / rel
                if fpath.exists() and fpath.is_file():
                    st = fpath.stat()
                    etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
                    response.headers["ETag"] = etag
                    if request.headers.get("If-None-Match") == etag:
                        response.status_code = 304
                        response.set_data(b"")
            except Exception:
                pass

        # 4. Compresión HTTP (Brotli si está disponible, o Gzip con caché para /static/)
        accept_enc = (request.headers.get("Accept-Encoding") or "").lower()
        ct = (response.headers.get("Content-Type") or "").lower()
        comprimible = any(t in ct for t in ("text/", "application/json", "application/javascript", "image/svg+xml"))
        if (
            comprimible
            and 200 <= response.status_code < 300
            and "Content-Encoding" not in response.headers
            and ("br" in accept_enc and BROTLI_DISPONIBLE or "gzip" in accept_enc)
        ):
            enc = "br" if ("br" in accept_enc and BROTLI_DISPONIBLE) else "gzip"
            if response.direct_passthrough:
                response.direct_passthrough = False
            data = response.get_data()
            if len(data) >= 512:
                static_key = None
                if p.startswith("/static/"):
                    rel = p[len("/static/"):].lstrip("/")
                    fpath = Path(app.static_folder or "") / rel
                    if fpath.exists():
                        static_key = (str(fpath), fpath.stat().st_mtime_ns, enc)
                comp = _comprimir_payload(data, enc, static_key=static_key)
                if len(comp) < len(data):
                    response.set_data(comp)
                    response.headers["Content-Encoding"] = enc
                    response.headers["Content-Length"] = len(comp)
                    prev_vary = response.headers.get("Vary", "")
                    if "Accept-Encoding" not in prev_vary:
                        response.headers["Vary"] = f"{prev_vary}, Accept-Encoding".strip(", ")

        # 5. OpenTelemetry span close + cabeceras Server-Timing / X-Trace-Id
        t0 = getattr(g, "_req_t0", None)
        dur_ms = round((time.perf_counter() - t0) * 1000.0, 2) if t0 is not None else 0.0
        if getattr(g, "_otel_span", None) is not None:
            try:
                g._otel_span.set_attribute("http.status_code", response.status_code)
                g._otel_ctx_mgr.__exit__(None, None, None)
            except Exception:
                pass
            if not OTEL_SDK_DISPONIBLE:
                _registrar_latencia_fallback(p, dur_ms)
        else:
            _registrar_latencia_fallback(p, dur_ms)

        trace_id = getattr(g, "_trace_id", "")
        if trace_id:
            response.headers["X-Trace-Id"] = trace_id
        # Evitar fuga de temporización (side-channel) en rutas de autenticación
        if p not in ("/login", "/api/auth/me"):
            response.headers["Server-Timing"] = f"app;dur={dur_ms:.1f}"
        return response

    # ── Rutas de Telemetría & Cola de Trabajos ────────────────────────────────
    @app.route("/api/telemetria/estado")
    def api_telemetria_estado():
        with _TELEMETRIA_LOCK:
            lats = sorted(_LATENCIAS_MS)
            rutas_top = sorted(
                (
                    {
                        "ruta": r,
                        "count": v["count"],
                        "avg_ms": round(v["total_ms"] / max(1, v["count"]), 2),
                        "max_ms": round(v["max_ms"], 2),
                    }
                    for r, v in _RUTAS_STATS.items()
                ),
                key=lambda x: x["count"],
                reverse=True,
            )[:15]
        p50 = round(lats[len(lats) // 2], 2) if lats else 0.0
        p95 = round(lats[min(len(lats) - 1, int(len(lats) * 0.95))], 2) if lats else 0.0
        with _CACHE_LOCK:
            cache_info = {**_API_CACHE_STATS, "entries": len(_API_CACHE), "ttl_s": _API_CACHE_TTL_S}
        with _JOBS_LOCK:
            jobs_info = {"total": len(_JOBS_STORE)}
        return jsonify({
            "success": True,
            "otel_sdk": OTEL_SDK_DISPONIBLE,
            "brotli": BROTLI_DISPONIBLE,
            "gzip": True,
            "latencia_ms": {"muestras": len(lats), "p50": p50, "p95": p95},
            "cache": cache_info,
            "db_pool": db_mod.get_pool_stats(),
            "jobs": jobs_info,
            "rutas_top": rutas_top,
        })

    @app.route("/api/jobs/encolar", methods=["POST"])
    def api_jobs_encolar():
        data = request.get_json(silent=True) or {}
        tipo = str(data.get("tipo") or "").strip()
        params = data.get("params") if isinstance(data.get("params"), dict) else {}
        u = session.get("user") or {}
        try:
            job = encolar_trabajo(tipo, params=params, usuario=str(u.get("username") or "sistema"))
            return jsonify({"ok": True, "success": True, **job}), 202
        except ValueError as e:
            return jsonify({"ok": False, "success": False, "error": str(e)}), 400

    @app.route("/api/jobs/<string:job_id>")
    def api_jobs_detalle(job_id):
        u = session.get("user") or {}
        rol = str(u.get("rol") or "").lower()
        uname = str(u.get("username") or "")
        with _JOBS_LOCK:
            job = _JOBS_STORE.get(job_id)
            data = dict(job) if job else None
        if not data:
            return jsonify({"ok": False, "error": "Trabajo no encontrado"}), 404
        if rol not in ("admin", "gerencia") and str(data.get("usuario") or "") != uname:
            return jsonify({"ok": False, "error": "No tienes permiso para consultar este trabajo."}), 403
        return jsonify({"ok": True, **data})

    @app.route("/api/jobs")
    def api_jobs_listar():
        u = session.get("user") or {}
        rol = str(u.get("rol") or "").lower()
        uname = str(u.get("username") or "")
        page = request.args.get("page", type=int)
        per_page = request.args.get("per_page", type=int)
        with _JOBS_LOCK:
            todos = [
                dict(_JOBS_STORE[jid])
                for jid in reversed(_JOBS_ORDER)
                if jid in _JOBS_STORE
                and (rol in ("admin", "gerencia") or str(_JOBS_STORE[jid].get("usuario") or "") == uname)
            ]
        items, meta = paginar_lista(todos, page=page, per_page=per_page)
        resp = jsonify({"ok": True, "jobs": items, "pagination": meta})
        resp.headers["X-Total-Count"] = str(meta["total"])
        resp.headers["X-Page"] = str(meta["page"])
        resp.headers["X-Per-Page"] = str(meta["per_page"])
        return resp
