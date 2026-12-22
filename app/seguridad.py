"""
seguridad.py — Endurecimiento integral OWASP/SAST del Dashboard 4.0 (Minalba / Polar)

Cubre:
  1. Login obligatorio para TODO (páginas, API, cámara); rutas legales públicas (/terminos, /privacidad, /cookies) y /healthz.
  2. Sesión con expiración absoluta (2 h), timeout de inactividad, rotación periódica de SID,
     revocación inmediata vía session_version en BD, cookies HttpOnly/SameSite=Lax/Secure.
  3. Anti-CSRF integral: Fetch Metadata (Sec-Fetch-Site) antes de auth + Vary, validación estricta
     de Origin/Referer (bloquea Origin: null) + token CSRF por sesión en /login, /logout (POST) y mutaciones API.
  4. Cabeceras CSP con nonce criptográfico por petición en login/legal y CSP estricta en JSON,
     HSTS con includeSubDomains, COOP, CORP, Permissions-Policy, Referrer-Policy, X-Content-Type-Options, X-Frame-Options.
  5. Rate limiting por IP y por usuario con anti-IP-spoofing (ProxyFix opcional / Cloudflare Origin Secret) y cota de memoria.
  6. Control de roles en servidor (RBAC) + control de alcance por línea asignada (anti-IDOR).
  7. Validación de archivos por magic bytes / ZIP bomb / Pillow decompression bomb, anti-SSRF y neutralización CSV (CWE-1236).
  8. Auditoría persistente de seguridad y cierre de sesión con Clear-Site-Data completo ("cookies", "storage", "cache").
"""

import io
import ipaddress
import os
import re
import secrets
import socket
import threading
import time
import zipfile
from collections import deque
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse, urlsplit

try:
    from PIL import Image as _PILImage
except Exception:
    _PILImage = None

from flask import (
    current_app,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask.sessions import SecureCookieSessionInterface
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix

from db import (
    bump_user_session_version,
    contar_usuarios,
    get_user_auth_state,
    invalidate_user_auth_cache,
    registrar_auditoria,
    verificar_usuario,
)

# ── Parámetros configurables mediante variables de entorno ───────────────────
SESION_MAX_S = max(300, int(os.environ.get("SESION_MAX_SEGUNDOS", 2 * 60 * 60)))
SESION_INACTIVA_S = max(300, min(SESION_MAX_S, int(os.environ.get("SESION_INACTIVA_SEGUNDOS", 60 * 60))))
SESION_ROTACION_S = max(120, int(os.environ.get("SESION_ROTACION_SEGUNDOS", 15 * 60)))

LOGIN_MAX_FALLOS_IP = int(os.environ.get("LOGIN_MAX_FALLOS_IP", 8))
LOGIN_MAX_FALLOS_USUARIO = int(os.environ.get("LOGIN_MAX_FALLOS_USUARIO", 15))
LOGIN_VENTANA_S = int(os.environ.get("LOGIN_VENTANA_SEGUNDOS", 300))
API_MAX_POR_MIN_IP = int(os.environ.get("API_MAX_POR_MIN_IP", 3000))
API_MAX_POR_MIN_USUARIO = int(os.environ.get("API_MAX_POR_MIN_USUARIO", 3000))
ESCRITURAS_MAX_POR_MIN_USUARIO = int(os.environ.get("ESCRITURAS_MAX_POR_MIN_USUARIO", 300))

TRUST_PROXY_COUNT = int(os.environ.get("TRUST_PROXY_COUNT", "1" if os.environ.get("RENDER") else "0"))
TRUST_CLOUDFLARE = os.environ.get("TRUST_CLOUDFLARE", "").strip().lower() in ("1", "true", "yes")
CLOUDFLARE_ORIGIN_SECRET = os.environ.get("CLOUDFLARE_ORIGIN_SECRET", "").strip()
CSP_ALLOW_EXTERNAL_FONTS = os.environ.get("CSP_ALLOW_EXTERNAL_FONTS", "0").strip().lower() in ("1", "true", "yes")
DEFAULT_PLC_ALLOWED_CIDRS = "10.70.165.0/24,192.168.208.0/24"

JSON_MAX_BYTES = 512 * 1024
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_ZIP_ENTRIES = 500
MAX_IMG_PIXEL_SIDE = 8192
MAX_IMG_TOTAL_PIXELS = 25_000_000
MAX_CAMPO_TEXTO = 4000
MAX_BUCKETS_MEMORIA = 2000
FECHA_MINIMA = date(2024, 1, 1)

RUTAS_JSON_GRANDES = ("/api/plan-semanal/guardar", "/api/plan-semanal/importar", "/api/reporte/tiempos")
RUTAS_JSON_LISTA_OK = ("/api/plan-semanal/guardar", "/api/plan-semanal/importar")
CAMPOS_BASE64_OK = {"file_base64", "image_base64"}
CAMPOS_NO_AUDITAR = {"file_base64", "image_base64", "password", "csrf_token"}

ROLES_ADMIN = {"admin", "gerencia"}
ROLES_SUPERVISOR = {"admin", "gerencia", "supervisor"}
ROLES_SOLO_ENVOLVEDORA = {"operador", "envolvedora"}

_ENVOLVEDORA_API_PERMITIDAS = {
    ("GET", "/api/envolvedora/estado"),
    ("POST", "/api/envolvedora/ticket"),
    ("POST", "/api/envolvedora/scan"),
    ("GET", "/api/auth/me"),
    ("GET", "/api/auth/csrf"),
}
_ENVOLVEDORA_PAGINAS_PERMITIDAS = {"/envolvedora", "/logout", "/login", "/terminos", "/privacidad"}

_RUTAS_PUBLICAS = {
    "/login",
    "/healthz",
    "/favicon.ico",
    "/api/auth/me",
    "/terminos",
    "/terms",
    "/privacidad",
    "/privacy",
    "/cookies",
}

_RUTAS_CSP_ESTRICTA = {
    "/login",
    "/terminos",
    "/terms",
    "/privacidad",
    "/privacy",
    "/cookies",
}

# (método, regex de ruta, roles permitidos)
_PERMISOS_RAW = [
    ("POST", r"^/api/(simulador/[^/]+|sistema/.+|manual/resembrar)$", ROLES_ADMIN),
    ("POST", r"^/api/sinoptico/plc_prueba/config$", ROLES_ADMIN),
    ("POST", r"^/api/sinoptico/(plc_tags(/importar)?|plc_codigos|simulador/.+|equipo/config(/reset)?)$", ROLES_SUPERVISOR),
    ("DELETE", r"^/api/sinoptico/(plc_tags/\d+|plc_codigos/\d+)$", ROLES_SUPERVISOR),
    ("POST", r"^/api/(plan-semanal/(guardar|importar)|lotes/cambiar|camara/limpiar_turno|tickets/talonarios|jobs/encolar)$", ROLES_SUPERVISOR),
    ("POST", r"^/api/linea/[^/]+/toggle_estado$", ROLES_SUPERVISOR),
    ("GET", r"^/api/(auditoria|telemetria/estado)$", ROLES_SUPERVISOR),
    ("DELETE", r"^/api/manual/corte/\d+$", ROLES_SUPERVISOR),
]
PERMISOS = [(m, re.compile(rx), roles) for m, rx, roles in _PERMISOS_RAW]

_RUTAS_AUDITABLES = re.compile(
    r"^/api/(simulador/|sistema/|manual/resembrar|manual/corte/\d+|plan-semanal/(guardar|importar)|"
    r"lotes/cambiar|camara/limpiar_turno|tickets/talonarios|linea/[^/]+/toggle_estado|linea(2|4|/[^/]+)/formato|"
    r"sinoptico/(plc_prueba/config|plc_tags|plc_codigos|simulador/|equipo/config))"
)

_COMMON_WEAK_PASSWORDS = frozenset({
    "12345678", "123456789", "1234567890", "00000000", "11111111", "87654321",
    "password", "password1", "password123", "qwerty123", "qwertyuiop",
    "admin123", "admin1234", "minalba123", "polar123", "dashboard123", "envasado123",
    "changeme", "letmein123", "welcome1", "abc12345",
})

_BINARY_FORBIDDEN_MAGICS = (
    b"PK\x03\x04",
    b"\x7fELF",
    b"MZ",
    b"%PDF-",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"\x1f\x8b\x08",
)

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

_lock = threading.Lock()
_login_fallos_ip: Dict[str, List[float]] = {}
_login_fallos_user: Dict[str, List[float]] = {}
_ventanas: Dict[Tuple[str, str], deque] = {}


def reset_security_state_for_tests() -> None:
    """Limpia contadores en memoria y caché de autenticación (exclusivo para pruebas)."""
    with _lock:
        _login_fallos_ip.clear()
        _login_fallos_user.clear()
        _ventanas.clear()
    invalidate_user_auth_cache(None)


def _get_cf_origin_secret() -> str:
    return (os.environ.get("CLOUDFLARE_ORIGIN_SECRET") or CLOUDFLARE_ORIGIN_SECRET or "").strip()


def _has_valid_cf_origin_secret() -> bool:
    secret = _get_cf_origin_secret()
    if not secret:
        return False
    supplied = (request.headers.get("X-Origin-Secret") or "").strip()
    return bool(supplied) and secrets.compare_digest(supplied, secret)


def _trust_cloudflare_enabled() -> bool:
    env_val = os.environ.get("TRUST_CLOUDFLARE")
    if env_val is not None:
        return env_val.strip().lower() in ("1", "true", "yes")
    return TRUST_CLOUDFLARE


def _is_https_request() -> bool:
    return bool(request.is_secure or request.headers.get("X-Forwarded-Proto") == "https")


def get_csp_nonce() -> str:
    """Genera y memoriza un nonce criptográfico por petición HTTP."""
    nonce = getattr(g, "csp_nonce", "")
    if not nonce:
        nonce = secrets.token_urlsafe(16)
        g.csp_nonce = nonce
    return nonce


def get_csrf_token() -> str:
    """Devuelve (o inicializa) el token CSRF ligado a la sesión autenticada actual."""
    tok = session.get("csrf_token")
    if not tok or not isinstance(tok, str) or len(tok) < 16:
        tok = secrets.token_urlsafe(24)
        session["csrf_token"] = tok
    return tok


# ── Utilidades de seguridad y validación ─────────────────────────────────────
def ip_cliente() -> str:
    """IP real del cliente sin permitir spoofing de cabeceras cuando no hay proxy confiable."""
    remota = request.remote_addr or "0.0.0.0"
    secret = _get_cf_origin_secret()
    cf_verified = _has_valid_cf_origin_secret() if secret else (remota in ("127.0.0.1", "::1") or TRUST_PROXY_COUNT > 0)
    if (_trust_cloudflare_enabled() or remota in ("127.0.0.1", "::1")) and cf_verified and request.headers.get("Cf-Ray"):
        cf = (request.headers.get("Cf-Connecting-Ip") or "").strip()
        if cf:
            try:
                return str(ipaddress.ip_address(cf))
            except ValueError:
                pass
    try:
        return str(ipaddress.ip_address(remota))
    except ValueError:
        return "0.0.0.0"


def validar_password_segura(password: str, username: str = "", rol: str = "") -> Tuple[bool, Optional[str]]:
    """Valida fortaleza mínima de contraseñas (OWASP ASVS / NIST 800-63B)."""
    pwd = str(password or "")
    rol_norm = str(rol or "").strip().lower()
    min_len = 10 if rol_norm in ROLES_ADMIN else 8
    if len(pwd) < min_len or len(pwd) > 128:
        return False, f"La contraseña debe tener entre {min_len} y 128 caracteres."
    low = pwd.lower()
    if low in _COMMON_WEAK_PASSWORDS or len(set(low)) < 4:
        return False, "Contraseña demasiado débil o común. Usa una combinación más segura."
    uname = str(username or "").strip().lower()
    if uname and (low == uname or (len(uname) >= 4 and uname in low and len(pwd) < 12)):
        return False, "La contraseña no debe coincidir ni contener fácilmente el nombre de usuario."
    classes = sum((
        any(c.islower() for c in pwd),
        any(c.isupper() for c in pwd),
        any(c.isdigit() for c in pwd),
        any(not c.isalnum() for c in pwd),
    ))
    min_classes = 3 if rol_norm in ROLES_ADMIN else 2
    if classes < min_classes:
        return False, (
            "La contraseña debe combinar al menos 3 tipos de caracteres (mayúsculas, minúsculas, números o símbolos)."
            if min_classes == 3
            else "La contraseña debe combinar al menos 2 tipos de caracteres (ej. letras y números)."
        )
    return True, None


def next_url_seguro(destino: str) -> str:
    """Solo permite redirecciones relativas internas (anti open-redirect y control-char bypass)."""
    d = (destino or "").strip()
    if not d or len(d) > 512:
        return "/"
    if any(ord(c) < 32 or ord(c) == 127 for c in d):
        return "/"
    if not d.startswith("/") or d.startswith("//") or "\\" in d or "@" in d.split("?")[0]:
        return "/"
    parsed = urlsplit(d)
    if parsed.scheme or parsed.netloc:
        return "/"
    return d


def csv_safe_cell(val: Any) -> Any:
    """Neutraliza CSV/Excel Formula Injection (CWE-1236) prefijando con apóstrofe celdas peligrosas."""
    if not isinstance(val, str) or not val:
        return val
    stripped = val.lstrip(" ")
    if stripped and stripped[0] in _CSV_FORMULA_PREFIXES:
        return "'" + val
    return val


def validar_fecha_logica(fecha_val: Any) -> Tuple[bool, Optional[str]]:
    """Valida que una fecha tenga formato YYYY-MM-DD y esté en rango operativo (>= 2024 y <= año actual + 1)."""
    if fecha_val is None:
        return True, None
    s = str(fecha_val).strip()
    if not s:
        return True, None
    if len(s) > 10 or not re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return False, "Formato de fecha inválido. Use YYYY-MM-DD."
    try:
        dt = datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return False, "Fecha de calendario inexistente."
    fecha_max = date(datetime.now().year + 1, 12, 31)
    if dt < FECHA_MINIMA or dt > fecha_max:
        return False, f"Fecha fuera de rango operativo permitido ({FECHA_MINIMA.isoformat()} a {fecha_max.isoformat()})."
    return True, None


def validar_archivo_importacion(filename: str, raw_bytes: bytes) -> Tuple[bool, Optional[str]]:
    """Valida extensión, tamaño, magic bytes reales, ZIP bomb (OOXML) y decompression bomb (Pillow)."""
    fname = os.path.basename(filename or "").strip().lower()
    if not fname:
        return False, "Nombre de archivo inválido."
    if not raw_bytes:
        return False, "El archivo enviado está vacío."
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        return False, "El archivo supera el tamaño máximo permitido (15 MB)."

    ext = os.path.splitext(fname)[1]
    if ext == ".xlsx":
        if not raw_bytes.startswith((b"PK\x03\x04", b"PK\x05\x06")):
            return False, "Archivo .xlsx inválido o corrupto (magic bytes inválidos)."
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ZIP_ENTRIES:
                    return False, "Archivo Excel sospechoso: demasiadas entradas internas."
                total_uncompressed = sum(max(0, info.file_size) for info in infos)
                if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                    return False, "Archivo Excel excede el tamaño descomprimido seguro (50 MB)."
                names = {info.filename for info in infos}
                if "[Content_Types].xml" not in names or not any(n.startswith("xl/") for n in names):
                    return False, "Estructura interna de libro Excel inválida."
        except zipfile.BadZipFile:
            return False, "El archivo .xlsx está corrupto o no es un paquete OOXML válido."
        return True, None

    if ext == ".csv":
        if b"\x00" in raw_bytes[:8192]:
            return False, "El archivo CSV contiene bytes nulos binarios no permitidos."
        head = raw_bytes[:16]
        for sig in _BINARY_FORBIDDEN_MAGICS:
            if head.startswith(sig):
                return False, "El archivo CSV contiene datos binarios no permitidos."
        return True, None

    if ext in (".png", ".jpg", ".jpeg", ".webp"):
        if ext == ".png" and not raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            return False, "Firma binaria inválida para imagen PNG."
        if ext in (".jpg", ".jpeg") and not raw_bytes.startswith(b"\xff\xd8\xff"):
            return False, "Firma binaria inválida para imagen JPEG."
        if ext == ".webp" and (len(raw_bytes) < 12 or raw_bytes[:4] != b"RIFF" or raw_bytes[8:12] != b"WEBP"):
            return False, "Firma binaria inválida para imagen WEBP."
        if _PILImage is not None:
            prev_limit = _PILImage.MAX_IMAGE_PIXELS
            try:
                _PILImage.MAX_IMAGE_PIXELS = MAX_IMG_TOTAL_PIXELS
                with _PILImage.open(io.BytesIO(raw_bytes)) as im:
                    w, h = im.size
                    if w <= 0 or h <= 0 or w > MAX_IMG_PIXEL_SIDE or h > MAX_IMG_PIXEL_SIDE or (w * h) > MAX_IMG_TOTAL_PIXELS:
                        return False, "Las dimensiones de la imagen exceden el límite seguro permitido."
                    fmt = (im.format or "").upper()
                    im.verify()
                    if fmt not in ("PNG", "JPEG", "WEBP"):
                        return False, "Formato de imagen no permitido."
            except Exception:
                return False, "Imagen inválida, corrupta o de dimensiones excesivas."
            finally:
                _PILImage.MAX_IMAGE_PIXELS = prev_limit
        return True, None

    return False, "Tipo de archivo no permitido. Solo .xlsx, .csv, .png, .jpg o .webp."


def es_url_externa_segura(url: str) -> Tuple[bool, Optional[str]]:
    """Valida URLs externas contra SSRF bloqueando esquemas inseguros, metadatos e IPs privadas."""
    raw = (url or "").strip()
    if not raw or len(raw) > 2048:
        return False, "URL vacía o demasiado larga."
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        return False, "Esquema de URL no permitido (solo http/https)."
    if parsed.username or parsed.password:
        return False, "Credenciales embebidas en URL no permitidas."
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "Host inválido en URL."
    if host in ("localhost", "metadata.google.internal", "metadata", "169.254.169.254"):
        return False, "Destino interno o de metadatos bloqueado (anti-SSRF)."

    def _ip_prohibida(ip_obj: Any) -> bool:
        return bool(
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        )

    try:
        ip_lit = ipaddress.ip_address(host)
        if _ip_prohibida(ip_lit):
            return False, "Dirección IP privada o reservada bloqueada (anti-SSRF)."
        return True, None
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        for _fam, _type, _proto, _canon, sockaddr in infos:
            ip_resolved = ipaddress.ip_address(sockaddr[0])
            if _ip_prohibida(ip_resolved):
                return False, "El dominio resuelve a una IP interna o reservada (anti-SSRF)."
    except OSError:
        return False, "No se pudo resolver el dominio de destino."
    return True, None


def validar_ip_plc_permitida(ip_str: Any) -> Tuple[bool, Optional[str]]:
    """Valida que la IP de destino PLC sea una IPv4 dentro de las subredes OT autorizadas (anti-SSRF OT)."""
    raw = str(ip_str or "").strip()
    if not raw or len(raw) > 45:
        return False, "Dirección IP de PLC vacía o inválida."
    try:
        ip_obj = ipaddress.IPv4Address(raw)
    except ValueError:
        return False, "La dirección del PLC debe ser una IPv4 literal válida (no se permiten dominios)."

    if (
        ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
        or not ip_obj.is_private
    ):
        return False, "Dirección IP de PLC bloqueada por política de segmentación OT."

    allowed_ips_raw = os.environ.get("PLC_ALLOWED_IPS", "").strip()
    if allowed_ips_raw:
        for item in allowed_ips_raw.split(","):
            cand = item.strip()
            if not cand:
                continue
            try:
                if ip_obj == ipaddress.IPv4Address(cand):
                    return True, None
            except ValueError:
                continue

    allowed_cidrs_raw = os.environ.get("PLC_ALLOWED_CIDRS", DEFAULT_PLC_ALLOWED_CIDRS).strip()
    for cidr in allowed_cidrs_raw.split(","):
        c = cidr.strip()
        if not c:
            continue
        try:
            if ip_obj in ipaddress.IPv4Network(c, strict=False):
                return True, None
        except ValueError:
            continue

    return False, f"La IP {raw} está fuera de las subredes OT autorizadas para lectura PLC."


def _exceso(clave: Tuple[str, str], limite: int, ventana_s: int = 60) -> bool:
    """Registra un evento y devuelve True si supera 'limite' en 'ventana_s'."""
    ahora = time.time()
    with _lock:
        dq = _ventanas.get(clave)
        if dq is None:
            if len(_ventanas) >= 5000:
                for k in [k for k, v in _ventanas.items() if not v or ahora - v[-1] > ventana_s]:
                    _ventanas.pop(k, None)
                while len(_ventanas) >= 5000:
                    _ventanas.pop(next(iter(_ventanas)), None)
            dq = _ventanas[clave] = deque()
        while dq and ahora - dq[0] > ventana_s:
            dq.popleft()
        if len(dq) >= limite:
            return True
        dq.append(ahora)
        return False


def _fallos_recientes(tabla: Dict[str, List[float]], clave: str) -> int:
    ahora = time.time()
    with _lock:
        if len(tabla) > MAX_BUCKETS_MEMORIA:
            for k in [k for k, v in tabla.items() if not v or ahora - v[-1] >= LOGIN_VENTANA_S]:
                tabla.pop(k, None)
        v = [t for t in tabla.get(clave, []) if ahora - t < LOGIN_VENTANA_S]
        if v:
            tabla[clave] = v
        else:
            tabla.pop(clave, None)
        return len(v)


def _registrar_fallo(tabla: Dict[str, List[float]], clave: str) -> None:
    ahora = time.time()
    with _lock:
        if len(tabla) > MAX_BUCKETS_MEMORIA and clave not in tabla:
            for k in [k for k, v in tabla.items() if not v or ahora - v[-1] >= LOGIN_VENTANA_S]:
                tabla.pop(k, None)
            if len(tabla) > MAX_BUCKETS_MEMORIA:
                tabla.pop(next(iter(tabla)), None)
        tabla.setdefault(clave, []).append(ahora)


def _sanear_y_validar(valor: Any, ruta: str = "", clave: str = "", profundidad: int = 0) -> Optional[str]:
    """Neutraliza < y > en textos (anti-XSS) y valida longitudes máximas por campo y fechas."""
    if profundidad > 12:
        return "Profundidad JSON excedida"
    if isinstance(valor, str):
        if clave not in CAMPOS_BASE64_OK and len(valor) > MAX_CAMPO_TEXTO:
            return f"El campo '{clave or 'texto'}' excede el límite de {MAX_CAMPO_TEXTO} caracteres."
        if clave in ("fecha", "fecha_str") and valor.strip():
            ok, msg = validar_fecha_logica(valor)
            if not ok:
                return msg
        elif clave == "timestamp" and valor.strip():
            ts_fecha = valor.strip().split("T")[0].split(" ")[0]
            ok, msg = validar_fecha_logica(ts_fecha)
            if not ok:
                return msg
        return None
    if isinstance(valor, list):
        if len(valor) > 2000:
            return "Lista demasiado grande en la solicitud."
        for i, v in enumerate(valor):
            if isinstance(v, str):
                if len(v) > MAX_CAMPO_TEXTO:
                    return f"Elemento de texto excede {MAX_CAMPO_TEXTO} caracteres."
                valor[i] = v.replace("<", "\u2039").replace(">", "\u203a")
            else:
                err = _sanear_y_validar(v, ruta=ruta, clave=clave, profundidad=profundidad + 1)
                if err:
                    return err
        return None
    if isinstance(valor, dict):
        if len(valor) > 500:
            return "Demasiados campos en el objeto JSON."
        for k in list(valor.keys()):
            v = valor[k]
            err = _sanear_y_validar(v, ruta=ruta, clave=str(k), profundidad=profundidad + 1)
            if err:
                return err
            if isinstance(v, str) and str(k) not in CAMPOS_BASE64_OK:
                valor[k] = v.replace("<", "\u2039").replace(">", "\u203a")
        return None
    return None


def _extraer_linea_objetivo(ruta: str, data: Any = None) -> Optional[str]:
    """Detecta si la petición apunta explícitamente a una línea (L1..L4) para control de alcance."""
    m = re.match(r"^/(?:linea|api/linea|api/sistema/limpiar-linea)/([^/]+)", ruta)
    if m:
        raw = m.group(1).strip().upper()
        if raw in ("1", "2", "3", "4"):
            return "L" + raw
        if raw in ("L1", "L2", "L3", "L4"):
            return raw
    if ruta == "/api/linea2/formato":
        return "L2"
    if ruta == "/api/linea4/formato":
        return "L4"
    lin_q = request.args.get("linea")
    if lin_q:
        raw = lin_q.strip().upper()
        if raw in ("1", "2", "3", "4"):
            return "L" + raw
        if raw in ("L1", "L2", "L3", "L4"):
            return raw
    if isinstance(data, dict) and data.get("linea"):
        raw = str(data.get("linea")).strip().upper()
        if raw in ("1", "2", "3", "4"):
            return "L" + raw
        if raw in ("L1", "L2", "L3", "L4"):
            return raw
    return None


def _sesion_vigente() -> Optional[Dict[str, Any]]:
    """Valida expiración absoluta, inactividad, usuario activo, session_version y rotación de SID."""
    u = session.get("user")
    ts = session.get("login_ts")
    if not u or not isinstance(ts, (int, float)):
        return None
    now = time.time()
    if now - ts > SESION_MAX_S or ts > now + 60:
        session.clear()
        return None
    last_seen = session.get("last_seen", ts)
    if isinstance(last_seen, (int, float)) and (now - last_seen > SESION_INACTIVA_S):
        session.clear()
        return None

    uid = u.get("id")
    if uid is None:
        session.clear()
        return None
    live_user = get_user_auth_state(uid)
    if not live_user or not int(live_user.get("activo") or 0):
        session.clear()
        return None
    sess_sv = session.get("sv")
    live_sv = int(live_user.get("session_version") or 1)
    if sess_sv is None or int(sess_sv) != live_sv:
        session.clear()
        return None

    # Sincronización en caliente de rol, nombre y línea asignada
    if (
        u.get("rol") != live_user.get("rol")
        or u.get("nombre") != live_user.get("nombre")
        or u.get("linea_asignada") != live_user.get("linea_asignada")
    ):
        u = dict(u)
        u["rol"] = live_user["rol"]
        u["nombre"] = live_user["nombre"]
        u["cargo"] = live_user.get("cargo", "")
        u["linea_asignada"] = live_user.get("linea_asignada", "TODAS")
        session["user"] = u
        session.modified = True

    rotated_at = session.get("rotated_at", ts)
    if not isinstance(rotated_at, (int, float)) or (now - rotated_at >= SESION_ROTACION_S) or not session.get("sid"):
        session["sid"] = secrets.token_urlsafe(16)
        session["rotated_at"] = int(now)
        session["last_seen"] = int(now)
        session.modified = True
    elif not isinstance(last_seen, (int, float)) or (now - last_seen >= 60):
        session["last_seen"] = int(now)
        session.modified = True
    return u


class _SesionSegura(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        try:
            return _is_https_request()
        except RuntimeError:
            return False


# ── Inicialización ───────────────────────────────────────────────────────────
def init_seguridad(app) -> None:
    if TRUST_PROXY_COUNT > 0:
        app.wsgi_app = ProxyFix(
            app.wsgi_app,
            x_for=TRUST_PROXY_COUNT,
            x_proto=TRUST_PROXY_COUNT,
            x_host=TRUST_PROXY_COUNT,
        )
    app.session_interface = _SesionSegura()
    app.config["SESSION_COOKIE_NAME"] = "dashboard_session"
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_PATH"] = "/"
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(seconds=SESION_MAX_S)
    app.config["SESSION_REFRESH_EACH_REQUEST"] = False
    app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024

    raw_origins = os.environ.get("DASHBOARD_ORIGENES_PERMITIDOS", "") or os.environ.get("ORIGENES_PERMITIDOS", "")
    origenes = [o.strip() for o in raw_origins.split(",") if o.strip() and o.strip() != "*"]
    if origenes:
        CORS(
            app,
            origins=origenes,
            supports_credentials=True,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Content-Type", "X-CSRF-Token", "X-Idempotency-Key"],
        )

    @app.context_processor
    def _inyectar_contexto_seguridad():
        return {"csp_nonce": get_csp_nonce()}

    @app.before_request
    def _control_acceso():
        p = request.path
        metodo = request.method

        # -1) Protección de origen detrás de Cloudflare (evita acceso directo al origen cuando se configura secreto)
        if _get_cf_origin_secret() and p != "/healthz":
            if not _has_valid_cf_origin_secret():
                raw_ip = request.remote_addr or "0.0.0.0"
                registrar_auditoria(
                    "ORIGIN_DIRECTO_BLOQUEADO",
                    ip=raw_ip,
                    ruta=p,
                    metodo=metodo,
                    detalle="Falta o no coincide X-Origin-Secret de Cloudflare",
                )
                return jsonify({"error": "Acceso directo al origen no permitido."}), 403

        ip = ip_cliente()

        # 0) Fetch Metadata (Resource Isolation) antes de auth para evitar fugas de estado/temporización
        sec_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        sec_mode = (request.headers.get("Sec-Fetch-Mode") or "").strip().lower()
        sec_dest = (request.headers.get("Sec-Fetch-Dest") or "").strip().lower()
        origin = request.headers.get("Origin")
        referer = request.headers.get("Referer")

        if sec_site == "cross-site":
            origin_ok = bool(origin and origin in origenes)
            is_safe_nav = (
                metodo in ("GET", "HEAD")
                and sec_mode == "navigate"
                and sec_dest not in ("object", "embed")
                and not p.startswith("/api/")
            )
            if not origin_ok and not is_safe_nav:
                registrar_auditoria("CSRF_SEC_FETCH_BLOQUEADO", ip=ip, ruta=p, metodo=metodo, detalle=f"Sec-Fetch-Site={sec_site}")
                return jsonify({"error": "Solicitud cross-site bloqueada por política de aislamiento."}), 403

        # 1) Anti-CSRF por verificación estricta de Origin/Referer en mutaciones (bloquea Origin: null)
        if metodo in ("POST", "PUT", "PATCH", "DELETE"):
            if origin:
                if origin == "null" or (urlparse(origin).netloc != request.host and origin not in origenes):
                    registrar_auditoria("CSRF_ORIGEN_BLOQUEADO", ip=ip, ruta=p, metodo=metodo, detalle=f"Origin={origin}")
                    return jsonify({"error": "Origen no autorizado"}), 403
            elif referer:
                ref_host = urlparse(referer).netloc
                if ref_host and ref_host != request.host and not any(urlparse(o).netloc == ref_host for o in origenes):
                    registrar_auditoria("CSRF_REFERER_BLOQUEADO", ip=ip, ruta=p, metodo=metodo, detalle=f"Referer={referer}")
                    return jsonify({"error": "Origen de referencia no autorizado"}), 403

        libre = p in _RUTAS_PUBLICAS or (p.startswith("/static/") and "live_camera" not in p)

        # 2) Rate limiting por IP para la API
        if p.startswith("/api/") and _exceso(("ip", ip), API_MAX_POR_MIN_IP):
            r = jsonify({"error": "Demasiadas solicitudes. Intente en un momento."})
            r.status_code = 429
            r.headers["Retry-After"] = "30"
            return r

        # 3) Login obligatorio (sesión máx. 2 h + inactividad + revocación + rotación)
        usuario = _sesion_vigente()
        if not usuario:
            if libre:
                return None
            if p.startswith("/api/"):
                return jsonify({"error": "Sesión requerida o vencida", "login": "/login"}), 401
            destino = request.full_path.rstrip("?")
            return redirect(url_for("login", next=destino))

        # 3b) Verificación estricta de token CSRF en mutaciones autenticadas
        if metodo in ("POST", "PUT", "PATCH", "DELETE") and p != "/login":
            expected_csrf = get_csrf_token()
            supplied_csrf = (
                request.headers.get("X-CSRF-Token")
                or request.form.get("csrf_token")
                or ""
            ).strip()
            if not supplied_csrf or not secrets.compare_digest(supplied_csrf, expected_csrf):
                registrar_auditoria(
                    "CSRF_TOKEN_INVALIDO",
                    usuario=str(usuario.get("username") or ""),
                    rol=str(usuario.get("rol") or ""),
                    ip=ip,
                    ruta=p,
                    metodo=metodo,
                    detalle="Falta o no coincide X-CSRF-Token",
                )
                return jsonify({"error": "Token CSRF inválido o ausente."}), 403

        # 4) Rate limiting por usuario
        uid = str(usuario.get("id"))
        uname = str(usuario.get("username") or uid)
        rol = str(usuario.get("rol") or "").lower()
        if p.startswith("/api/"):
            if _exceso(("u", uid), API_MAX_POR_MIN_USUARIO):
                return jsonify({"error": "Demasiadas solicitudes del usuario."}), 429
            if metodo != "GET" and _exceso(("w", uid), ESCRITURAS_MAX_POR_MIN_USUARIO):
                return jsonify({"error": "Demasiadas operaciones de escritura. Espere un momento."}), 429

        # 5) Validación estricta de parámetro fecha en query string (anti-fechas ilógicas como 1900)
        q_fecha = request.args.get("fecha")
        if q_fecha:
            ok_f, msg_f = validar_fecha_logica(q_fecha)
            if not ok_f:
                return jsonify({"success": False, "error": msg_f}), 400

        # 5b) Aislamiento estricto para usuarios de Envolvedora (solo módulo /envolvedora y subida/edición de cortes)
        if rol in ROLES_SOLO_ENVOLVEDORA:
            if p.startswith("/api/"):
                es_edicion_corte = metodo in ("GET", "PUT") and bool(re.match(r"^/api/manual/corte/\d+$", p))
                if (metodo, p) not in _ENVOLVEDORA_API_PERMITIDAS and not es_edicion_corte:
                    registrar_auditoria("ACCESO_DENEGADO_403", usuario=uname, rol=rol, ip=ip, ruta=p, metodo=metodo, detalle="Usuario restringido solo a Envolvedora")
                    return jsonify({"success": False, "error": "Su usuario solo tiene permiso para registrar cortes en el módulo de Envolvedora."}), 403
            elif p not in _ENVOLVEDORA_PAGINAS_PERMITIDAS and not p.startswith("/static/"):
                return redirect("/envolvedora")

        # 6) Permisos por rol (servidor)
        for m, rx, roles in PERMISOS:
            if m == metodo and rx.match(p) and rol not in roles:
                registrar_auditoria("ACCESO_DENEGADO_403", usuario=uname, rol=rol, ip=ip, ruta=p, metodo=metodo, detalle="Rol insuficiente")
                return jsonify({"error": f"Su rol ({rol or 'sin rol'}) no tiene permiso para esta acción."}), 403

        # 7) Validación y saneamiento de JSON + control de alcance por línea asignada (anti-IDOR)
        data = None
        if metodo in ("POST", "PUT", "PATCH") and not (request.mimetype or "").startswith("multipart/"):
            cl = request.content_length or 0
            if cl and p not in RUTAS_JSON_GRANDES and cl > JSON_MAX_BYTES:
                return jsonify({"error": "Solicitud demasiado grande"}), 413
            if cl and (request.is_json or p in RUTAS_JSON_LISTA_OK):
                data = request.get_json(force=True, silent=True)
                if data is not None:
                    if not isinstance(data, dict) and p not in RUTAS_JSON_LISTA_OK:
                        return jsonify({"error": "El cuerpo debe ser un objeto JSON"}), 400
                    err_val = _sanear_y_validar(data, ruta=p)
                    if err_val:
                        return jsonify({"success": False, "error": err_val}), 400

        linea_asig = str(usuario.get("linea_asignada") or "TODAS").strip().upper()
        if linea_asig in ("L1", "L2", "L3", "L4"):
            linea_obj = _extraer_linea_objetivo(p, data=data)
            if linea_obj and linea_obj != linea_asig:
                registrar_auditoria("IDOR_LINEA_BLOQUEADA", usuario=uname, rol=rol, ip=ip, ruta=p, metodo=metodo, detalle=f"asignada={linea_asig} solicitada={linea_obj}")
                if p.startswith("/api/"):
                    return jsonify({"error": f"Usuario restringido a {linea_asig}; sin acceso a {linea_obj}."}), 403
                return redirect(url_for("index", linea_id=linea_asig))

        # 8) Auditoría persistente de acciones críticas (jamás registrar contraseñas ni binarios)
        if metodo in ("POST", "DELETE") and _RUTAS_AUDITABLES.match(p):
            resumen = ""
            if isinstance(data, dict):
                resumen = ", ".join(f"{k}={str(v)[:120]}" for k, v in list(data.items())[:12] if k not in CAMPOS_NO_AUDITAR)
            registrar_auditoria("ACCION_CRITICA", usuario=uname, rol=rol, ip=ip, ruta=p, metodo=metodo, detalle=resumen)
        return None

    @app.after_request
    def _cabeceras_seguridad(response):
        p = request.path
        es_estricta = p in _RUTAS_CSP_ESTRICTA
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), geolocation=(), microphone=(), payment=(), usb=()"
            if es_estricta
            else "geolocation=(), microphone=(), accelerometer=(), payment=(), usb=(), camera=(self)",
        )
        response.headers.setdefault(
            "Cross-Origin-Opener-Policy",
            "same-origin" if es_estricta else "same-origin-allow-popups",
        )
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        response.vary.add("Sec-Fetch-Dest")
        response.vary.add("Sec-Fetch-Mode")
        response.vary.add("Sec-Fetch-Site")

        if "Content-Security-Policy" not in response.headers:
            ctype = (response.mimetype or "").lower()
            if ctype == "application/json":
                response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
            elif es_estricta:
                nonce = get_csp_nonce()
                response.headers["Content-Security-Policy"] = (
                    f"default-src 'self'; "
                    f"script-src 'self' 'nonce-{nonce}'; "
                    f"style-src 'self' 'unsafe-inline'; "
                    f"font-src 'self'; "
                    f"img-src 'self' data: blob:; "
                    f"connect-src 'self'; "
                    f"object-src 'none'; "
                    f"base-uri 'none'; "
                    f"frame-ancestors 'self'; "
                    f"form-action 'self'"
                )
            else:
                allow_ext_fonts = (
                    os.environ.get("CSP_ALLOW_EXTERNAL_FONTS", "1" if CSP_ALLOW_EXTERNAL_FONTS else "0")
                    .strip()
                    .lower()
                    in ("1", "true", "yes")
                )
                style_fonts = " https://fonts.googleapis.com" if allow_ext_fonts else ""
                font_fonts = " https://fonts.gstatic.com" if allow_ext_fonts else ""
                response.headers["Content-Security-Policy"] = (
                    f"default-src 'self'; "
                    f"script-src 'self' 'unsafe-inline'; "
                    f"style-src 'self' 'unsafe-inline'{style_fonts}; "
                    f"font-src 'self'{font_fonts} data:; "
                    f"img-src 'self' data: blob:; "
                    f"connect-src 'self'; "
                    f"object-src 'none'; "
                    f"base-uri 'none'; "
                    f"frame-ancestors 'self'; "
                    f"form-action 'self'"
                )

        if p == "/login":
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"

        if _is_https_request():
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    @app.errorhandler(ValueError)
    def _valor_invalido(e):
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": "Parámetro inválido"}), 400
        raise e

    def _render_login(error: Optional[str], next_url: str, status: int = 200, sin_usuarios: bool = False):
        login_csrf = session.get("login_csrf_token")
        if not login_csrf or status == 403:
            login_csrf = secrets.token_urlsafe(24)
            session["login_csrf_token"] = login_csrf
        return (
            render_template(
                "login.html",
                error=error,
                next_url=next_url,
                sin_usuarios=sin_usuarios,
                csrf_token=login_csrf,
                csp_nonce=get_csp_nonce(),
            ),
            status,
        )

    # ── Rutas de autenticación ───────────────────────────────────────────────
    @app.route("/login", methods=["GET", "POST"])
    def login():
        next_url = next_url_seguro(request.form.get("next") or request.args.get("next") or "/")
        if request.method == "POST":
            ip = ip_cliente()
            expected_login_csrf = session.get("login_csrf_token")
            supplied_login_csrf = (request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or "").strip()
            if not expected_login_csrf or not supplied_login_csrf or not secrets.compare_digest(supplied_login_csrf, str(expected_login_csrf)):
                registrar_auditoria("LOGIN_CSRF_FAIL", ip=ip, ruta="/login", metodo="POST", detalle="Token CSRF ausente o inválido en login")
                return _render_login("Sesión de formulario expirada. Intenta nuevamente.", next_url, status=403)

            username = request.form.get("username", "").strip()
            password = request.form.get("password", "").strip()
            if not username or not password:
                return _render_login("Debes ingresar usuario y contraseña.", next_url, status=400)
            if len(username) > 64 or len(password) > 128:
                return _render_login("Longitud de credenciales no permitida.", next_url, status=400)

            ukey = username.lower()[:64]
            if (
                _fallos_recientes(_login_fallos_ip, ip) >= LOGIN_MAX_FALLOS_IP
                or _fallos_recientes(_login_fallos_user, ukey) >= LOGIN_MAX_FALLOS_USUARIO
            ):
                registrar_auditoria("LOGIN_BLOCKED", usuario=ukey, ip=ip, ruta="/login", metodo="POST", detalle="Exceso de intentos fallidos")
                return _render_login("Demasiados intentos fallidos. Espera unos minutos e intenta de nuevo.", next_url, status=429)

            u = verificar_usuario(username, password)
            if u:
                with _lock:
                    _login_fallos_ip.pop(ip, None)
                    _login_fallos_user.pop(ukey, None)
                now_ts = int(time.time())
                sv = int(u.pop("session_version", 1) or 1)
                session.clear()
                session.permanent = True
                session["user"] = u
                session["sv"] = sv
                session["sid"] = secrets.token_urlsafe(16)
                session["csrf_token"] = secrets.token_urlsafe(24)
                session["login_ts"] = now_ts
                session["last_seen"] = now_ts
                session["rotated_at"] = now_ts
                registrar_auditoria("LOGIN_OK", usuario=u.get("username"), rol=u.get("rol"), ip=ip, ruta="/login", metodo="POST", detalle=f"next={next_url}")
                if str(u.get("rol") or "").lower() in ROLES_SOLO_ENVOLVEDORA:
                    return redirect("/envolvedora")
                return redirect(next_url)

            _registrar_fallo(_login_fallos_ip, ip)
            _registrar_fallo(_login_fallos_user, ukey)
            registrar_auditoria("LOGIN_FAIL", usuario=ukey, ip=ip, ruta="/login", metodo="POST", detalle="Credenciales inválidas")
            return _render_login("Credenciales incorrectas. Verifica usuario y contraseña.", next_url, status=401)

        if _sesion_vigente():
            u_act = session.get("user") or {}
            if str(u_act.get("rol") or "").lower() in ROLES_SOLO_ENVOLVEDORA:
                return redirect("/envolvedora")
            return redirect(next_url)
        sin_usuarios = contar_usuarios() == 0
        session["login_csrf_token"] = secrets.token_urlsafe(24)
        return _render_login(None, next_url, status=200, sin_usuarios=sin_usuarios)

    @app.route("/logout", methods=["POST"])
    def logout():
        u = session.get("user") or {}
        if u:
            registrar_auditoria("LOGOUT", usuario=u.get("username"), rol=u.get("rol"), ip=ip_cliente(), ruta="/logout", metodo=request.method, detalle="Cierre de sesión explícito")
            uid = u.get("id")
            if uid is not None:
                bump_user_session_version(uid)
        session.clear()
        resp = redirect(url_for("login"))
        resp.delete_cookie(
            current_app.config.get("SESSION_COOKIE_NAME", "dashboard_session"),
            path=current_app.config.get("SESSION_COOKIE_PATH", "/"),
            httponly=True,
            samesite="Lax",
            secure=_is_https_request(),
        )
        resp.headers["Clear-Site-Data"] = '"cookies", "storage", "cache"'
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    @app.route("/api/auth/me", methods=["GET"])
    def api_auth_me():
        u = _sesion_vigente()
        if u:
            restante = max(0, int(SESION_MAX_S - (time.time() - session.get("login_ts", 0))))
            return jsonify({
                "authenticated": True,
                "user": u,
                "expira_en_s": restante,
                "csrf_token": get_csrf_token(),
            })
        return jsonify({"authenticated": False, "user": None})

    @app.route("/healthz", methods=["GET"])
    def healthz():
        return jsonify({"status": "ok"})
