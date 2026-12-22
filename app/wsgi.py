"""
wsgi.py — Punto de entrada WSGI de producción (Waitress / Gunicorn / IIS Reverse Proxy)
Planta Minalba (RP06) · Empresas Polar

Ejemplos de ejecución en servicio Windows / Linux:
  SERVER_MODE=1 waitress-serve --host=127.0.0.1 --port=5000 --threads=16 wsgi:app
  SERVER_MODE=1 gunicorn -w 1 --threads 16 -b 127.0.0.1:5000 wsgi:app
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

from server import app, iniciar_servicios_fondo  # noqa: E402

if os.environ.get("WSGI_SKIP_BG_SERVICES", "0").strip().lower() not in ("1", "true", "yes"):
    iniciar_servicios_fondo()

application = app
