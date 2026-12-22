"""
wsgi.py — Punto de entrada WSGI de producción (Waitress / Gunicorn / IIS Reverse Proxy)
Planta Minalba (RP06) · Empresas Polar
"""

import os
import sys
import time

os.environ.setdefault("TZ", "America/Caracas")
if hasattr(time, "tzset"):
    time.tzset()

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

os.environ.setdefault("SERVER_MODE", "1")

# 1. Restaurar produccion.db desde Supabase Storage ANTES de inicializar SQLite
import supabase_sync  # noqa: E402

_restaurado = supabase_sync.restaurar_db_desde_supabase()

from flask import request  # noqa: E402
import db  # noqa: E402
from server import app, iniciar_servicios_fondo  # noqa: E402

if os.environ.get("WSGI_SKIP_BG_SERVICES", "0").strip().lower() not in ("1", "true", "yes"):
    iniciar_servicios_fondo()

# 2. Sincronizar automáticamente produccion.db a Supabase tras cualquier escritura en /api/
if supabase_sync.supabase_habilitado():
    if not _restaurado:
        supabase_sync.programar_subida_supabase(db.DB_PATH, delay_seg=1.0)

    @app.after_request
    def _sync_supabase_after_write(response):
        if (
            request.method in ("POST", "PUT", "PATCH", "DELETE")
            and request.path.startswith("/api/")
            and not request.path.startswith("/api/auth/")
            and 200 <= response.status_code < 300
        ):
            supabase_sync.programar_subida_supabase(db.DB_PATH, delay_seg=1.5)
        return response

application = app
