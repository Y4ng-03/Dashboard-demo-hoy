"""
plc_symbols.py — Importa nombres de variables de los DB del PLC desde la fuente exportada de STEP 7
(archivos .awl / .scl / .txt / .db con DATA_BLOCK ... STRUCT ... END_STRUCT).

Un S7-300 NO guarda nombres de variables dentro de la CPU: solo bytes. Los nombres viven en el proyecto
de STEP 7. Por eso se exportan UNA sola vez ("Generar fuente" del DB) y este módulo calcula solo los
offsets (reglas de alineación S7) y registra nombre, tipo, comentario y rol de cada variable.

Carpetas vigiladas (se importan solas cuando el archivo es nuevo o cambia):
  - <proyecto>/data/plc_symbols/
  - <carpeta de la BD activa>/plc_symbols/
"""
import os
import re
import threading
import time
from pathlib import Path

_TAM = {
    "BOOL": None, "BYTE": 1, "CHAR": 1, "INT": 2, "WORD": 2, "DINT": 4, "DWORD": 4, "REAL": 4,
    "TIME": 4, "S5TIME": 2, "DATE": 2, "TIME_OF_DAY": 4, "TOD": 4, "DATE_AND_TIME": 8, "DT": 8,
}
_TIPO_TAG = {
    "BOOL": "BOOL", "BYTE": "BYTE", "CHAR": "BYTE", "INT": "INT", "WORD": "UINT", "DINT": "DINT",
    "DWORD": "DINT", "REAL": "REAL", "TIME": "DINT", "S5TIME": "INT", "DATE": "INT",
    "TIME_OF_DAY": "DINT", "TOD": "DINT",
}
_RE_ALARMA = re.compile(r"(falla|fallo|alarm|fault|error|emerg|paro|trip|avis|warn|bloque|atasc|sobrecarg|disparo)", re.I)
_RE_MIEMBRO = re.compile(r"^\s*([A-Za-z_\u00c0-\u00ff][\w\u00c0-\u00ff]*)\s*:\s*(.+?)\s*(?::=\s*[^;]*)?;\s*(?://\s*(.*))?$")
MAX_ELEMENTOS_ARRAY = 512

_lock = threading.Lock()
_vistos = {}
_ultimo_chequeo = 0.0


def parsear_fuente_db(texto: str, db_por_defecto: int = None) -> list:
    """Convierte la fuente de uno o varios DATA_BLOCK en registros {nombre, db_numero, byte_offset, ...}."""
    registros = []
    db_num = db_por_defecto
    off, bit = 0, 0
    pila = []
    en_datos = False

    def alinear_par():
        nonlocal off, bit
        if bit > 0:
            off += 1
            bit = 0
        if off % 2:
            off += 1

    def avanzar_bytes(n):
        nonlocal off, bit
        if bit > 0:
            off += 1
            bit = 0
        off += n

    for linea in (texto or "").splitlines():
        crudo = linea.strip()
        if not crudo:
            continue
        m_db = re.match(r'^DATA_BLOCK\s+(?:DB\s*(\d+)|"[^"]*")', crudo, re.I)
        if m_db:
            if m_db.group(1):
                db_num = int(m_db.group(1))
            off, bit, pila, en_datos = 0, 0, [], False
            continue
        if re.match(r"^BEGIN\b", crudo, re.I):
            en_datos = True
            continue
        if re.match(r"^END_DATA_BLOCK", crudo, re.I):
            en_datos = False
            continue
        if en_datos or db_num is None:
            continue
        if re.match(r"^END_STRUCT", crudo, re.I):
            if pila:
                pila.pop()
            alinear_par()
            continue
        if re.match(r"^STRUCT\b", crudo, re.I):
            alinear_par()
            pila.append(None)
            continue
        m = _RE_MIEMBRO.match(linea)
        if not m:
            continue
        nombre, tipo_raw, coment = m.group(1), m.group(2).strip(), (m.group(3) or "").strip()
        tipo_u = tipo_raw.upper()
        prefijo = ".".join([p for p in pila if p] + [nombre])

        if tipo_u.startswith("STRUCT"):
            alinear_par()
            pila.append(nombre)
            continue

        cantidad = 1
        m_arr = re.match(r"^ARRAY\s*\[([^\]]+)\]\s*OF\s+(.+)$", tipo_u)
        if m_arr:
            for rango in m_arr.group(1).split(","):
                m_r = re.match(r"\s*(-?\d+)\s*\.\.\s*(-?\d+)\s*", rango)
                if m_r:
                    cantidad *= max(1, int(m_r.group(2)) - int(m_r.group(1)) + 1)
            base = m_arr.group(2).strip().rstrip(";").strip()
            ini_idx = 0
            m_i = re.match(r"\s*(-?\d+)\s*\.\.", m_arr.group(1))
            if m_i:
                ini_idx = int(m_i.group(1))
        else:
            base, ini_idx = tipo_u.rstrip(";").strip(), 0

        base_n = re.sub(r"\s+", "", base) if base.startswith("STRING") else base.split()[0]
        if base_n.startswith("STRING"):
            m_s = re.match(r"STRING\[(\d+)\]", base_n)
            tam_s = (int(m_s.group(1)) if m_s else 254) + 2
            alinear_par()
            avanzar_bytes(tam_s * cantidad)
            continue
        if base_n not in _TAM:
            # Tipo no soportado (UDT, STRUCT en array, etc.): no se puede calcular el tamaño con certeza
            continue

        es_array = bool(m_arr)
        if base_n == "BOOL":
            if es_array:
                alinear_par()
            for i in range(cantidad):
                if bit == 8:
                    off, bit = off + 1, 0
                if cantidad <= MAX_ELEMENTOS_ARRAY:
                    nom = f"{prefijo}[{ini_idx + i}]" if es_array else prefijo
                    registros.append(_registro(db_num, nom, off, bit, "BOOL", coment))
                bit += 1
            if es_array:
                alinear_par()
        else:
            tam = _TAM[base_n]
            if tam > 1 or es_array:
                alinear_par()
            elif bit > 0:
                off, bit = off + 1, 0
            for i in range(cantidad):
                if cantidad <= MAX_ELEMENTOS_ARRAY:
                    nom = f"{prefijo}[{ini_idx + i}]" if es_array else prefijo
                    registros.append(_registro(db_num, nom, off, None, _TIPO_TAG.get(base_n, "INT"), coment))
                off += tam
    return registros


def _inferir_rol_simbolo(nombre: str, coment: str, tipo: str) -> str:
    txt = f"{nombre} {coment}".lower()
    es_bool = (tipo == "BOOL")
    if es_bool and _RE_ALARMA.search(txt):
        return "alarma"
    if re.search(r"\bcip\b", txt) or any(k in txt for k in ("lavado", "enjuague", "recircul", "sosa", "soda", "acido", "sanitiz", "quimic")):
        if es_bool:
            if any(k in txt for k in ("fin", "complet", "realizado", "hecho", "ok", "termin", "done")):
                return "cip_completado"
            if any(k in txt for k in ("activo", "curso", "proceso", "marcha", "modo_cip", "en_cip", "run", "ejecut")):
                return "cip_en_proceso"
            return "cip_paso"
        if any(k in txt for k in ("temp", "grados")):
            return "cip_temp"
        if any(k in txt for k in ("conduct", "ms", "concentr", "sosa", "soda", "acido")):
            return "cip_conductividad"
        if any(k in txt for k in ("tiemp", "seg", "min", "durac", "timer")):
            return "cip_tiempo"
        if any(k in txt for k in ("paso", "fase", "etapa", "step", "estado")):
            return "cip_paso"
    if any(k in txt for k in ("agua", "water", "caudal", "litro", "totalizador", "osmosis", "tanque_agua")):
        if any(k in txt for k in ("total", "acum", "consumo", "litro", "m3")):
            return "agua_total"
        if any(k in txt for k in ("flujo", "caudal", "flow")):
            return "agua_flujo"
        if any(k in txt for k in ("nivel", "level", "tanque")):
            return "agua_nivel"
        if any(k in txt for k in ("pres", "bar")):
            return "agua_presion"
        if any(k in txt for k in ("temp", "grados")):
            return "agua_temp"
    return "otro"


def _registro(db_num, nombre, off, bit, tipo, coment):
    es_bool = tipo == "BOOL"
    return {
        "nombre": f"DB{db_num}_{nombre}",
        "db_numero": db_num,
        "byte_offset": off,
        "bit_offset": bit if es_bool else None,
        "tipo": tipo,
        "rol": _inferir_rol_simbolo(nombre, coment, tipo),
        "descripcion": coment or nombre,
    }


def _decodificar(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("latin-1", errors="replace")


def importar_fuente_texto(texto: str, db_por_defecto: int = None, linea_default: str = None, equipo_default: str = None) -> dict:
    from db import importar_plc_tags_masivo
    regs = parsear_fuente_db(texto, db_por_defecto)
    res = importar_plc_tags_masivo(regs, linea_default=linea_default, equipo_default=equipo_default) if regs else {"tags_importados": 0, "codigos_importados": 0}
    res["variables_detectadas"] = len(regs)
    res["dbs"] = sorted({r["db_numero"] for r in regs})
    return res


def carpetas_vigiladas() -> list:
    carpetas = [Path(__file__).parent.parent / "data" / "plc_symbols"]
    try:
        from db import DB_PATH
        carpetas.append(Path(DB_PATH).parent / "plc_symbols")
    except Exception:
        pass
    vistas, out = set(), []
    for c in carpetas:
        k = str(c.resolve())
        if k not in vistas:
            vistas.add(k)
            out.append(c)
    return out


def autoimportar(forzar: bool = False) -> dict:
    """Importa solos los archivos nuevos o modificados en las carpetas vigiladas (máx. cada 20 s)."""
    global _ultimo_chequeo
    ahora = time.time()
    if not forzar and (ahora - _ultimo_chequeo) < 20.0:
        return {}
    with _lock:
        _ultimo_chequeo = ahora
        resumen = {}
        for carpeta in carpetas_vigiladas():
            try:
                carpeta.mkdir(parents=True, exist_ok=True)
                for f in carpeta.rglob("*"):
                    if not f.is_file() or f.suffix.lower() not in (".awl", ".scl", ".txt", ".db", ".src"):
                        continue
                    firma = (f.stat().st_mtime, f.stat().st_size)
                    if _vistos.get(str(f)) == firma:
                        continue
                    _vistos[str(f)] = firma
                    mm = re.search(r"(?:^|[^0-9])DB\s*[_-]?(\d+)", f.stem, re.I)
                    resumen[f.name] = importar_fuente_texto(
                        _decodificar(f.read_bytes()[:2_000_000]), int(mm.group(1)) if mm else None
                    )
            except Exception as e:
                resumen[str(carpeta)] = {"error": str(e)[:120]}
        return resumen
