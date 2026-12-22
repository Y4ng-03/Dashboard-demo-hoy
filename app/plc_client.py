"""
plc_client.py — Módulo SCADA / PLC Siemens S7-300 (Snap7) + Simulador de 4 Líneas
Planta Minalba (RP06) · Empresas Polar

Características:
- Lectura 100% SOLO LECTURA del PLC de pruebas real (CPU 313C + CP 343-1 en 192.168.208.69, Rack 0, Slot 2)
  mediante python-snap7: info CPU, estado RUN/STOP, bloques cargados, Entradas (I), Salidas (Q),
  Marcas (M) y Data Block (DB) configurable.
- Topología oficial de las 4 Líneas de Envasado (L1, L2, L3, L4) con sus equipos, módulos CP,
  switches, IPs reales y velocidades nominales cargadas desde SQLite (db.get_config_lineas_frontend).
- Simulador realista en tiempo real con efecto cascada (RUN / PARADA / FALLA / ESPERA),
  inyección de fallas para demostraciones y plantilla de tramas S7 (DB1).
"""

import math
import re
import socket
import struct
import time
import random
import threading
from datetime import datetime
from collections import deque

try:
    import snap7
    from snap7.type import Area, Block
    SNAP7_DISPONIBLE = True
except Exception:
    snap7 = None
    Area = None
    Block = None
    SNAP7_DISPONIBLE = False

from db import (
    get_config_lineas_frontend,
    registrar_corte,
    registrar_parada,
    verificar_y_cerrar_parada_abierta,
    turno_actual,
    contar_datos_simulacion_sinoptico,
    limpiar_datos_simulacion_sinoptico,
    get_config_equipos_sinoptico,
    guardar_config_equipo_sinoptico,
    restablecer_config_equipo_sinoptico,
    get_plc_tags,
    get_plc_codigos_parada,
    abrir_parada_plc,
    cerrar_parada_plc,
    get_paradas_plc_recientes,
    abrir_ciclo_cip_plc,
    actualizar_ciclo_cip_plc,
    cerrar_ciclo_cip_plc,
    registrar_ciclo_cip_completado_plc,
    get_ciclos_cip_plc,
    get_hora_arranque_teorica_plan,
)


# ══════════════════════════════════════════════════════════════════════════════
# TOPOLOGÍA OFICIAL DE LAS 4 LÍNEAS DE ENVASADO (INVENTARIO SCADA PLANTA)
# ══════════════════════════════════════════════════════════════════════════════

TOPOLOGIA_PLANTAS = {
    "L1": {
        "nombre_area": "ENVASADO LÍNEA 1",
        "formato_default": "355 ml",
        "equipos": [
            {
                "id": "l1_despaletizador",
                "nombre": "Despaletizador",
                "rol": "alimentacion",
                "factor_nominal": 1.10,
                "unidad_nativa": "bpm",
                "etiqueta_curva_v": "Alimentación · +10%",
                "cp": "CP 343-1",
                "switch": "No posee",
                "ip": "10.70.165.24",
                "mascara": "255.255.255.0",
                "rack": 0,
                "slot": 2,
                "protocolo": "S7-300 (TCP 102)",
                "tiene_ethernet": True,
                "respaldo": "SI",
                "observaciones": "PLC Siemens S7-300 con módulo CP 343-1"
            },
            {
                "id": "l1_llenadora",
                "nombre": "Llenadora",
                "rol": "critico",
                "factor_nominal": 1.00,
                "unidad_nativa": "cj/h",
                "etiqueta_curva_v": "Maestro · 100%",
                "cp": "No posee",
                "switch": "Weidmuller (3 in disp.)",
                "ip": None,
                "mascara": None,
                "rack": 0,
                "slot": 2,
                "protocolo": "Sin CP Ethernet",
                "tiene_ethernet": False,
                "respaldo": "SI",
                "observaciones": "Switch Weidmuller con 3 puertos disponibles; sin CP Ethernet instalado"
            },
            {
                "id": "l1_empaquetadora",
                "nombre": "Empaquetadora",
                "rol": "critico",
                "tiene_horno": True,
                "factor_nominal": 1.08,
                "unidad_nativa": "paq/min",
                "etiqueta_curva_v": "Empaque · +8%",
                "cp": "No posee",
                "switch": "No posee",
                "ip": None,
                "mascara": None,
                "rack": 0,
                "slot": 2,
                "protocolo": "Sin CP Ethernet",
                "tiene_ethernet": False,
                "respaldo": "SI",
                "observaciones": "Requiere módulo Ethernet o pasarela para lectura directa"
            },
            {
                "id": "l1_transporte",
                "nombre": "Transporte Botellas / Paquetes",
                "rol": "transporte",
                "factor_nominal": 1.15,
                "unidad_nativa": "bpm",
                "etiqueta_curva_v": "Transporte · +15%",
                "cp": "CP 343-1",
                "switch": "No posee",
                "ip": "10.70.165.58",
                "mascara": "255.255.255.0",
                "rack": 0,
                "slot": 2,
                "protocolo": "S7-300 (TCP 102)",
                "tiene_ethernet": True,
                "respaldo": "SI",
                "observaciones": "PLC Siemens S7-300 con módulo CP 343-1"
            },
            {
                "id": "l1_paletizado",
                "nombre": "Paletizado de Cajas",
                "rol": "final",
                "factor_nominal": 1.10,
                "unidad_nativa": "pal/h",
                "etiqueta_curva_v": "Descarga · +10%",
                "cp": "CP 343-1",
                "switch": "No posee",
                "ip": "10.70.165.59",
                "mascara": "255.255.255.0",
                "rack": 0,
                "slot": 2,
                "protocolo": "S7-300 (TCP 102)",
                "tiene_ethernet": True,
                "respaldo": "SI",
                "observaciones": "PLC Siemens S7-300 con módulo CP 343-1"
            }
        ]
    },
    "L2": {
        "nombre_area": "ENVASADO LÍNEA 2",
        "formato_default": "600 ml / 1.5 L",
        "equipos": [
            {
                "id": "l2_despaletizador",
                "nombre": "Despaletizador",
                "rol": "alimentacion",
                "factor_nominal": 1.10,
                "unidad_nativa": "bpm",
                "etiqueta_curva_v": "Alimentación · +10%",
                "cp": "No posee",
                "switch": "No posee",
                "ip": None,
                "mascara": None,
                "rack": 0,
                "slot": 2,
                "protocolo": "Sin CP Ethernet",
                "tiene_ethernet": False,
                "respaldo": "SI",
                "observaciones": "Sin módulo Ethernet"
            },
            {
                "id": "l2_posicionadora",
                "nombre": "Posicionadora",
                "rol": "alimentacion",
                "factor_nominal": 1.12,
                "unidad_nativa": "bpm",
                "etiqueta_curva_v": "Posicionamiento · +12%",
                "cp": "No posee",
                "switch": "Phoenix Contact (6 in disp.)",
                "ip": None,
                "mascara": None,
                "rack": 0,
                "slot": 2,
                "protocolo": "Sin CP Ethernet",
                "tiene_ethernet": False,
                "respaldo": "SI",
                "observaciones": "Switch Phoenix Contact con 6 puertos disponibles"
            },
            {
                "id": "l2_vias_aereas",
                "nombre": "Vías Aéreas",
                "rol": "transporte",
                "factor_nominal": 1.15,
                "unidad_nativa": "bpm",
                "etiqueta_curva_v": "Transporte · +15%",
                "cp": "No posee",
                "switch": "No posee",
                "ip": None,
                "mascara": None,
                "rack": 0,
                "slot": 2,
                "protocolo": "Sin CP Ethernet",
                "tiene_ethernet": False,
                "respaldo": "SI",
                "observaciones": "Sin módulo Ethernet"
            },
            {
                "id": "l2_llenadora",
                "nombre": "Llenadora",
                "rol": "critico",
                "factor_nominal": 1.00,
                "unidad_nativa": "cj/h",
                "etiqueta_curva_v": "Maestro · 100%",
                "cp": "CPU 315-2 PN/DP (Integrado)",
                "switch": "Phoenix Contact (3 in disp.)",
                "ip": "10.70.165.16",
                "mascara": "255.255.255.0",
                "rack": 0,
                "slot": 2,
                "protocolo": "S7-300 PN/DP (TCP 102)",
                "tiene_ethernet": True,
                "respaldo": "SI",
                "observaciones": "Posee CPU 315-2 PN/DP con conexión Ethernet nativa"
            },
            {
                "id": "l2_empaquetadora",
                "nombre": "Empaquetadora",
                "rol": "critico",
                "tiene_horno": True,
                "factor_nominal": 1.08,
                "unidad_nativa": "paq/min",
                "etiqueta_curva_v": "Empaque · +8%",
                "cp": "CP 343-1",
                "switch": "Siemens Scalance X108 (5 in disp.)",
                "ip": "10.70.165.21",
                "mascara": "255.255.255.0",
                "rack": 0,
                "slot": 2,
                "protocolo": "S7-300 (TCP 102)",
                "tiene_ethernet": True,
                "respaldo": "SI",
                "observaciones": "PLC Siemens S7-300 con CP 343-1 y Scalance X108"
            },
            {
                "id": "l2_transporte",
                "nombre": "Transporte Botellas / Paquetes",
                "rol": "transporte",
                "factor_nominal": 1.15,
                "unidad_nativa": "bpm",
                "etiqueta_curva_v": "Transporte · +15%",
                "cp": "No posee",
                "switch": "No posee",
                "ip": None,
                "mascara": None,
                "rack": 0,
                "slot": 2,
                "protocolo": "Sin CP Ethernet",
                "tiene_ethernet": False,
                "respaldo": "SI",
                "observaciones": "Sin módulo Ethernet"
            },
            {
                "id": "l2_paletizado",
                "nombre": "Paletizado",
                "rol": "final",
                "factor_nominal": 1.10,
                "unidad_nativa": "pal/h",
                "etiqueta_curva_v": "Descarga · +10%",
                "cp": "CP 343-1",
                "switch": "Phoenix Contact (3 in disp.)",
                "ip": "10.70.165.18",
                "mascara": "255.255.255.0",
                "rack": 0,
                "slot": 2,
                "protocolo": "S7-300 (TCP 102)",
                "tiene_ethernet": True,
                "respaldo": "SI",
                "observaciones": "PLC Siemens S7-300 con CP 343-1"
            }
        ]
    },
    "L3": {
        "nombre_area": "ENVASADO LÍNEA 3",
        "formato_default": "5 Litros",
        "equipos": [
            {
                "id": "l3_despaletizador",
                "nombre": "Despaletizador",
                "rol": "alimentacion",
                "factor_nominal": 1.10,
                "unidad_nativa": "bpm",
                "etiqueta_curva_v": "Alimentación · +10%",
                "cp": "No posee",
                "switch": "No posee",
                "ip": None,
                "mascara": None,
                "rack": 0,
                "slot": 2,
                "protocolo": "Sin CP Ethernet",
                "tiene_ethernet": False,
                "respaldo": "SI",
                "observaciones": "Sin módulo Ethernet"
            },
            {
                "id": "l3_bloque_central",
                "nombre": "Llenadora / Tapadora / Empaquetadora / Transportes",
                "rol": "critico",
                "tiene_horno": True,
                "factor_nominal": 1.00,
                "unidad_nativa": "cj/h",
                "etiqueta_curva_v": "Bloque Maestro · 100%",
                "cp": "CP 343-1",
                "switch": "No posee",
                "ip": "10.70.165.95",
                "mascara": "255.255.255.0",
                "rack": 0,
                "slot": 2,
                "protocolo": "S7-300 (TCP 102)",
                "tiene_ethernet": True,
                "respaldo": "SI",
                "observaciones": "Control unificado de Llenadora, Tapadora, Empaquetadora y Transportes"
            },
            {
                "id": "l3_paletizado",
                "nombre": "Paletizado",
                "rol": "final",
                "factor_nominal": 1.10,
                "unidad_nativa": "pal/h",
                "etiqueta_curva_v": "Descarga · +10%",
                "cp": "No posee",
                "switch": "No posee",
                "ip": None,
                "mascara": None,
                "rack": 0,
                "slot": 2,
                "protocolo": "Sin CP Ethernet",
                "tiene_ethernet": False,
                "respaldo": "SI",
                "observaciones": "Sin módulo Ethernet"
            },
            {
                "id": "l3_llenadora_nueva",
                "nombre": "Llenadora (Nueva)",
                "rol": "auxiliar",
                "factor_nominal": 1.00,
                "unidad_nativa": "cj/h",
                "etiqueta_curva_v": "Integración · 100%",
                "cp": "Por definir",
                "switch": "Por definir",
                "ip": None,
                "mascara": None,
                "rack": 0,
                "slot": 2,
                "protocolo": "Pendiente integración",
                "tiene_ethernet": False,
                "respaldo": "PENDIENTE",
                "observaciones": "Equipo nuevo pendiente de relevamiento de red/PLC"
            }
        ]
    },
    "L4": {
        "nombre_area": "ENVASADO LÍNEA 4",
        "formato_default": "Sparkling 500 ml / 1 L",
        "equipos": [
            {
                "id": "l4_despaletizado",
                "nombre": "Despaletizado",
                "rol": "alimentacion",
                "factor_nominal": 1.10,
                "unidad_nativa": "bpm",
                "etiqueta_curva_v": "Alimentación · +10%",
                "cp": "No posee",
                "switch": "No posee",
                "ip": None,
                "mascara": None,
                "rack": 0,
                "slot": 2,
                "protocolo": "Sin CP Ethernet",
                "tiene_ethernet": False,
                "respaldo": "SI",
                "observaciones": "Sin módulo Ethernet"
            },
            {
                "id": "l4_transportes",
                "nombre": "Transportes Botellas / Paquetes / Vías Aéreas",
                "rol": "transporte",
                "factor_nominal": 1.15,
                "unidad_nativa": "bpm",
                "etiqueta_curva_v": "Transporte · +15%",
                "cp": "No posee",
                "switch": "No posee",
                "ip": None,
                "mascara": None,
                "rack": 0,
                "slot": 2,
                "protocolo": "Sin CP Ethernet",
                "tiene_ethernet": False,
                "respaldo": "SI",
                "observaciones": "Sin módulo Ethernet"
            },
            {
                "id": "l4_carbocooler",
                "nombre": "Carbocooler",
                "rol": "critico",
                "factor_nominal": 1.05,
                "unidad_nativa": "bpm",
                "etiqueta_curva_v": "Proceso CO₂ · +5%",
                "cp": "CP 343-1",
                "switch": "No posee",
                "ip": "10.70.165.137",
                "mascara": "255.255.255.0",
                "rack": 0,
                "slot": 2,
                "protocolo": "S7-300 (TCP 102)",
                "tiene_ethernet": True,
                "respaldo": "SI",
                "observaciones": "Comparte IP 10.70.165.137 (CP 343-1) con Llenadora L4"
            },
            {
                "id": "l4_llenadora",
                "nombre": "Llenadora",
                "rol": "critico",
                "factor_nominal": 1.00,
                "unidad_nativa": "cj/h",
                "etiqueta_curva_v": "Maestro · 100%",
                "cp": "CP 343-1",
                "switch": "No posee",
                "ip": "10.70.165.137",
                "mascara": "255.255.255.0",
                "rack": 0,
                "slot": 2,
                "protocolo": "S7-300 (TCP 102)",
                "tiene_ethernet": True,
                "respaldo": "SI",
                "observaciones": "Comparte IP 10.70.165.137 (CP 343-1) con Carbocooler L4"
            },
            {
                "id": "l4_empaquetadora",
                "nombre": "Empaquetadora SMI",
                "rol": "critico",
                "tiene_horno": True,
                "factor_nominal": 1.08,
                "unidad_nativa": "paq/min",
                "etiqueta_curva_v": "Empaque · +8%",
                "cp": "No posee",
                "switch": "No posee",
                "ip": None,
                "mascara": None,
                "rack": 0,
                "slot": 2,
                "protocolo": "Sin CP Ethernet",
                "tiene_ethernet": False,
                "respaldo": "SI",
                "observaciones": "Sin módulo Ethernet (inspección de salida cubierta por cámara Baumer XF200)"
            },
            {
                "id": "l4_paletizado",
                "nombre": "Paletizado",
                "rol": "final",
                "factor_nominal": 1.10,
                "unidad_nativa": "pal/h",
                "etiqueta_curva_v": "Descarga · +10%",
                "cp": "CPU 317-2 PN/DP (Integrado)",
                "switch": "Phoenix Contact (5 in disp.)",
                "ip": "10.70.165.143",
                "mascara": "255.255.255.0",
                "rack": 0,
                "slot": 2,
                "protocolo": "S7-300 PN/DP (TCP 102)",
                "tiene_ethernet": True,
                "respaldo": "SI",
                "observaciones": "Posee CPU 317-2 PN/DP con conexión Ethernet nativa"
            },
            {
                "id": "l4_etiquetadora",
                "nombre": "Etiquetadora",
                "rol": "auxiliar",
                "factor_nominal": 1.05,
                "unidad_nativa": "bpm",
                "etiqueta_curva_v": "Etiquetado · +5%",
                "cp": "1756-EWEB (Allen-Bradley ControlLogix)",
                "switch": "Krones EDS-308 (4 in disp.)",
                "ip": "Pendiente asignar",
                "mascara": "255.255.255.0",
                "rack": 0,
                "slot": 0,
                "protocolo": "EtherNet/IP (ControlLogix)",
                "tiene_ethernet": True,
                "respaldo": "SI",
                "observaciones": "Módulo Allen-Bradley 1756-EWEB en switch Krones EDS-308"
            }
        ]
    }
}


# Sin diccionarios ni mapas de fallas hardcodeados en código:
# Snap7 autodescubre el tamaño exacto (MC7Size) de cada DB del PLC, extrae todos
# sus bits activos y palabras en vivo, y los cruza opcionalmente con los nombres/códigos
# almacenados en SQLite (importables por CSV/Excel desde STEP 7 / TIA Portal).
PLANTILLA_DB2_S7 = []
PLANTILLA_DB1_S7 = PLANTILLA_DB2_S7
CODIGOS_PARADA_DB2 = {}


TIPO_BYTES_S7 = {"BOOL": 1, "BYTE": 1, "INT": 2, "UINT": 2, "DINT": 4, "REAL": 4}


def _direccion_tag_s7(tag: dict) -> str:
    dbn = int(tag.get("db_numero") or 2)
    off = int(tag.get("byte_offset") or 0)
    t = str(tag.get("tipo") or "INT").upper()
    if t == "BOOL":
        bit = int(tag.get("bit_offset") or 0)
        return f"DB{dbn}.DBX{off}.{bit}"
    if t == "BYTE":
        return f"DB{dbn}.DBB{off}"
    if t in ("INT", "UINT"):
        return f"DB{dbn}.DBW{off}"
    return f"DB{dbn}.DBD{off}"


def _decodificar_tag_s7(raw: bytes, tag: dict):
    off = int(tag.get("byte_offset") or 0)
    t = str(tag.get("tipo") or "INT").upper()
    esc = float(tag.get("escala") or 1.0)
    need = TIPO_BYTES_S7.get(t, 2)
    if off + need > len(raw):
        return None
    if t == "BOOL":
        bit = max(0, min(7, int(tag.get("bit_offset") or 0)))
        return bool((raw[off] >> bit) & 1)
    if t == "BYTE":
        val = int(raw[off])
    elif t == "INT":
        val = struct.unpack(">h", raw[off:off + 2])[0]
    elif t == "UINT":
        val = struct.unpack(">H", raw[off:off + 2])[0]
    elif t == "DINT":
        val = struct.unpack(">i", raw[off:off + 4])[0]
    elif t == "REAL":
        val = struct.unpack(">f", raw[off:off + 4])[0]
    else:
        val = struct.unpack(">h", raw[off:off + 2])[0]
    if esc != 1.0:
        return round(float(val) * esc, 3)
    return round(val, 3) if isinstance(val, float) else val


def _nombre_maquina_l1(equipo_id: str) -> str:
    if not equipo_id or equipo_id == "linea_general":
        return "L1 · Línea General (Emergencia)"
    for eq in TOPOLOGIA_PLANTAS.get("L1", {}).get("equipos", []):
        if eq["id"] == equipo_id:
            return f"L1 · {eq['nombre']}"
    return f"L1 · {equipo_id}"


def _formatear_duracion_hms(segundos: float) -> str:
    tot = max(0, int(round(float(segundos or 0))))
    h = tot // 3600
    m = (tot % 3600) // 60
    s = tot % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def traducir_codigo_parada_db2(codigo: int, arranque_de_linea: bool, falla_activa: bool, codigos_map: dict = None) -> dict:
    """Traduce codigo_parada usando el catálogo dinámico de SQLite (plc_codigos_parada)."""
    cod = int(codigo or 0)
    cmap = codigos_map if codigos_map is not None else {
        c["codigo"]: c for c in get_plc_codigos_parada()
    }
    entry = cmap.get(cod)
    eq_af = (entry.get("equipo_afectado") if entry else None) or ("linea_general" if cod in (0, 104) else ("l1_despaletizador" if cod == 103 else "l1_llenadora"))
    if cod != 0 and entry:
        return {
            "codigo": cod,
            "texto": entry["descripcion"],
            "nivel": entry.get("nivel") or "critico",
            "equipo_afectado": eq_af,
            "maquina_afectada": _nombre_maquina_l1(eq_af),
        }
    if falla_activa:
        return {
            "codigo": cod,
            "texto": (entry["descripcion"] if entry else f"Falla activa en línea (Código {cod})" if cod else "Falla activa en línea"),
            "nivel": "critico",
            "equipo_afectado": eq_af,
            "maquina_afectada": _nombre_maquina_l1(eq_af),
        }
    if not arranque_de_linea:
        return {
            "codigo": 0,
            "texto": "Línea Detenida",
            "nivel": "detenida",
            "equipo_afectado": "linea_general",
            "maquina_afectada": "L1 · Línea General",
        }
    txt_ok = entry["descripcion"] if entry else "Operación Normal"
    return {
        "codigo": 0,
        "texto": txt_ok,
        "nivel": "ok",
        "equipo_afectado": "linea_general",
        "maquina_afectada": "L1 · Línea General",
    }


def _decodificar_bits(data: bytes, base_byte: int, prefijo: str) -> list:
    """Convierte bytes leídos del PLC en una lista de bits individuales (ej. I124.0..I124.7)."""
    bits = []
    for idx, byte_val in enumerate(data):
        byte_addr = base_byte + idx
        for bit_idx in range(8):
            estado = bool((byte_val >> bit_idx) & 1)
            bits.append({
                "direccion": f"{prefijo}{byte_addr}.{bit_idx}",
                "byte": byte_addr,
                "bit": bit_idx,
                "valor": 1 if estado else 0
            })
    return bits


# ══════════════════════════════════════════════════════════════════════════════
# MONITOR REAL EN VIVO DEL BANCO DE PRUEBAS (DB2 · 4 BYTES · SOLO LECTURA)
# ══════════════════════════════════════════════════════════════════════════════

class BancoPruebasPLCMonitor:
    """
    Cliente 100% SOLO LECTURA para el PLC Siemens S7-300 (CPU 313C + CP 343-1).
    Lee estrictamente DB2 (db_number=2, start=0, size=6 bytes — nunca leer más allá del byte 5):
      - DB2.DBW0   (INT 16-bit signed big-endian): conteop_paquetes (0..999 cíclico)
      - DB2.DBX2.0 (BOOL): arranque_de_linea (1=RUN, 0=Detenida)
      - DB2.DBX2.1 (BOOL): reset (1=Reset activo)
      - DB2.DBX2.2 (BOOL): falla_activa (1=Alarma activa)
      - DB2.DBX2.3 (BOOL): alarma_falta_tapas (Código 101)
      - DB2.DBX2.4 (BOOL): alarma_llenadora_trancad (Código 102)
      - DB2.DBX2.5 (BOOL): alarma_falta_envase (Código 103)
      - DB2.DBX2.6 (BOOL): alarma_emergencia (Código 104)
      - DB2.DBW4   (INT 16-bit signed big-endian): codigo_parada (0, 101..104)
    Incluye reconexión automática ante STOP/caída de red y cálculo en tiempo real
    de tasa (BPM / paquetes/min) y cajas totales (floor(conteop_paquetes / 24)).
    """
    DB_SIZE_BYTES = 6

    def __init__(self, ip="192.168.208.69", rack=0, slot=2, db_numero=2):
        self.ip = ip
        self.rack = rack
        self.slot = slot
        self.db_numero = db_numero
        self.lock = threading.Lock()
        self._snapshot_lock = threading.Lock()
        self._client = None
        self._last_read_ts = 0.0
        self._cache_ttl = 1.2
        self._backoff_s = 1.5
        self._max_backoff_s = 15.0
        self._wake_event = threading.Event()
        self._poll_done_event = threading.Event()
        self._force_requested = False
        self._bg_started = False
        self._bg_thread = None
        self._prev_state_sig = None
        self._cached_cpu_info = {
            "modelo": "CPU 313C",
            "order_code": "6ES7 313-5BF03-0AB0",
            "serial": "",
            "firmware": "",
            "as_name": ""
        }
        self._cpu_info_loaded = False
        # Ventana deslizante para cálculo de tasa (paquetes/min) manejando ciclo 0..999
        self._rate_window = deque(maxlen=15)  # elementos: (ts, delta_paquetes)
        self._prev_sample_ts = None
        self._prev_conteo = None
        self._tasa_actual_pm = 0.0
        self._tags_cache = None
        self._codigos_cache = None
        self._meta_cache_ts = 0.0
        self._plc_falla_activa_prev = False
        self._plc_codigo_parada_prev = 0
        self._demora_acumulada_s = 0.0
        self._demora_tick_ts = None
        self._parada_actual = None
        self.historial_paradas = deque(maxlen=80)
        self._auto_db_sizes = {}
        self._auto_dbs_list = []
        self._auto_scan_ts = 0.0
        self._prev_dbs_raw = {}
        self._cambios_live = deque(maxlen=120)
        self._cip_activos = {}
        self._cip_completado_bit_prev = {}
        self.eventos = deque(maxlen=40)
        self._cargar_historial_paradas_db()
        self._last_snapshot = self._crear_snapshot_base("INICIANDO", "Esperando primera lectura del PLC...")

    def _cargar_historial_paradas_db(self):
        """Restaura el historial de paradas del día desde SQLite para sobrevivir reinicios del servidor."""
        try:
            hoy = datetime.now().strftime("%Y-%m-%d")
            prevs = get_paradas_plc_recientes(fecha_str=hoy, limit=80)
            cerradas = [p for p in prevs if not p.get("activa")]
            self.historial_paradas.clear()
            for p in reversed(cerradas):
                self.historial_paradas.appendleft(p)
            self._demora_acumulada_s = round(sum(float(p.get("duracion_s") or 0.0) for p in cerradas), 1)
        except Exception:
            pass

    def recargar_historial_paradas(self):
        """Sincroniza clasificaciones WCM/observaciones guardadas por el supervisor en SQLite."""
        try:
            hoy = datetime.now().strftime("%Y-%m-%d")
            rows = get_paradas_plc_recientes(fecha_str=hoy, limit=80)
            by_id = {int(r["id"]): r for r in rows if r.get("id")}
            if self._parada_actual and self._parada_actual.get("id") in by_id:
                r = by_id[int(self._parada_actual["id"])]
                self._parada_actual["causa_wcm"] = r.get("causa_wcm", "")
                self._parada_actual["observaciones"] = r.get("observaciones", "")
                self._parada_actual["clasificado_por"] = r.get("clasificado_por", "")
            for p in self.historial_paradas:
                if p.get("id") in by_id:
                    r = by_id[int(p["id"])]
                    p["causa_wcm"] = r.get("causa_wcm", "")
                    p["observaciones"] = r.get("observaciones", "")
                    p["clasificado_por"] = r.get("clasificado_por", "")
        except Exception:
            pass

    @staticmethod
    def _evaluar_carbocooler_l4(dbs_escaneados: list, cpu_estado: str) -> dict:
        """
        Detecta si el PLC conectado corresponde al Carbocooler / Saturador de Línea 4 (Sparkling)
        y construye su diagnóstico SCADA completo (equipo exacto, causa exacta, telemetría CO2/Temp/CIP).
        """
        by_db = {int(d.get("db_numero", 0)): d for d in (dbs_escaneados or [])}
        if not ({102, 103, 104} & set(by_db.keys())):
            # También detectar si DB2/DB12 tienen tags de Carbocooler
            tiene_tag_cc = any(
                "CARBOCOOLER" in str(t.get("nombre") or "").upper() or "SATURADOR" in str(t.get("nombre") or "").upper()
                for d in (dbs_escaneados or []) for t in (d.get("tags_leidos") or [])
            )
            if not tiene_tag_cc:
                return {"detectado": False}

        def _tag(db_n, substr, default=None):
            d = by_db.get(db_n)
            if not d:
                return default
            s_up = substr.upper()
            for t in (d.get("tags_leidos") or []):
                if s_up in str(t.get("nombre") or "").upper():
                    return t.get("valor")
            return default

        def _real_at(db_n, byte_off, default=0.0):
            d = by_db.get(db_n)
            if not d:
                return default
            for p in (d.get("palabras") or []):
                if int(p.get("byte", -1)) == byte_off and p.get("real32") is not None:
                    return float(p["real32"])
            return default

        def _int_at(db_n, byte_off, default=0):
            d = by_db.get(db_n)
            if not d:
                return default
            for p in (d.get("palabras") or []):
                if int(p.get("byte", -1)) == byte_off:
                    return int(p.get("int16") or 0)
            return default

        prod = bool(_tag(2, "CARBOCOOLER_PRODUCCION", False) or _tag(12, "CARBOCOOLER_PRODUCCION", False))
        falla_sat = bool(_tag(2, "falla_saturador", False) or _tag(12, "falla_saturador", False))

        presion_co2 = round(float(_tag(104, "DB104_STAT0", None) if _tag(104, "DB104_STAT0", None) is not None else _real_at(104, 0, 0.0)), 3)
        presion_max = round(float(_tag(104, "DB104_STAT1", None) if _tag(104, "DB104_STAT1", None) is not None else _real_at(104, 4, 0.0)), 3)
        presion_min = round(float(_tag(104, "DB104_STAT2", None) if _tag(104, "DB104_STAT2", None) is not None else _real_at(104, 8, 0.0)), 3)
        setpoint_co2 = round(float(_tag(104, "DB104_STAT3", None) if _tag(104, "DB104_STAT3", None) is not None else _real_at(104, 12, 0.0)), 3)
        presion_interc = round(float(_tag(104, "PRESION_INTERCAMBIADOR", None) if _tag(104, "PRESION_INTERCAMBIADOR", None) is not None else _real_at(104, 20, 0.0)), 3)
        flujo_co2_mezcla = round(float(_tag(104, "CO2MEZCLA", None) if _tag(104, "CO2MEZCLA", None) is not None else _real_at(104, 24, 0.0)), 2)
        flujo_co2_ppal = round(float(_tag(104, "CO2PRINCIPAL", None) if _tag(104, "CO2PRINCIPAL", None) is not None else _real_at(104, 28, 0.0)), 2)
        flujo_bomba_mezcla = round(float(_tag(104, "DB104_FLUJO", None) if _tag(104, "DB104_FLUJO", None) is not None else _real_at(104, 32, 0.0)), 2)
        descarga_sobrep = round(float(_tag(104, "DESCARGA_CO2_SATURADOR", None) if _tag(104, "DESCARGA_CO2_SATURADOR", None) is not None else _real_at(104, 52, 0.0)), 3)

        temp_sal = round(float(_tag(103, "TEMP_SAL_INTERCAMBIADOR", None) if _tag(103, "TEMP_SAL_INTERCAMBIADOR", None) is not None else _real_at(103, 16, 0.0)), 2)
        temp_ent = round(float(_tag(103, "TEMP_ENT_INTERCAMBIADOR", None) if _tag(103, "TEMP_ENT_INTERCAMBIADOR", None) is not None else _real_at(103, 20, 0.0)), 2)
        temp_stat0 = round(float(_tag(103, "DB103_STAT0", None) if _tag(103, "DB103_STAT0", None) is not None else _real_at(103, 0, 0.0)), 2)
        temp_activa = temp_sal if temp_sal != 0.0 else temp_stat0

        cip_lav = int(_tag(102, "LAVADO", None) if _tag(102, "LAVADO", None) is not None else _int_at(102, 0, 0))
        cip_rec = int(_tag(102, "RECIRCULACION", None) if _tag(102, "RECIRCULACION", None) is not None else _int_at(102, 2, 0))
        cip_llen = int(_tag(102, "LLENADO", None) if _tag(102, "LLENADO", None) is not None else _int_at(102, 4, 0))
        cip_enj = int(_tag(102, "ENJUAGUE", None) if _tag(102, "ENJUAGUE", None) is not None else _int_at(102, 6, 0))
        cip_quim = int(_tag(102, "RECIRCULACION_QUIMICO", None) if _tag(102, "RECIRCULACION_QUIMICO", None) is not None else _int_at(102, 8, 0))
        # Bit real MODO_CIP del PLC: "COMUNICACION MPI".stat4 (DB2.DBX0.4 / DB12.DBX0.4)
        modo_cip_bit = bool(_tag(2, "DB2_stat4", False) or _tag(12, "DB12_stat4", False))
        en_cip = modo_cip_bit and (not prod)

        bomba_mezcla = bool(_tag(4, "BOMBA_MEZCLA_ACTIVA", False))
        bomba_sdj = bool(_tag(1, "BOMBA_SDJ_ACTIVA", False))

        # Diagnóstico exacto de equipo y causa
        if cpu_estado != "RUN":
            estado, nivel, falla_crit, en_demora = "FALLA", "critico", True, True
            equipo_txt = "L4 · Carbocooler (CPU PLC)"
            causa = f"PLC Carbocooler en estado {cpu_estado}"
        elif falla_sat:
            estado, nivel, falla_crit, en_demora = "FALLA", "critico", True, True
            equipo_txt = "L4 · Carbocooler (Saturador)"
            causa = "Falla activa en Saturador / Carbocooler (DB2.DBX0.1)"
        elif descarga_sobrep > 0.0:
            estado, nivel, falla_crit, en_demora = "FALLA", "critico", True, True
            equipo_txt = "L4 · Carbocooler (Sistema CO2)"
            causa = f"Descarga de CO2 a atmósfera por sobrepresión ({descarga_sobrep} bar)"
        elif prod and presion_min > 0.0 and presion_co2 < presion_min:
            estado, nivel, falla_crit, en_demora = "FALLA", "critico", True, True
            equipo_txt = "L4 · Carbocooler (Sistema CO2)"
            causa = f"Baja presión de CO2 ({presion_co2} bar < mín {presion_min} bar)"
        elif en_cip:
            estado, nivel, falla_crit, en_demora = "CIP", "advertencia", False, True
            equipo_txt = "L4 · Carbocooler (Ciclo CIP)"
            fases = []
            if cip_lav > 0:
                fases.append(f"Lavado ({cip_lav}s)")
            if cip_rec > 0:
                fases.append(f"Recirculación ({cip_rec}s)")
            if cip_quim > 0:
                fases.append(f"Químico ({cip_quim}s)")
            if cip_enj > 0:
                fases.append(f"Enjuague ({cip_enj}s)")
            if cip_llen > 0:
                fases.append(f"Llenado ({cip_llen}s)")
            causa = f"Equipo en Ciclo CIP / Limpieza: {', '.join(fases)}"
        elif not prod:
            estado, nivel, falla_crit, en_demora = "DETENIDA", "detenida", False, True
            equipo_txt = "L4 · Carbocooler (Saturador)"
            causa = "Sin señal de producción (DB2.DBX0.0 = 0 · En espera de arranque)"
        else:
            estado, nivel, falla_crit, en_demora = "RUN", "ok", False, False
            equipo_txt = "L4 · Carbocooler (Saturador)"
            causa = "Carbocooler en Producción Normal"

        return {
            "detectado": True,
            "linea": "L4",
            "equipo_id": "l4_carbocooler",
            "equipo_nombre": equipo_txt,
            "estado": estado,
            "nivel": nivel,
            "causa": causa,
            "falla_critica": falla_crit,
            "en_demora": en_demora,
            "produccion": prod,
            "falla_saturador": falla_sat,
            "en_cip": en_cip,
            "presion_co2_bar": presion_co2,
            "presion_min_co2_bar": presion_min,
            "presion_max_co2_bar": presion_max,
            "setpoint_co2_bar": setpoint_co2,
            "presion_intercambiador_bar": presion_interc,
            "descarga_co2_sobrepresion": descarga_sobrep,
            "flujo_co2_mezcla": flujo_co2_mezcla,
            "flujo_co2_principal": flujo_co2_ppal,
            "flujo_bomba_mezcla": flujo_bomba_mezcla,
            "temp_activa_c": temp_activa,
            "temp_salida_interc_c": temp_sal,
            "temp_ent_interc_c": temp_ent,
            "cip": {
                "lavado": cip_lav,
                "recirculacion": cip_rec,
                "llenado": cip_llen,
                "enjuague": cip_enj,
                "quimico": cip_quim,
            },
            "bomba_mezcla_activa": bomba_mezcla,
            "bomba_sdj_activa": bomba_sdj,
        }

    def escanear_todos_dbs(self) -> dict:
        """Fuerza el redescubrimiento inmediato de TODOS los bloques DB del PLC y devuelve el snapshot actualizado."""
        self._auto_scan_ts = 0.0
        return self.leer_estado(forzar=True)

    @staticmethod
    def _analizar_db_raw(db_num: int, raw: bytes, tags_db: list, prev_raw: bytes = None, codigos_map: dict = None) -> dict:
        """
        Decodifica automáticamente un bloque DB completo (solo lectura) sin requerir configuración previa:
        - Palabras de 16 bits (INT / UINT / HEX / bits por palabra)
        - Dobles palabras de 32 bits (DINT / UDINT / REAL IEEE-754 plausible)
        - Todos los bits activos en 1 (DBX)
        - Detección automática de alertas/fallas/avisos en cualquier DB
        - Cadenas ASCII imprimibles detectadas dentro del bloque
        - Detección en vivo de cambios respecto al ciclo anterior
        """
        tags_db = tags_db or []
        codigos_map = codigos_map or {}
        tag_por_dir = {_direccion_tag_s7(t): t for t in tags_db}
        sz = len(raw)
        tiene_datos = any(b != 0 for b in raw)
        cambio_reciente = bool(prev_raw is not None and prev_raw != raw)

        # Bytes ocupados por tags no-alarma (conteo, velocidad, arranque, reset, codigo_parada)
        bytes_no_alarma = set()
        for t in tags_db:
            rol_t = str(t.get("rol") or "").lower()
            tipo_t = str(t.get("tipo") or "INT").upper()
            es_numerico = tipo_t in ("INT", "UINT", "DINT", "REAL") and rol_t not in ("falla", "alarma")
            if es_numerico or rol_t in ("conteo", "velocidad", "codigo_parada", "arranque", "reset"):
                b_off = int(t.get("byte_offset") or 0)
                t_sz = TIPO_BYTES_S7.get(str(t.get("tipo") or "INT").upper(), 2)
                for k in range(b_off, b_off + t_sz):
                    bytes_no_alarma.add(k)

        bits_activos = []
        alertas_detectadas = []
        alertas_dirs_vistas = set()

        # 1) Evaluar tags explícitos de falla / alarma / codigo_parada si existen para este DB
        for t in tags_db:
            rol_t = str(t.get("rol") or "").lower()
            val_t = _decodificar_tag_s7(raw, t)
            dir_t = _direccion_tag_s7(t)
            nom_t = str(t.get("nombre") or dir_t)
            if rol_t in ("falla", "alarma") and bool(val_t):
                cod_a = t.get("codigo_asociado")
                txt_a = (
                    codigos_map.get(int(cod_a), {}).get("descripcion")
                    if cod_a is not None and int(cod_a) in codigos_map else None
                ) or t.get("descripcion") or nom_t
                prev_val = _decodificar_tag_s7(prev_raw, t) if (prev_raw is not None and len(prev_raw) == sz) else False
                alertas_detectadas.append({
                    "db_numero": db_num,
                    "direccion": dir_t,
                    "nombre": nom_t,
                    "texto": txt_a,
                    "nivel": "critico",
                    "origen": "tag",
                    "codigo": cod_a,
                    "nuevo": bool(not prev_val),
                })
                alertas_dirs_vistas.add(dir_t)
            elif rol_t == "codigo_parada" and val_t is not None and int(val_t) > 0:
                cod_v = int(val_t)
                txt_c = codigos_map.get(cod_v, {}).get("descripcion") or f"Código de parada {cod_v}"
                alertas_detectadas.append({
                    "db_numero": db_num,
                    "direccion": dir_t,
                    "nombre": nom_t,
                    "texto": f"[{cod_v}] {txt_c}",
                    "nivel": "critico",
                    "origen": "codigo_parada",
                    "codigo": cod_v,
                    "nuevo": False,
                })
                alertas_dirs_vistas.add(dir_t)

        # 2) Escaneo automático de TODOS los bits activos en 1 (DBX) en el bloque completo
        for byte_i, bval in enumerate(raw):
            if bval == 0:
                continue
            prev_bval = prev_raw[byte_i] if (prev_raw is not None and byte_i < len(prev_raw)) else 0
            for bit_i in range(8):
                if (bval >> bit_i) & 1:
                    dir_b = f"DB{db_num}.DBX{byte_i}.{bit_i}"
                    t_meta = tag_por_dir.get(dir_b)
                    bit_nuevo = bool(((prev_bval >> bit_i) & 1) == 0 and prev_raw is not None)
                    bits_activos.append({
                        "direccion": dir_b,
                        "byte": byte_i,
                        "bit": bit_i,
                        "nombre": (t_meta.get("nombre") if t_meta else dir_b),
                        "rol": (t_meta.get("rol") if t_meta else "auto"),
                        "descripcion": (t_meta.get("descripcion") if t_meta else f"Bit activo {dir_b}"),
                        "nuevo": bit_nuevo,
                    })
                    # IMPORTANTE: un bit en 1 sin nombre/rol NO es una falla (puede ser un dato normal).
                    # Solo se alerta por tags con rol falla/alarma/codigo_parada (evaluados arriba).

        palabras = []
        for w_off in range(0, sz - 1, 2):
            chunk = raw[w_off:w_off + 2]
            int16 = struct.unpack(">h", chunk)[0]
            uint16 = struct.unpack(">H", chunk)[0]
            dir_w = f"DB{db_num}.DBW{w_off}"
            t_meta = tag_por_dir.get(dir_w)
            w_cambio = bool(prev_raw is not None and len(prev_raw) >= w_off + 2 and prev_raw[w_off:w_off + 2] != chunk)
            # Bits activos en estos 2 bytes
            w_bits = []
            w_tiene_alerta = False
            for bi in range(2):
                bv = chunk[bi]
                if bv:
                    for bit_i in range(8):
                        if (bv >> bit_i) & 1:
                            w_bits.append(f"DBX{w_off + bi}.{bit_i}")
                            if f"DB{db_num}.DBX{w_off + bi}.{bit_i}" in alertas_dirs_vistas:
                                w_tiene_alerta = True
            # Si una palabra sin mapear coincide exactamente con un código de parada del catálogo, reportarla también
            if not tags_db and int16 > 0 and int16 in codigos_map and dir_w not in alertas_dirs_vistas:
                txt_cod = codigos_map[int16].get("descripcion") or f"Código {int16}"
                alertas_detectadas.append({
                    "db_numero": db_num,
                    "direccion": dir_w,
                    "nombre": dir_w,
                    "texto": f"[{int16}] {txt_cod} (detectado en {dir_w})",
                    "nivel": "critico",
                    "origen": "auto_codigo",
                    "codigo": int16,
                    "nuevo": w_cambio,
                })
                alertas_dirs_vistas.add(dir_w)
                w_tiene_alerta = True
            # Valor 32-bit alineado en múltiplos de 4 (DINT / REAL) si hay 4 bytes disponibles
            dint_val = None
            real_val = None
            dir_d = None
            if (w_off % 4 == 0) and (w_off + 4 <= sz):
                chunk4 = raw[w_off:w_off + 4]
                dir_d = f"DB{db_num}.DBD{w_off}"
                dint_val = struct.unpack(">i", chunk4)[0]
                try:
                    rv = struct.unpack(">f", chunk4)[0]
                    if math.isfinite(rv) and (rv == 0.0 or (1e-4 <= abs(rv) <= 1e7)):
                        real_val = round(rv, 4)
                except Exception:
                    real_val = None
            if t_meta is None and dir_d:
                t_meta = tag_por_dir.get(dir_d)
            palabras.append({
                "direccion": dir_w,
                "direccion_dbd": dir_d,
                "byte": w_off,
                "hex": chunk.hex(" ").upper(),
                "int16": int16,
                "uint16": uint16,
                "dint32": dint_val,
                "real32": real_val,
                "bits": w_bits,
                "activo": (int16 != 0) or bool(w_bits) or (dint_val not in (None, 0)),
                "alerta": w_tiene_alerta,
                "cambio": w_cambio,
                "nombre": (t_meta.get("nombre") if t_meta else None),
                "rol": (t_meta.get("rol") if t_meta else "auto"),
            })

        # Detección automática de texto ASCII legible (mínimo 3 caracteres imprimibles consecutivos)
        ascii_cadenas = []
        try:
            txt_raw = "".join(chr(b) if 32 <= b <= 126 else "\x00" for b in raw)
            for m in re.finditer(r"[ -~]{3,}", txt_raw):
                s = m.group(0).strip()
                if len(s) >= 3:
                    ascii_cadenas.append({"byte": m.start(), "texto": s})
        except Exception:
            pass

        tags_leidos_db = []
        for t in tags_db:
            val = _decodificar_tag_s7(raw, t)
            tags_leidos_db.append({
                "id": t.get("id"),
                "nombre": str(t.get("nombre") or ""),
                "direccion": _direccion_tag_s7(t),
                "db_numero": db_num,
                "byte_offset": int(t.get("byte_offset") or 0),
                "bit_offset": t.get("bit_offset"),
                "tipo": t.get("tipo"),
                "rol": str(t.get("rol") or "otro").lower(),
                "linea": str(t.get("linea") or "L1").upper(),
                "equipo_id": str(t.get("equipo_id") or "linea_general"),
                "categoria": str(t.get("categoria") or "reserva_diagnostico"),
                "descripcion": str(t.get("descripcion") or ""),
                "valor": val,
            })

        # Detección de transiciones exactas de bits (0->1 y 1->0) y palabras respecto al ciclo previo
        cambios_bits = []
        cambios_palabras = []
        if prev_raw is not None:
            common_len = min(sz, len(prev_raw))
            for bi in range(common_len):
                diff = raw[bi] ^ prev_raw[bi]
                if not diff:
                    continue
                for bit_i in range(8):
                    if (diff >> bit_i) & 1:
                        dir_b = f"DB{db_num}.DBX{bi}.{bit_i}"
                        t_meta = tag_por_dir.get(dir_b)
                        old_v = (prev_raw[bi] >> bit_i) & 1
                        new_v = (raw[bi] >> bit_i) & 1
                        cambios_bits.append({
                            "db_numero": db_num,
                            "direccion": dir_b,
                            "byte": bi,
                            "bit": bit_i,
                            "tipo": "BOOL",
                            "nombre": (t_meta.get("nombre") if t_meta else dir_b),
                            "descripcion": (t_meta.get("descripcion") if t_meta else ""),
                            "mapeado": bool(t_meta),
                            "anterior": old_v,
                            "nuevo": new_v,
                        })
            for p in palabras:
                if p.get("cambio") and p["byte"] + 2 <= len(prev_raw):
                    old_i16 = struct.unpack(">h", prev_raw[p["byte"]:p["byte"] + 2])[0]
                    cambios_palabras.append({
                        "db_numero": db_num,
                        "direccion": p["direccion"],
                        "byte": p["byte"],
                        "bit": None,
                        "tipo": "INT",
                        "nombre": p.get("nombre") or p["direccion"],
                        "descripcion": "",
                        "mapeado": bool(p.get("nombre")),
                        "anterior": old_i16,
                        "nuevo": p["int16"],
                        "real32": p.get("real32"),
                    })

        raw_hex_str = raw.hex(" ").upper()
        total_bits_mapeados = sum(1 for b in bits_activos if b.get("rol") != "auto")
        palabras_activas = sum(1 for p in palabras if p["int16"] != 0)
        tiene_alerta = len(alertas_detectadas) > 0
        if tiene_alerta:
            resumen = f"{sz}B · 🔴 {len(alertas_detectadas)} alerta(s)/aviso(s) activo(s) · {palabras_activas} palabra(s) con valor"
        elif tiene_datos:
            resumen = f"{sz}B · {palabras_activas} palabra(s) con valor · {len(bits_activos)} bit(s) en 1"
        else:
            resumen = f"{sz}B · Todos los bytes en 0 (en espera)"

        return {
            "ok": True,
            "db_numero": db_num,
            "size_bytes": sz,
            "raw_hex": raw_hex_str,
            "bytes_hex": raw_hex_str,
            "tiene_datos": tiene_datos,
            "tiene_alerta": tiene_alerta,
            "total_alertas": len(alertas_detectadas),
            "alertas_detectadas": alertas_detectadas,
            "cambio_reciente": cambio_reciente,
            "cambios_bits": cambios_bits,
            "cambios_palabras": cambios_palabras,
            "total_bits_activos": len(bits_activos),
            "total_bits_mapeados": total_bits_mapeados,
            "total_bits_sin_mapear": max(0, len(bits_activos) - total_bits_mapeados),
            "bits_activos": bits_activos,
            "palabras": palabras,
            "ascii_cadenas": ascii_cadenas,
            "tags_leidos": tags_leidos_db,
            "variables": tags_leidos_db,
            "resumen": resumen,
        }

    def _evaluar_cip_y_agua(self, dbs_escaneados: list, tags_activos: list, cc_l4: dict = None, conectado: bool = False) -> dict:
        """
        Consolida el estado de CIP por línea (EN_PROCESO / REALIZADO / PENDIENTE) y los indicadores
        de Agua/Servicios a partir de TODOS los DBs escaneados del PLC + historial diario en SQLite.
        """
        ahora_dt = datetime.now()
        hoy_str = ahora_dt.strftime("%Y-%m-%d")
        ts_full = ahora_dt.strftime("%Y-%m-%d %H:%M:%S")
        ahora_ts = time.time()

        # Recolectar todos los tags leídos en vivo de todos los DBs escaneados
        tags_vivos = []
        for d in (dbs_escaneados or []):
            for t in (d.get("tags_leidos") or []):
                tags_vivos.append(t)

        # Roles de Agua / Servicios y sus unidades por defecto
        _AGUA_ROLES = {
            "agua_flujo":   ("Caudal / Flujo de Agua", "L/min"),
            "agua_total":   ("Consumo Acumulado de Agua", "L"),
            "agua_nivel":   ("Nivel de Tanque de Agua", "%"),
            "agua_presion": ("Presión de Agua", "bar"),
            "agua_temp":    ("Temperatura de Agua", "°C"),
        }
        _CIP_ROLES = {
            "cip_en_proceso", "cip_completado", "cip_paso", "cip_tiempo", "cip_temp", "cip_conductividad",
        }

        # Agrupar tags configurados (aún si el PLC está desconectado) para saber qué líneas están parametrizadas
        tags_cfg_cip_por_linea = {lid: [] for lid in ("L1", "L2", "L3", "L4")}
        tags_cfg_agua = []
        for t in (tags_activos or []):
            rol_t = str(t.get("rol") or "otro").lower()
            cat_t = str(t.get("categoria") or "").lower()
            lin_t = str(t.get("linea") or "L1").upper()
            if lin_t not in tags_cfg_cip_por_linea:
                lin_t = "L1"
            if rol_t in _CIP_ROLES or cat_t == "cip_limpieza":
                tags_cfg_cip_por_linea[lin_t].append(t)
            if rol_t in _AGUA_ROLES or cat_t == "agua_servicios":
                tags_cfg_agua.append(t)

        # Agrupar valores vivos por línea
        vivos_cip_por_linea = {lid: [] for lid in ("L1", "L2", "L3", "L4")}
        indicadores_agua = []
        agua_resumen = {
            "flujo_actual": None,
            "consumo_total": None,
            "nivel_tanque": None,
            "presion": None,
            "temperatura": None,
            "conductividad": None,
            "total_senales": len(tags_cfg_agua),
            "senales_en_vivo": 0,
        }

        vivos_por_clave = {(int(t.get("db_numero") or 0), str(t.get("direccion") or "")): t for t in tags_vivos}

        for t in tags_vivos:
            rol_t = str(t.get("rol") or "otro").lower()
            cat_t = str(t.get("categoria") or "").lower()
            lin_t = str(t.get("linea") or "L1").upper()
            if lin_t in vivos_cip_por_linea and (rol_t in _CIP_ROLES or cat_t == "cip_limpieza"):
                vivos_cip_por_linea[lin_t].append(t)
            if rol_t == "cip_conductividad" and t.get("valor") is not None:
                try:
                    agua_resumen["conductividad"] = round(float(t["valor"]), 2)
                except Exception:
                    pass
            if rol_t in _AGUA_ROLES or cat_t == "agua_servicios":
                val = t.get("valor")
                unidad_def = _AGUA_ROLES.get(rol_t, ("Servicio / Agua", ""))[1]
                desc_u = str(t.get("descripcion") or t.get("nombre") or "").upper()
                if "M3" in desc_u:
                    unidad_def = "m³" if rol_t == "agua_total" else "m³/h"
                elif "BAR" in desc_u:
                    unidad_def = "bar"
                elif "°C" in desc_u or "TEMP" in desc_u:
                    unidad_def = "°C"
                elif "MS" in desc_u or "CONDUCT" in desc_u:
                    unidad_def = "mS/cm"
                if val is not None:
                    agua_resumen["senales_en_vivo"] += 1
                    try:
                        fval = round(float(val), 2)
                        if rol_t == "agua_flujo":
                            agua_resumen["flujo_actual"] = fval
                        elif rol_t == "agua_total":
                            agua_resumen["consumo_total"] = fval
                        elif rol_t == "agua_nivel":
                            agua_resumen["nivel_tanque"] = fval
                        elif rol_t == "agua_presion":
                            agua_resumen["presion"] = fval
                        elif rol_t == "agua_temp":
                            agua_resumen["temperatura"] = fval
                    except Exception:
                        pass
                indicadores_agua.append({
                    "id": t.get("id"),
                    "linea": lin_t,
                    "db_numero": t.get("db_numero"),
                    "direccion": t.get("direccion"),
                    "nombre": t.get("nombre"),
                    "descripcion": t.get("descripcion") or t.get("nombre"),
                    "rol": rol_t,
                    "tipo": t.get("tipo"),
                    "valor": val,
                    "unidad": unidad_def,
                    "en_vivo": True,
                })

        # Si el PLC está desconectado o el DB de agua aún no existe, listar igual los tags de agua parametrizados
        if not indicadores_agua and tags_cfg_agua:
            for t in tags_cfg_agua:
                rol_t = str(t.get("rol") or "otro").lower()
                unidad_def = _AGUA_ROLES.get(rol_t, ("Servicio / Agua", ""))[1]
                indicadores_agua.append({
                    "id": t.get("id"),
                    "linea": str(t.get("linea") or "L1").upper(),
                    "db_numero": t.get("db_numero"),
                    "direccion": t.get("direccion") or _direccion_tag_s7(t),
                    "nombre": t.get("nombre"),
                    "descripcion": t.get("descripcion") or t.get("nombre"),
                    "rol": rol_t,
                    "tipo": t.get("tipo"),
                    "valor": None,
                    "unidad": unidad_def,
                    "en_vivo": False,
                })

        # Cargar historial CIP de hoy desde SQLite
        try:
            hist_hoy = get_ciclos_cip_plc(fecha_str=hoy_str, limit=60)
        except Exception:
            hist_hoy = []

        por_linea = {}
        for lid in ("L1", "L2", "L3", "L4"):
            v_tags = vivos_cip_por_linea[lid]
            cfg_tags = tags_cfg_cip_por_linea[lid]
            en_proceso_live = False
            completado_bit_live = False
            fases_activas = []
            tiempo_live_s = None
            temp_live = None
            cond_live = None
            agua_cip_live = None
            dbs_usados = sorted({int(t.get("db_numero") or 0) for t in (v_tags or cfg_tags) if t.get("db_numero")})

            for t in v_tags:
                rol_t = str(t.get("rol") or "otro").lower()
                val_t = t.get("valor")
                if val_t is None:
                    continue
                if rol_t == "cip_en_proceso" and bool(val_t):
                    en_proceso_live = True
                elif rol_t == "cip_completado" and bool(val_t):
                    completado_bit_live = True
                elif rol_t == "cip_paso":
                    if isinstance(val_t, bool):
                        if val_t:
                            fases_activas.append(str(t.get("descripcion") or t.get("nombre")))
                    else:
                        try:
                            if float(val_t) > 0:
                                fases_activas.append(f"{t.get('descripcion') or t.get('nombre')}: {val_t}")
                        except Exception:
                            pass
                elif rol_t == "cip_tiempo":
                    try:
                        if float(val_t) > 0:
                            tiempo_live_s = float(val_t)
                    except Exception:
                        pass
                elif rol_t == "cip_temp":
                    try:
                        temp_live = round(float(val_t), 1)
                    except Exception:
                        pass
                elif rol_t == "cip_conductividad":
                    try:
                        cond_live = round(float(val_t), 2)
                    except Exception:
                        pass

            # Integrar detección automática de L4 · Carbocooler (DB102 + DB2.DBX0.4)
            if lid == "L4" and cc_l4 and cc_l4.get("detectado"):
                if cc_l4.get("en_cip"):
                    en_proceso_live = True
                    cip_cc = cc_l4.get("cip") or {}
                    for k_lbl, k_key in (("Lavado", "lavado"), ("Recirculación", "recirculacion"), ("Químico", "quimico"), ("Enjuague", "enjuague"), ("Llenado", "llenado")):
                        if int(cip_cc.get(k_key) or 0) > 0:
                            fases_activas.append(f"{k_lbl} ({int(cip_cc[k_key])}s)")
                if temp_live is None and cc_l4.get("temp_activa_c") is not None:
                    temp_live = round(float(cc_l4.get("temp_activa_c") or 0.0), 1)

            fase_txt = ", ".join(fases_activas[:4]) if fases_activas else ("CIP en proceso" if en_proceso_live else "")
            db_origen_txt = ",".join(f"DB{d}" for d in dbs_usados) if dbs_usados else ("DB102" if (lid == "L4" and cc_l4 and cc_l4.get("detectado")) else "")

            # Persistir transiciones reales de CIP en SQLite solo cuando el PLC está conectado
            if conectado:
                act_mem = self._cip_activos.get(lid)
                if en_proceso_live:
                    if act_mem is None:
                        try:
                            cid = abrir_ciclo_cip_plc(
                                linea=lid,
                                equipo=(f"{lid} · Carbocooler" if lid == "L4" and cc_l4 and cc_l4.get("detectado") else f"{lid} · Sistema CIP"),
                                fase_actual=fase_txt or "CIP en proceso",
                                inicio_full=ts_full,
                                db_origen=db_origen_txt,
                                temp_c=temp_live,
                                conductividad=cond_live,
                                agua_l=agua_cip_live,
                            )
                        except Exception:
                            cid = None
                        self._cip_activos[lid] = {
                            "id": cid,
                            "inicio_ts": ahora_ts,
                            "inicio_full": ts_full,
                            "fase": fase_txt or "CIP en proceso",
                            "db_origen": db_origen_txt,
                        }
                        self._log_evento("CIP", f"Inicio de ciclo CIP detectado en {lid} ({fase_txt or db_origen_txt or 'PLC'})")
                        try:
                            hist_hoy = get_ciclos_cip_plc(fecha_str=hoy_str, limit=60)
                        except Exception:
                            pass
                    else:
                        dur_cur = max(0.0, ahora_ts - float(act_mem.get("inicio_ts") or ahora_ts))
                        if act_mem.get("id"):
                            try:
                                actualizar_ciclo_cip_plc(
                                    act_mem["id"],
                                    fase_actual=fase_txt,
                                    duracion_s=dur_cur,
                                    temp_c=temp_live,
                                    conductividad=cond_live,
                                    agua_l=agua_cip_live,
                                )
                            except Exception:
                                pass
                else:
                    if act_mem is not None:
                        dur_fin = max(1.0, ahora_ts - float(act_mem.get("inicio_ts") or ahora_ts))
                        if act_mem.get("id"):
                            try:
                                cerrar_ciclo_cip_plc(
                                    act_mem["id"],
                                    fin_full=ts_full,
                                    duracion_s=dur_fin,
                                    fase_actual=fase_txt or act_mem.get("fase") or "Completado",
                                    temp_c=temp_live,
                                    conductividad=cond_live,
                                    agua_l=agua_cip_live,
                                )
                            except Exception:
                                pass
                        self._log_evento("CIP", f"Ciclo CIP finalizado en {lid} (duración {_formatear_duracion_hms(dur_fin)})")
                        self._cip_activos.pop(lid, None)
                        try:
                            hist_hoy = get_ciclos_cip_plc(fecha_str=hoy_str, limit=60)
                        except Exception:
                            pass
                    elif completado_bit_live and not self._cip_completado_bit_prev.get(lid, False):
                        # Bit de "CIP completado" subió de 0 -> 1 directamente en el PLC
                        try:
                            registrar_ciclo_cip_completado_plc(
                                linea=lid,
                                equipo=f"{lid} · Sistema CIP",
                                fase_actual=fase_txt or "CIP Completado (bit PLC)",
                                fin_full=ts_full,
                                db_origen=db_origen_txt,
                                temp_c=temp_live,
                                conductividad=cond_live,
                                agua_l=agua_cip_live,
                            )
                            self._log_evento("CIP", f"CIP confirmado como realizado en {lid} ({db_origen_txt or 'PLC'})")
                            hist_hoy = get_ciclos_cip_plc(fecha_str=hoy_str, limit=60)
                        except Exception:
                            pass
                self._cip_completado_bit_prev[lid] = completado_bit_live

            # Construir estado final de la línea para hoy
            ciclos_lin = [h for h in hist_hoy if h.get("linea") == lid]
            completados_lin = [h for h in ciclos_lin if not h.get("activa")]
            ultimo_ciclo = ciclos_lin[0] if ciclos_lin else None
            realizado_hoy = bool(completados_lin) or bool(completado_bit_live)
            if en_proceso_live:
                estado_cip = "EN_PROCESO"
            elif realizado_hoy:
                estado_cip = "REALIZADO"
            else:
                estado_cip = "PENDIENTE"

            try:
                plan_teo = get_hora_arranque_teorica_plan(lid, turno_code="T1", fecha_str=hoy_str)
            except Exception:
                plan_teo = {"cip_pasos": 3, "etiqueta_cip": "CIP 3 pasos"}

            act_mem = self._cip_activos.get(lid)
            dur_s = (
                (ahora_ts - float(act_mem["inicio_ts"])) if (en_proceso_live and act_mem)
                else (tiempo_live_s if (en_proceso_live and tiempo_live_s is not None)
                      else (float(ultimo_ciclo.get("duracion_s") or 0.0) if ultimo_ciclo else 0.0))
            )

            # Resumen de tags CIP configurados + valor vivo si existe
            tags_cip_out = []
            for tc in cfg_tags[:24]:
                dir_c = tc.get("direccion") or _direccion_tag_s7(tc)
                v_hit = vivos_por_clave.get((int(tc.get("db_numero") or 0), dir_c))
                tags_cip_out.append({
                    "id": tc.get("id"),
                    "direccion": dir_c,
                    "nombre": tc.get("nombre"),
                    "rol": tc.get("rol"),
                    "tipo": tc.get("tipo"),
                    "descripcion": tc.get("descripcion") or tc.get("nombre"),
                    "valor": v_hit.get("valor") if v_hit else None,
                    "en_vivo": bool(v_hit),
                })

            por_linea[lid] = {
                "linea": lid,
                "estado": estado_cip,
                "en_proceso": en_proceso_live,
                "realizado_hoy": realizado_hoy,
                "ciclos_hoy": len(completados_lin) + (1 if (completado_bit_live and not completados_lin) else 0),
                "fase_actual": fase_txt or (ultimo_ciclo.get("fase_actual") if ultimo_ciclo else ""),
                "hora_inicio": (act_mem["inicio_full"][11:19] if (en_proceso_live and act_mem) else (ultimo_ciclo.get("inicio") if ultimo_ciclo else None)),
                "hora_fin": (None if en_proceso_live else (ultimo_ciclo.get("fin") if ultimo_ciclo else None)),
                "duracion_s": round(max(0.0, float(dur_s or 0.0)), 1),
                "duracion_fmt": _formatear_duracion_hms(dur_s),
                "temp_c": temp_live if temp_live is not None else (ultimo_ciclo.get("temp_max_c") if ultimo_ciclo else None),
                "conductividad": cond_live if cond_live is not None else (ultimo_ciclo.get("conductividad_max") if ultimo_ciclo else None),
                "agua_l": agua_cip_live if agua_cip_live is not None else (ultimo_ciclo.get("agua_consumida_l") if ultimo_ciclo else None),
                "dbs": dbs_usados,
                "parametrizado": bool(cfg_tags) or (lid == "L4" and bool(cc_l4 and cc_l4.get("detectado"))),
                "total_tags_cip": len(cfg_tags),
                "tags_cip": tags_cip_out,
                "plan_cip_pasos": int(plan_teo.get("cip_pasos") or 3),
                "plan_cip_etiqueta": str(plan_teo.get("etiqueta_cip") or ""),
            }

        return {
            "fecha": hoy_str,
            "por_linea": por_linea,
            "agua": {
                "indicadores": indicadores_agua,
                "resumen": agua_resumen,
            },
            "historial_cip_hoy": hist_hoy[:30],
            "total_en_proceso": sum(1 for v in por_linea.values() if v["en_proceso"]),
            "total_realizados_hoy": sum(1 for v in por_linea.values() if v["realizado_hoy"]),
        }

    def recargar_tags(self):
        """Invalida la caché de tags y códigos de parada tras cambios desde la web."""
        self._meta_cache_ts = 0.0
        self._wake_event.set()

    def _cargar_mapa_dinamico(self):
        try:
            import plc_symbols
            if plc_symbols.autoimportar():
                self._meta_cache_ts = 0.0
        except Exception:
            pass
        ahora = time.time()
        if self._tags_cache is not None and self._codigos_cache is not None and (ahora - self._meta_cache_ts) < 5.0:
            return self._tags_cache, self._codigos_cache
        tags = get_plc_tags(plc_id="banco_l1", solo_activos=True)
        cods = {int(c["codigo"]): c for c in get_plc_codigos_parada()}
        self._tags_cache = tags
        self._codigos_cache = cods
        self._meta_cache_ts = ahora
        return tags, cods

    def _crear_snapshot_base(self, cpu_estado="DESCONECTADO", mensaje=None) -> dict:
        ts_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            tags_act, _ = self._cargar_mapa_dinamico()
        except Exception:
            tags_act = []
        cip_y_agua = self._evaluar_cip_y_agua([], tags_act, cc_l4=None, conectado=False)
        return {
            "snap7_disponible": SNAP7_DISPONIBLE,
            "ip": self.ip,
            "puerto": 102,
            "rack": self.rack,
            "slot": self.slot,
            "db_consultado": self.db_numero,
            "db_size": self.DB_SIZE_BYTES,
            "conectado": False,
            "latencia_ms": None,
            "cpu_estado": cpu_estado,
            "cpu_info": dict(self._cached_cpu_info),
            "bloques": {"OB": 0, "FC": 0, "FB": 0, "DB": 0, "SDB": 0, "lista_db": [self.db_numero], "lista_fc": []},
            "memoria": {
                "entradas_i0_3_hex": "00 00 00 00",
                "entradas_i124_126_hex": "00 00 00",
                "salidas_q0_3_hex": "00 00 00 00",
                "salidas_q124_125_hex": "00 00",
                "marcas_m0_15_hex": "00 " * 16,
                "bits_i124": [],
                "bits_q124": [],
                "bits_m0_1": [],
                "marcas_decodificadas": {"MW0": 0, "MW2": 0, "MW4": 0, "MD8": 0, "MD12_real": 0.0},
                "activos_resumen": []
            },
            "db_datos": {
                "existe": False,
                "numero": self.db_numero,
                "nombre": "variables linea 1",
                "size_bytes": self.DB_SIZE_BYTES,
                "raw_hex": "",
                "decodificado": None,
                "mensaje": mensaje or f"Sin lectura de DB{self.db_numero}"
            },
            "ultima_lectura": ts_str,
            "error": None,
            "dbs_escaneados": [],
            "total_dbs_escaneados": 0,
            "alertas_globales_dbs": [],
            "total_alertas_globales_dbs": 0,
            "cambios_live": list(self._cambios_live),
            "cip_y_agua": cip_y_agua,
            "demora_l1": {
                "tiempo_demora_total_s": round(self._demora_acumulada_s, 1),
                "tiempo_demora_fmt": _formatear_duracion_hms(self._demora_acumulada_s),
                "en_demora": False,
                "parada_actual": None,
                "total_paradas": len(self.historial_paradas),
                "historial_paradas": list(self.historial_paradas),
            },
            "eventos": list(self.eventos)
        }

    def _puerto_accesible(self, ip: str, puerto: int = 102, timeout: float = 0.55) -> bool:
        """Comprobación TCP rápida antes de Snap7 para evitar bloqueos de 5-20s si el PLC está apagado."""
        try:
            with socket.create_connection((ip, puerto), timeout=timeout):
                return True
        except OSError:
            return False

    def _ensure_bg_thread(self):
        if self._bg_started:
            return
        with self._snapshot_lock:
            if self._bg_started:
                return
            self._bg_started = True
            self._bg_thread = threading.Thread(target=self._poll_loop, daemon=True, name="plc-banco-poller")
            self._bg_thread.start()

    def _poll_loop(self):
        """Hilo demonio dedicado a leer el PLC sin bloquear nunca los requests HTTP de Flask."""
        while True:
            self._force_requested = False
            conectado = False
            try:
                conectado = self._poll_once()
            except Exception as e:
                print("[PLC POLLER WARN]", e)
            finally:
                self._poll_done_event.set()

            wait_s = self._cache_ttl if conectado else self._backoff_s
            self._wake_event.wait(timeout=wait_s)
            self._wake_event.clear()

    def _log_evento(self, tipo: str, detalle: str):
        self.eventos.appendleft({
            "ts": datetime.now().strftime("%H:%M:%S"),
            "tipo": tipo,
            "detalle": detalle
        })

    def _desconectar_seguro(self):
        if self._client is not None:
            try:
                self._client.disconnect()
            except Exception:
                pass
            try:
                self._client.destroy()
            except Exception:
                pass
            self._client = None

    def _asegurar_conexion(self):
        """Mantiene la conexión Snap7 abierta y reconecta automáticamente si se perdió."""
        if self._client is not None:
            try:
                if self._client.get_connected():
                    return self._client
            except Exception:
                pass
            self._desconectar_seguro()

        if not self._puerto_accesible(self.ip, 102, timeout=0.55):
            raise OSError(f"PLC {self.ip}:102 inaccesible (timeout rápido 550ms)")

        client = snap7.client.Client()
        client.connect(self.ip, self.rack, self.slot)
        self._client = client
        self._cpu_info_loaded = False
        return self._client

    def _actualizar_tasa(self, ahora: float, conteo: int, arranque: bool, reset: bool) -> float:
        """Calcula paquetes/min a partir de la variación de conteop_paquetes (0..999 cíclico)."""
        if reset or not arranque:
            self._rate_window.clear()
            self._prev_sample_ts = ahora
            self._prev_conteo = conteo
            self._tasa_actual_pm = 0.0
            return 0.0

        if self._prev_sample_ts is not None and self._prev_conteo is not None:
            dt = ahora - self._prev_sample_ts
            if dt >= 0.25:
                if conteo >= self._prev_conteo:
                    delta = conteo - self._prev_conteo
                elif self._prev_conteo >= 900 and conteo <= 100:
                    # Wrap-around cíclico normal 999 -> 0
                    delta = (1000 - self._prev_conteo) + conteo
                else:
                    # Reset externo brusco
                    self._rate_window.clear()
                    delta = 0

                # Filtrar saltos irreales (> 300 paquetes en 1s)
                if 0 <= delta <= 300:
                    self._rate_window.append((ahora, dt, delta))

                # Mantener ventana de últimos ~12 segundos
                while len(self._rate_window) > 1 and (ahora - self._rate_window[0][0]) > 12.0:
                    self._rate_window.popleft()

                total_dt = sum(x[1] for x in self._rate_window)
                total_delta = sum(x[2] for x in self._rate_window)
                if total_dt > 0.4:
                    self._tasa_actual_pm = round((total_delta / total_dt) * 60.0, 1)

                self._prev_sample_ts = ahora
                self._prev_conteo = conteo
        else:
            self._prev_sample_ts = ahora
            self._prev_conteo = conteo

        return self._tasa_actual_pm

    def configurar(self, ip=None, rack=None, slot=None, db_numero=None):
        ip_norm = None
        if ip is not None and str(ip).strip():
            ip_norm = str(ip).strip()
            from seguridad import validar_ip_plc_permitida
            ok_ip, err_ip = validar_ip_plc_permitida(ip_norm)
            if not ok_ip:
                raise ValueError(err_ip or "IP de PLC no autorizada.")

        rack_val = None
        if rack is not None:
            rack_val = int(rack)
            if not (0 <= rack_val <= 7):
                raise ValueError("Rack PLC fuera de rango permitido (0..7).")

        slot_val = None
        if slot is not None:
            slot_val = int(slot)
            if not (0 <= slot_val <= 31):
                raise ValueError("Slot PLC fuera de rango permitido (0..31).")

        db_val = None
        if db_numero is not None:
            db_val = int(db_numero)
            if not (1 <= db_val <= 65535):
                raise ValueError("Número de DB PLC fuera de rango permitido (1..65535).")

        with self.lock:
            changed = False
            if ip_norm and ip_norm != self.ip:
                self.ip = ip_norm
                changed = True
            if rack_val is not None and rack_val != self.rack:
                self.rack = rack_val
                changed = True
            if slot_val is not None and slot_val != self.slot:
                self.slot = slot_val
                changed = True
            if db_val is not None:
                self.db_numero = db_val
            if changed:
                self._desconectar_seguro()
                self._rate_window.clear()
                self._prev_sample_ts = None
                self._prev_conteo = None
                self._tasa_actual_pm = 0.0
            self._backoff_s = 1.5
            self._last_read_ts = 0.0
        self._ensure_bg_thread()
        self._wake_event.set()

    def _poll_once(self) -> bool:
        """Ejecuta una lectura del PLC (solo en el hilo de fondo). Retorna True si está conectado."""
        with self.lock:
            ahora = time.time()
            resultado = self._crear_snapshot_base("DESCONECTADO", f"Sin lectura de DB{self.db_numero}")

            if not SNAP7_DISPONIBLE:
                resultado["error"] = "python-snap7 no está instalado en este entorno Python."
                self._backoff_s = self._max_backoff_s
                with self._snapshot_lock:
                    self._last_snapshot = resultado
                    self._last_read_ts = ahora
                return False

            t0 = time.perf_counter()
            ultimo_error = None
            # Solo 1 intento si el puerto TCP no responde; 2 intentos si había socket abierto que cayó
            estaba_conectado = self._client is not None
            max_intentos = 2 if estaba_conectado else 1
            for intento in range(max_intentos):
                try:
                    client = self._asegurar_conexion()

                    # Cargar info estática de CPU una sola vez tras conectar
                    if not self._cpu_info_loaded:
                        try:
                            cinfo = client.get_cpu_info()
                            self._cached_cpu_info["modelo"] = cinfo.ModuleTypeName.decode(errors="ignore").strip() or "CPU 313C"
                            self._cached_cpu_info["serial"] = cinfo.SerialNumber.decode(errors="ignore").strip()
                            self._cached_cpu_info["as_name"] = cinfo.ASName.decode(errors="ignore").strip()
                        except Exception:
                            pass
                        try:
                            oc = client.get_order_code()
                            self._cached_cpu_info["order_code"] = oc.OrderCode.decode(errors="ignore").strip()
                            self._cached_cpu_info["firmware"] = f"V{oc.V1}.{oc.V2}.{oc.V3}"
                        except Exception:
                            pass
                        self._cpu_info_loaded = True
                    resultado["cpu_info"] = dict(self._cached_cpu_info)

                    # Estado RUN / STOP de la CPU
                    try:
                        st = str(client.get_cpu_state())
                        if "Run" in st:
                            resultado["cpu_estado"] = "RUN"
                        elif "Stop" in st:
                            resultado["cpu_estado"] = "STOP"
                        else:
                            resultado["cpu_estado"] = st
                    except Exception:
                        resultado["cpu_estado"] = "DESCONOCIDO"

                    # 1. Autodescubrimiento de bloques DB y tamaño real (MC7Size) directo desde el PLC (cada 10s o al reconectar/forzar)
                    if (ahora - self._auto_scan_ts) > 10.0 or not self._auto_db_sizes:
                        try:
                            dbs_found = list(client.list_blocks_of_type(Block.DB, 200))
                            sizes_map = {}
                            for d_num in dbs_found:
                                try:
                                    binfo = client.get_block_info(Block.DB, int(d_num))
                                    mc7 = int(getattr(binfo, "MC7Size", 0) or 0)
                                    if mc7 > 0:
                                        sizes_map[int(d_num)] = mc7
                                except Exception:
                                    pass
                            self._auto_dbs_list = sorted(dbs_found)
                            self._auto_db_sizes = sizes_map
                            self._auto_scan_ts = ahora
                        except Exception:
                            pass

                    resultado["bloques"]["lista_db"] = list(self._auto_dbs_list) or [self.db_numero]
                    resultado["bloques"]["DB"] = len(self._auto_dbs_list) or 1
                    resultado["bloques"]["db_sizes"] = dict(self._auto_db_sizes)

                    # 2. Cargar tags/códigos opcionales desde SQLite (etiquetas humanas)
                    tags_activos, codigos_map = self._cargar_mapa_dinamico()
                    tags_db = [t for t in tags_activos if int(t.get("db_numero") or 0) == int(self.db_numero)]

                    # 3. Tamaño exacto de lectura: prioriza MC7Size autodescubierto del PLC (soporta 6B, 200B, 2000B sin tocar código)
                    plc_mc7_size = int(self._auto_db_sizes.get(int(self.db_numero), 0))
                    if plc_mc7_size > 0:
                        read_size = min(plc_mc7_size, 4096)
                    elif tags_db:
                        read_size = max(
                            int(t.get("byte_offset") or 0) + TIPO_BYTES_S7.get(str(t.get("tipo") or "INT").upper(), 2)
                            for t in tags_db
                        )
                    else:
                        read_size = self.DB_SIZE_BYTES

                    # Lectura estricta del tamaño real del DB (nunca fuera de los límites del bloque)
                    db_raw = bytes(client.db_read(self.db_numero, 0, read_size))
                    lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)

                    # 4. Extracción automática de TODOS los bits activos (1) y palabras (DBW) del bloque completo
                    tag_por_dir = {_direccion_tag_s7(t): t for t in tags_db}
                    bits_activos_auto = []
                    for byte_i, bval in enumerate(db_raw):
                        if bval == 0:
                            continue
                        for bit_i in range(8):
                            if (bval >> bit_i) & 1:
                                dir_b = f"DB{self.db_numero}.DBX{byte_i}.{bit_i}"
                                t_meta = tag_por_dir.get(dir_b)
                                bits_activos_auto.append({
                                    "direccion": dir_b,
                                    "byte": byte_i,
                                    "bit": bit_i,
                                    "nombre": (t_meta.get("nombre") if t_meta else dir_b),
                                    "rol": (t_meta.get("rol") if t_meta else "auto"),
                                    "codigo": (t_meta.get("codigo_asociado") if t_meta else None),
                                    "descripcion": (t_meta.get("descripcion") if t_meta else f"Bit activo {dir_b}"),
                                })

                    palabras_auto = []
                    for w_off in range(0, len(db_raw) - 1, 2):
                        w_val = struct.unpack(">h", db_raw[w_off:w_off + 2])[0]
                        dir_w = f"DB{self.db_numero}.DBW{w_off}"
                        t_meta = tag_por_dir.get(dir_w)
                        palabras_auto.append({
                            "direccion": dir_w,
                            "byte": w_off,
                            "valor": w_val,
                            "nombre": (t_meta.get("nombre") if t_meta else dir_w),
                            "rol": (t_meta.get("rol") if t_meta else "auto"),
                        })

                    tags_leidos = []
                    valores_por_nombre = {}
                    conteop_paquetes = 0
                    arranque_de_linea = False
                    reset_activo = False
                    falla_activa = False
                    codigo_parada = 0
                    velocidad_directa_plc = None
                    alarmas_activas = []
                    alarmas_definidas = []

                    for t in tags_db:
                        val = _decodificar_tag_s7(db_raw, t)
                        addr = _direccion_tag_s7(t)
                        rol = str(t.get("rol") or "otro").lower()
                        nom_t = str(t.get("nombre") or "")
                        valores_por_nombre[nom_t] = val
                        tags_leidos.append({
                            "id": t.get("id"),
                            "nombre": nom_t,
                            "direccion": addr,
                            "tipo": t.get("tipo"),
                            "rol": rol,
                            "valor": val,
                            "codigo_asociado": t.get("codigo_asociado"),
                            "descripcion": t.get("descripcion") or nom_t,
                        })
                        if rol == "conteo" and val is not None:
                            conteop_paquetes = int(val)
                        elif rol == "arranque" and val is not None:
                            arranque_de_linea = bool(val)
                        elif rol == "reset" and val is not None:
                            reset_activo = bool(val)
                        elif rol == "falla" and val is not None:
                            falla_activa = bool(val)
                        elif rol == "codigo_parada" and val is not None:
                            codigo_parada = int(val)
                        elif rol == "velocidad" and val is not None:
                            velocidad_directa_plc = float(val)
                        elif rol == "alarma":
                            cod_a = t.get("codigo_asociado")
                            txt_a = (codigos_map.get(int(cod_a), {}).get("descripcion") if cod_a is not None else None) or t.get("descripcion") or nom_t
                            item_a = {
                                "bit": addr,
                                "variable": nom_t,
                                "codigo": cod_a,
                                "texto": txt_a,
                                "activa": bool(val),
                            }
                            alarmas_definidas.append(item_a)
                            if bool(val):
                                alarmas_activas.append(item_a)

                    if alarmas_activas and not falla_activa:
                        falla_activa = True
                    estado_parada_info = traducir_codigo_parada_db2(codigo_parada, arranque_de_linea, falla_activa, codigos_map=codigos_map)
                    if alarmas_activas and codigo_parada == 0:
                        estado_parada_info = {
                            **estado_parada_info,
                            "texto": str(alarmas_activas[0].get("texto") or estado_parada_info["texto"]),
                            "nivel": "critico",
                        }

                    # Si la CPU está en STOP, hay falla_activa o arranque_de_linea es False -> forzar tasa/BPM a 0
                    en_marcha_efectiva = arranque_de_linea and (not falla_activa) and (resultado["cpu_estado"] == "RUN")
                    tasa_pm = self._actualizar_tasa(ahora, conteop_paquetes, en_marcha_efectiva, reset_activo)
                    if velocidad_directa_plc is not None and en_marcha_efectiva:
                        tasa_pm = round(velocidad_directa_plc, 1)
                    if not en_marcha_efectiva:
                        tasa_pm = 0.0
                    cajas_totales = int(conteop_paquetes // 24) if conteop_paquetes >= 0 else 0
                    cajas_por_hora = round((tasa_pm * 60.0) / 24.0, 1) if en_marcha_efectiva else 0.0

                    dec_out = {
                        **valores_por_nombre,
                        "conteop_paquetes": conteop_paquetes,
                        "arranque_de_linea": arranque_de_linea,
                        "reset": reset_activo,
                        "falla_activa": falla_activa,
                        "alarmas_activas": alarmas_activas,
                        "alarmas_definidas": alarmas_definidas,
                        "codigo_parada": codigo_parada,
                        "motivo_parada": estado_parada_info["texto"],
                        "nivel_estado": estado_parada_info["nivel"],
                        "equipo_afectado": estado_parada_info["equipo_afectado"],
                        "maquina_afectada": estado_parada_info["maquina_afectada"],
                        "tasa_por_min": tasa_pm,
                        "bpm": tasa_pm,
                        "cajas_totales": cajas_totales,
                        "cajas_por_hora": cajas_por_hora,
                        "tags_leidos": tags_leidos,
                        "bits_activos_auto": bits_activos_auto,
                        "palabras_auto": palabras_auto,
                        "total_bits_activos": len(bits_activos_auto),
                    }

                    resultado["conectado"] = True
                    resultado["latencia_ms"] = lat_ms
                    resultado["db_size"] = read_size
                    resultado["db_datos"] = {
                        "existe": True,
                        "numero": self.db_numero,
                        "nombre": f"DB{self.db_numero} (auto {read_size}B)",
                        "size_bytes": read_size,
                        "raw_hex": db_raw.hex(" ").upper(),
                        "decodificado": dec_out,
                        "tags_leidos": tags_leidos,
                        "bits_activos_auto": bits_activos_auto,
                        "palabras_auto": palabras_auto,
                        "mensaje": f"DB{self.db_numero} activo ({read_size} bytes auto) · {len(bits_activos_auto)} bits en 1 · {estado_parada_info['texto']}"
                    }

                    # 5. Escaneo automático multi-DB: lee y decodifica TODOS los bloques DB existentes en el PLC sin configuración manual
                    dbs_escaneados = []
                    alertas_globales_dbs = []
                    hora_cambio_str = datetime.now().strftime("%H:%M:%S")
                    lista_scan = list(self._auto_dbs_list) if self._auto_dbs_list else [self.db_numero]
                    for d_num in lista_scan[:64]:
                        d_int = int(d_num)
                        try:
                            tags_este_db = [t for t in tags_activos if int(t.get("db_numero") or 0) == d_int]
                            if d_int == int(self.db_numero):
                                raw_este = db_raw
                            else:
                                sz_este = int(self._auto_db_sizes.get(d_int, 0))
                                if sz_este <= 0:
                                    continue
                                raw_este = bytes(client.db_read(d_int, 0, min(sz_este, 2048)))
                            prev_este = self._prev_dbs_raw.get(d_int)
                            analisis = self._analizar_db_raw(
                                d_int, raw_este, tags_este_db,
                                prev_raw=prev_este, codigos_map=codigos_map
                            )
                            self._prev_dbs_raw[d_int] = raw_este
                            dbs_escaneados.append(analisis)
                            for cb in analisis.get("cambios_bits", [])[:16]:
                                self._cambios_live.appendleft({"ts": hora_cambio_str, **cb})
                            for cw in analisis.get("cambios_palabras", [])[:12]:
                                self._cambios_live.appendleft({"ts": hora_cambio_str, **cw})
                            for al in analisis.get("alertas_detectadas", []):
                                alertas_globales_dbs.append(al)
                                if al.get("nuevo"):
                                    self._log_evento(
                                        "ALERTA",
                                        f"Auto-detección DB{d_int} · {al['direccion']}: {al['texto']}"
                                    )
                        except Exception as e_db_scan:
                            dbs_escaneados.append({
                                "ok": False,
                                "db_numero": d_int,
                                "size_bytes": int(self._auto_db_sizes.get(d_int, 0)),
                                "raw_hex": "",
                                "bytes_hex": "",
                                "tiene_datos": False,
                                "tiene_alerta": False,
                                "total_alertas": 0,
                                "alertas_detectadas": [],
                                "cambio_reciente": False,
                                "cambios_bits": [],
                                "cambios_palabras": [],
                                "total_bits_activos": 0,
                                "total_bits_mapeados": 0,
                                "total_bits_sin_mapear": 0,
                                "bits_activos": [],
                                "palabras": [],
                                "ascii_cadenas": [],
                                "tags_leidos": [],
                                "variables": [],
                                "resumen": f"Error leyendo DB{d_int}: {str(e_db_scan)[:80]}",
                            })
                    resultado["dbs_escaneados"] = dbs_escaneados
                    resultado["total_dbs_escaneados"] = len(dbs_escaneados)
                    resultado["alertas_globales_dbs"] = alertas_globales_dbs
                    resultado["total_alertas_globales_dbs"] = len(alertas_globales_dbs)
                    resultado["cambios_live"] = list(self._cambios_live)

                    # 6. Diagnóstico SCADA dedicado para L4 · Carbocooler si se detectan sus DBs en este PLC
                    cc_l4 = self._evaluar_carbocooler_l4(dbs_escaneados, resultado["cpu_estado"])
                    resultado["carbocooler_l4"] = cc_l4
                    if cc_l4.get("detectado"):
                        arranque_de_linea = bool(cc_l4["produccion"])
                        falla_activa = bool(cc_l4["falla_critica"])
                        estado_parada_info = {
                            "codigo": 201 if cc_l4["falla_saturador"] else (202 if cc_l4["en_cip"] else 0),
                            "texto": cc_l4["causa"],
                            "nivel": cc_l4["nivel"],
                            "equipo_afectado": cc_l4["equipo_id"],
                            "maquina_afectada": cc_l4["equipo_nombre"],
                        }
                        dec_out["arranque_de_linea"] = arranque_de_linea
                        dec_out["falla_activa"] = falla_activa
                        dec_out["motivo_parada"] = cc_l4["causa"]
                        dec_out["nivel_estado"] = cc_l4["nivel"]
                        dec_out["equipo_afectado"] = cc_l4["equipo_id"]
                        dec_out["maquina_afectada"] = cc_l4["equipo_nombre"]

                    # 7. Evaluación unificada de CIP por línea (L1..L4) e Indicadores de Agua/Servicios en todos los DBs
                    resultado["cip_y_agua"] = self._evaluar_cip_y_agua(
                        dbs_escaneados, tags_activos, cc_l4=cc_l4, conectado=True
                    )

                    # Acumulador exacto de tiempo de demora e historial automático de paradas
                    # con apertura, cambio de causa y cierre automático cuando el PLC vuelve a producción.
                    ts_now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    hora_now_str = ts_now_str[11:19]
                    en_demora = bool(cc_l4["en_demora"]) if cc_l4.get("detectado") else (falla_activa or (not arranque_de_linea) or (resultado["cpu_estado"] != "RUN"))
                    if self._demora_tick_ts is not None:
                        dt_dem = max(0.0, min(15.0, ahora - self._demora_tick_ts))
                        if en_demora:
                            self._demora_acumulada_s += dt_dem
                    self._demora_tick_ts = ahora

                    if en_demora:
                        lin_par = cc_l4["linea"] if cc_l4.get("detectado") else "L1"
                        # Si no hay parada abierta o cambió el motivo/código, cerrar la previa (si existía) y abrir la nueva
                        if self._parada_actual is None:
                            db_pid = None
                            try:
                                db_pid = abrir_parada_plc(
                                    linea=lin_par,
                                    equipo_id=estado_parada_info["equipo_afectado"],
                                    maquina=estado_parada_info["maquina_afectada"],
                                    codigo=int(estado_parada_info.get("codigo", codigo_parada)),
                                    motivo=estado_parada_info["texto"],
                                    inicio_full=ts_now_str,
                                )
                            except Exception:
                                db_pid = None
                            self._parada_actual = {
                                "id": db_pid,
                                "linea": lin_par,
                                "inicio": hora_now_str,
                                "inicio_full": ts_now_str,
                                "inicio_ts": ahora,
                                "fin": None,
                                "duracion_s": 0.0,
                                "duracion_fmt": "00:00:00",
                                "codigo": int(estado_parada_info.get("codigo", codigo_parada)),
                                "maquina": estado_parada_info["maquina_afectada"],
                                "equipo_id": estado_parada_info["equipo_afectado"],
                                "motivo": estado_parada_info["texto"],
                                "causa_wcm": "",
                                "observaciones": "",
                                "clasificado_por": "",
                                "activa": True,
                            }
                        elif (
                            int(self._parada_actual["codigo"]) != int(estado_parada_info.get("codigo", codigo_parada))
                            or str(self._parada_actual.get("motivo") or "") != str(estado_parada_info["texto"])
                            or (bool(falla_activa) and not self._plc_falla_activa_prev)
                        ):
                            dur_prev = max(1.0, round(ahora - self._parada_actual["inicio_ts"], 1))
                            try:
                                cerrar_parada_plc(self._parada_actual.get("id"), ts_now_str, dur_prev)
                            except Exception:
                                pass
                            cerrada = dict(self._parada_actual)
                            cerrada["fin"] = hora_now_str
                            cerrada["duracion_s"] = dur_prev
                            cerrada["duracion_fmt"] = _formatear_duracion_hms(dur_prev)
                            cerrada["activa"] = False
                            cerrada.pop("inicio_ts", None)
                            self.historial_paradas.appendleft(cerrada)
                            db_pid = None
                            try:
                                db_pid = abrir_parada_plc(
                                    linea=lin_par,
                                    equipo_id=estado_parada_info["equipo_afectado"],
                                    maquina=estado_parada_info["maquina_afectada"],
                                    codigo=int(estado_parada_info.get("codigo", codigo_parada)),
                                    motivo=estado_parada_info["texto"],
                                    inicio_full=ts_now_str,
                                )
                            except Exception:
                                db_pid = None
                            self._parada_actual = {
                                "id": db_pid,
                                "linea": lin_par,
                                "inicio": hora_now_str,
                                "inicio_full": ts_now_str,
                                "inicio_ts": ahora,
                                "fin": None,
                                "duracion_s": 0.0,
                                "duracion_fmt": "00:00:00",
                                "codigo": int(estado_parada_info.get("codigo", codigo_parada)),
                                "maquina": estado_parada_info["maquina_afectada"],
                                "equipo_id": estado_parada_info["equipo_afectado"],
                                "motivo": estado_parada_info["texto"],
                                "causa_wcm": "",
                                "observaciones": "",
                                "clasificado_por": "",
                                "activa": True,
                            }
                        else:
                            dur_cur = max(0.0, round(ahora - self._parada_actual["inicio_ts"], 1))
                            self._parada_actual["duracion_s"] = dur_cur
                            self._parada_actual["duracion_fmt"] = _formatear_duracion_hms(dur_cur)
                    else:
                        if self._parada_actual is not None:
                            dur_fin = max(1.0, round(ahora - self._parada_actual["inicio_ts"], 1))
                            try:
                                cerrar_parada_plc(self._parada_actual.get("id"), ts_now_str, dur_fin)
                            except Exception:
                                pass
                            cerrada = dict(self._parada_actual)
                            cerrada["fin"] = hora_now_str
                            cerrada["duracion_s"] = dur_fin
                            cerrada["duracion_fmt"] = _formatear_duracion_hms(dur_fin)
                            cerrada["activa"] = False
                            cerrada.pop("inicio_ts", None)
                            self.historial_paradas.appendleft(cerrada)
                            self._parada_actual = None

                    parada_act_out = None
                    if self._parada_actual is not None:
                        parada_act_out = {k: v for k, v in self._parada_actual.items() if k != "inicio_ts"}

                    resultado["demora_l1"] = {
                        "tiempo_demora_total_s": round(self._demora_acumulada_s, 1),
                        "tiempo_demora_fmt": _formatear_duracion_hms(self._demora_acumulada_s),
                        "en_demora": en_demora,
                        "parada_actual": parada_act_out,
                        "total_paradas": len(self.historial_paradas) + (1 if parada_act_out else 0),
                        "historial_paradas": ([parada_act_out] if parada_act_out else []) + list(self.historial_paradas),
                    }

                    # Sincronizar automáticamente la falla real del PLC con la tabla paradas del Dashboard:
                    # - Si el bit falla_activa sube (False -> True) o cambia el código de falla: abrir parada en Dashboard
                    # - Si el bit falla_activa baja (True -> False): cerrar parada automáticamente para quitar la falla del Dashboard
                    try:
                        if falla_activa and (not self._plc_falla_activa_prev or codigo_parada != self._plc_codigo_parada_prev):
                            if self._plc_falla_activa_prev and codigo_parada != self._plc_codigo_parada_prev:
                                verificar_y_cerrar_parada_abierta(ts_now_str, linea="L1")
                            registrar_parada(
                                inicio=ts_now_str,
                                fin=None,
                                causa=f"{estado_parada_info['maquina_afectada']}: {estado_parada_info['texto']}",
                                linea="L1",
                                turno=turno_actual(),
                                tipo_parada="Operativa",
                                operador="PLC Línea 1",
                                comentarios="Alerta detectada automáticamente por el PLC de Línea 1",
                            )
                        elif (not falla_activa) and self._plc_falla_activa_prev:
                            verificar_y_cerrar_parada_abierta(ts_now_str, linea="L1")
                    except Exception as e_sync_p:
                        print("[PLC PARADA SYNC WARN]", e_sync_p)
                    self._plc_falla_activa_prev = bool(falla_activa)
                    self._plc_codigo_parada_prev = int(codigo_parada)

                    # Registrar eventos solo en transiciones importantes (conexión, arranque/parada, reset, fallas, STOP)
                    sig = (resultado["cpu_estado"], arranque_de_linea, reset_activo, falla_activa, codigo_parada)
                    if self._prev_state_sig is None:
                        self._log_evento(
                            "CONEXION",
                            f"Conectado a DB{self.db_numero} ({self.ip}) en {lat_ms} ms · conteop_paquetes={conteop_paquetes} · arranque={arranque_de_linea} · cod_parada={codigo_parada}"
                        )
                    elif sig != self._prev_state_sig:
                        nivel_ev = "ERROR" if (falla_activa or codigo_parada != 0) else "CAMBIO_ESTADO"
                        self._log_evento(
                            nivel_ev,
                            f"DB{self.db_numero} · {estado_parada_info['texto']} (Cod={codigo_parada}) · arranque={arranque_de_linea} · falla={falla_activa} · reset={reset_activo} · conteo={conteop_paquetes}"
                        )
                    self._prev_state_sig = sig
                    self._backoff_s = 1.5
                    ultimo_error = None
                    break

                except Exception as e:
                    ultimo_error = e
                    self._desconectar_seguro()
                    if intento == 0 and max_intentos > 1:
                        continue

            if ultimo_error is not None:
                resultado["error"] = str(ultimo_error)
                resultado["cpu_estado"] = "RECONECTANDO"
                resultado["db_datos"]["mensaje"] = f"Sin conexión a DB{self.db_numero} ({self.ip}): reintento en {int(round(self._backoff_s))}s"
                self._tasa_actual_pm = 0.0
                if self._prev_state_sig is not None:
                    self._log_evento("ERROR", f"Conexión perdida con {self.ip} (reintento automático activo): {ultimo_error}")
                    self._prev_state_sig = None
                self._backoff_s = min(self._max_backoff_s, round(self._backoff_s * 1.8, 1))

            resultado["eventos"] = list(self.eventos)
            with self._snapshot_lock:
                self._last_snapshot = resultado
                self._last_read_ts = ahora
            return resultado["conectado"]

    def leer_estado(self, forzar=False) -> dict:
        """Retorna el último snapshot del PLC sin bloquear los requests HTTP."""
        self._ensure_bg_thread()
        if forzar:
            self._backoff_s = 1.5
            self._force_requested = True
            self._poll_done_event.clear()
            self._wake_event.set()
            # Espera acotada (máx 1.0s) solo cuando el usuario pide lectura manual explícita
            self._poll_done_event.wait(timeout=1.0)
        with self._snapshot_lock:
            return dict(self._last_snapshot)


# ══════════════════════════════════════════════════════════════════════════════
# SIMULADOR DE LAS 4 LÍNEAS SCADA (CON VELOCIDADES NOMINALES DE SQLITE)
# ══════════════════════════════════════════════════════════════════════════════

CATALOGO_FALLAS_SIM = {
    "alimentacion": ["Falta de envases en tolva", "Atasco en capa de despaletizado", "Sensor fotoeléctrico obstruido"],
    "critico": ["Atasco en estrella de salida", "Baja presión de producto / CO2", "Puerta de seguridad abierta", "Falla de variador principal"],
    "transporte": ["Acumulación alta en transportador", "Térmico de motor cinta disparado"],
    "final": ["Falta de film / lámina termoencogible", "Paleta desalineada en mesa elevadora", "Parada de emergencia en zona paletizado"],
    "auxiliar": ["Falta de etiquetas en bobina", "Error de lectura de código"]
}


class SinopticoSimulador4Lineas:
    """
    Mantiene el estado en tiempo real (simulado con física básica de línea) de las
    4 Líneas de Envasado y cada equipo/PLC del inventario SCADA de Planta Minalba.
    """
    def __init__(self):
        self.lock = threading.Lock()
        self.activo = True
        self.auto_sync_dashboard = False
        self.velocidad_sim = 1
        self._last_tick = time.time()
        self.log_tramas = deque(maxlen=80)
        self.estado_lineas = {}
        self._cfg_cache = None
        self._cfg_cache_ts = 0.0
        self._cfg_cache_ttl = 5.0
        self._db_sim_stats_cache = None
        self._db_sim_stats_ts = 0.0
        self._db_sim_stats_ttl = 5.0
        self.overrides_equipos = get_config_equipos_sinoptico()
        self._inicializar_estado()

    def _get_cfg_cached(self, force: bool = False) -> dict:
        ahora = time.time()
        if not force and self._cfg_cache is not None and (ahora - self._cfg_cache_ts) < self._cfg_cache_ttl:
            return self._cfg_cache
        self._cfg_cache = get_config_lineas_frontend()
        self._cfg_cache_ts = ahora
        return self._cfg_cache

    def _get_db_sim_stats_cached(self, force: bool = False) -> dict:
        ahora = time.time()
        if not force and self._db_sim_stats_cache is not None and (ahora - self._db_sim_stats_ts) < self._db_sim_stats_ttl:
            return self._db_sim_stats_cache
        self._db_sim_stats_cache = contar_datos_simulacion_sinoptico()
        self._db_sim_stats_ts = ahora
        return self._db_sim_stats_cache

    def _invalidar_cache_sim_stats(self):
        self._db_sim_stats_ts = 0.0

    def invalidar_cache_config(self):
        self._cfg_cache_ts = 0.0

    def _cargar_velocidad_nominal(self, linea_id: str, cfg_all: dict) -> dict:
        cfg = cfg_all.get(linea_id, {})
        prods = cfg.get("productos") or []
        sku_def = str(cfg.get("skuDefault") or "").strip()
        fmt = str(cfg.get("formatoPpal") or "").strip()
        prod_activo = None
        if sku_def:
            prod_activo = next((p for p in prods if str(p.get("codigo") or "") == sku_def), None)
        if not prod_activo:
            if linea_id == "L2" and ("1.5" in fmt or "1,5" in fmt):
                prod_activo = next((p for p in prods if "1.5" in str(p.get("formato") or "") or "1,5" in str(p.get("sku") or "")), None)
            elif linea_id == "L4" and ("1 lt" in fmt.lower() or "1.0" in fmt or "1000" in fmt or "1l" in fmt.lower()):
                prod_activo = next((p for p in prods if "1.0" in str(p.get("formato") or "") or "1L" in str(p.get("sku") or "").upper()), None)
        if not prod_activo:
            prod_activo = prods[0] if prods else {}

        vel_bph_raw = float(prod_activo.get("velNominalBph") or 0)
        vel_bpm_raw = float(prod_activo.get("velNominalBpm") or 200)
        vel_bph = vel_bph_raw if vel_bph_raw > 0 else round(vel_bpm_raw * 60.0, 1)
        vel_bpm = round(vel_bph / 60.0, 1)
        unid_caja = max(1, int(prod_activo.get("unidadesPorCaja") or 24))
        caj_paleta = max(1, int(prod_activo.get("cajasPorPaleta") or cfg.get("cajasPorPaleta") or 60))
        caj_h_base = float(prod_activo.get("cajasHoraBase") or cfg.get("cajasHoraBase") or 600)
        caj_h_nominal_100 = round(float(prod_activo.get("velNominalCjH") or (vel_bph / unid_caja)), 1)
        pal_h_nominal_100 = round(caj_h_nominal_100 / caj_paleta, 2)

        formato_actual = ""
        formatos_disp = []
        if linea_id == "L2":
            es_15 = ("1.5" in fmt or "1,5" in fmt or str(prod_activo.get("codigo") or "") == "95722")
            formato_actual = "1.5L" if es_15 else "600ml"
            formatos_disp = [
                {"id": "600ml", "label": "600 ml", "vn_cj_h": 1042},
                {"id": "1.5L",  "label": "1,5 L",  "vn_cj_h": 1167},
            ]
        elif linea_id == "L4":
            p_fmt = str(prod_activo.get("formato") or fmt).lower()
            es_1l = ("1.0" in p_fmt or "1 lt" in p_fmt or "1000" in p_fmt or str(prod_activo.get("codigo") or "") in ("1017271", "1017272", "1017273"))
            formato_actual = "1L" if es_1l else "500ml"
            formatos_disp = [
                {"id": "500ml", "label": "500 ml",  "vn_cj_h": 1083},
                {"id": "1L",    "label": "1000 ml", "vn_cj_h": 1167},
            ]

        return {
            "nombre": cfg.get("nombre") or f"Línea {linea_id}",
            "formato": fmt or prod_activo.get("formato") or "",
            "formato_actual": formato_actual,
            "formatos_disponibles": formatos_disp,
            "sku_codigo": str(prod_activo.get("codigo") or sku_def),
            "sku": prod_activo.get("sku") or "",
            "vel_nominal_bpm": vel_bpm,
            "vel_nominal_bph": int(round(vel_bph)),
            "unidades_por_caja": unid_caja,
            "cajas_por_paleta": caj_paleta,
            "cajas_hora_base": caj_h_base,
            "cajas_hora_nominal_100": caj_h_nominal_100,
            "paletas_hora_nominal_100": pal_h_nominal_100,
            "meta_default": int(cfg.get("metaDefault") or 50),
            "objetivo_pct": float(prod_activo.get("prodObjetivoPct") or 65.0)
        }

    def _inicializar_estado(self):
        cfg_all = get_config_lineas_frontend()
        for lid, topo in TOPOLOGIA_PLANTAS.items():
            nom = self._cargar_velocidad_nominal(lid, cfg_all)
            equipos_state = {}
            for eq in topo["equipos"]:
                tiene_horno = bool(eq.get("tiene_horno", False))
                ov_init = self.overrides_equipos.get(eq["id"]) or {}
                temp_init = (
                    round(float(ov_init["temperatura_base"]), 1)
                    if (tiene_horno and ov_init.get("temperatura_base") is not None)
                    else (round(random.uniform(170.0, 182.0), 1) if tiene_horno else None)
                )
                equipos_state[eq["id"]] = {
                    "estado": "RUN" if eq["tiene_ethernet"] else "SIN_CP",
                    "falla_inyectada": None,
                    "codigo_parada": 0,
                    "velocidad_bpm": round(nom["vel_nominal_bpm"] * random.uniform(0.86, 0.95), 1) if eq["tiene_ethernet"] else 0.0,
                    "buffer_pct": 85.0,
                    "temperatura_c": temp_init,
                    "botellas_turno": int(nom["vel_nominal_bpm"] * random.uniform(18, 35)),
                    "cajas_turno": 0,
                    "paletas_turno": 0,
                    "latencia_ms": round(random.uniform(1.1, 3.8), 1) if eq["tiene_ethernet"] else None
                }
                eq_s = equipos_state[eq["id"]]
                eq_s["cajas_turno"] = int(eq_s["botellas_turno"] // max(1, nom["unidades_por_caja"]))
                eq_s["paletas_turno"] = round(eq_s["cajas_turno"] / max(1, nom["cajas_por_paleta"]), 1)

            bot_por_pal = max(1, nom["unidades_por_caja"] * nom["cajas_por_paleta"])
            self.estado_lineas[lid] = {
                "botellas_linea": int(nom["vel_nominal_bpm"] * random.uniform(22, 42)),
                "botellas_paleta_actual": round(bot_por_pal * random.uniform(0.45, 0.78), 1),
                "cajas_perdidas": 0.0,
                "paradas_turno": random.randint(0, 2),
                "paletas_enviadas_db": 0,
                "cajas_enviadas_db": 0,
                "ultimo_envio_db": None,
                "fallas_inicio": {},
                "equipos": equipos_state
            }
        self._registrar_trama("SISTEMA", "ALL", "Simulador SCADA 4 Líneas inicializado con velocidades nominales oficiales de SQLite")

    def _resolver_equipo_config(self, eq: dict, nom: dict) -> dict:
        """Combina los valores por defecto de la topología con overrides reales guardados en SQLite."""
        ov = self.overrides_equipos.get(eq["id"]) or {}
        tiene_ov = bool(ov)
        base_nom_bpm = float(nom["vel_nominal_bpm"] or 1.0)
        base_nom_bph = float(nom["vel_nominal_bph"] or base_nom_bpm * 60.0)

        if ov.get("vel_nominal_bph") is not None and float(ov["vel_nominal_bph"]) > 0:
            eq_nom_bph = int(round(float(ov["vel_nominal_bph"])))
            eq_nom_bpm = round(float(ov["vel_nominal_bpm"]), 1) if ov.get("vel_nominal_bpm") else round(eq_nom_bph / 60.0, 1)
            factor_nom = round(eq_nom_bpm / base_nom_bpm, 3) if base_nom_bpm > 0 else 1.0
        elif ov.get("vel_nominal_bpm") is not None and float(ov["vel_nominal_bpm"]) > 0:
            eq_nom_bpm = round(float(ov["vel_nominal_bpm"]), 1)
            eq_nom_bph = int(round(eq_nom_bpm * 60.0))
            factor_nom = round(eq_nom_bpm / base_nom_bpm, 3) if base_nom_bpm > 0 else 1.0
        elif ov.get("factor_nominal") is not None and float(ov["factor_nominal"]) > 0:
            factor_nom = round(float(ov["factor_nominal"]), 3)
            eq_nom_bph = int(round(base_nom_bph * factor_nom))
            eq_nom_bpm = round(eq_nom_bph / 60.0, 1)
        else:
            factor_nom = float(eq.get("factor_nominal", 1.0))
            eq_nom_bph = int(round(base_nom_bph * factor_nom))
            eq_nom_bpm = round(eq_nom_bph / 60.0, 1)

        etiqueta_v = ov.get("etiqueta_curva_v") or eq.get("etiqueta_curva_v") or f"{int(round(factor_nom * 100))}%"
        obs = ov.get("observaciones") or eq.get("observaciones") or ""
        return {
            "tiene_config_personalizada": tiene_ov,
            "factor_nominal": factor_nom,
            "vel_nominal_bpm": eq_nom_bpm,
            "vel_nominal_bph": eq_nom_bph,
            "etiqueta_curva_v": etiqueta_v,
            "observaciones": obs,
            "temperatura_base": float(ov["temperatura_base"]) if ov.get("temperatura_base") is not None else None,
            "presion_base": float(ov["presion_base"]) if ov.get("presion_base") is not None else None,
        }

    def guardar_config_equipo(self, linea_id: str, equipo_id: str, payload: dict) -> dict:
        """Guarda datos nominales/reales editados de una máquina en SQLite y los aplica al simulador."""
        with self.lock:
            lid = str(linea_id or "").upper()
            if lid not in TOPOLOGIA_PLANTAS:
                return {"ok": False, "error": "Línea inválida"}
            eq_meta = next((e for e in TOPOLOGIA_PLANTAS[lid]["equipos"] if e["id"] == equipo_id), None)
            if not eq_meta:
                return {"ok": False, "error": "Equipo no encontrado"}

            cfg_all = get_config_lineas_frontend()
            nom = self._cargar_velocidad_nominal(lid, cfg_all)

            def _num_opt(key, min_v=None, max_v=None):
                val = payload.get(key)
                if val in (None, ""):
                    return None
                num = float(val)
                if min_v is not None and num < min_v:
                    num = min_v
                if max_v is not None and num > max_v:
                    num = max_v
                return num

            vel_cj_h = _num_opt("vel_nominal_cj_h", 1.0, 20000.0)
            vel_bpm = _num_opt("vel_nominal_bpm", 1.0, 5000.0)
            vel_bph = _num_opt("vel_nominal_bph", 60.0, 300000.0)
            factor_pct = _num_opt("factor_curva_pct", 10.0, 300.0)
            factor_nom = _num_opt("factor_nominal", 0.1, 3.0)
            if factor_pct is not None and factor_nom is None:
                factor_nom = round(factor_pct / 100.0, 3)

            if vel_cj_h is not None:
                vel_bph = round(vel_cj_h * max(1, int(nom["unidades_por_caja"])))
                vel_bpm = round(vel_bph / 60.0, 1)
            elif vel_bpm is not None and vel_bph is None:
                vel_bph = round(vel_bpm * 60.0)
            elif vel_bph is not None and vel_bpm is None:
                vel_bpm = round(vel_bph / 60.0, 1)
            elif vel_bpm is None and vel_bph is None and factor_nom is not None:
                vel_bph = round(nom["vel_nominal_bph"] * factor_nom)
                vel_bpm = round(vel_bph / 60.0, 1)

            if vel_bpm is not None and nom["vel_nominal_bpm"] > 0:
                factor_nom = round(vel_bpm / nom["vel_nominal_bpm"], 3)

            tiene_horno = bool(eq_meta.get("tiene_horno", False))
            temp_base = _num_opt("temperatura_base", 0.0, 320.0) if tiene_horno else None
            obs = payload.get("observaciones")

            saved = guardar_config_equipo_sinoptico(
                equipo_id=equipo_id,
                linea=lid,
                vel_nominal_bpm=vel_bpm,
                vel_nominal_bph=vel_bph,
                factor_nominal=factor_nom,
                temperatura_base=temp_base,
                presion_base=None,
                etiqueta_curva_v=None,
                observaciones=obs,
            )
            self.overrides_equipos[equipo_id] = saved

            # Actualizar inmediatamente temperatura del horno si aplica
            st = self.estado_lineas[lid]["equipos"][equipo_id]
            if tiene_horno and temp_base is not None:
                st["temperatura_c"] = round(temp_base, 1)

            cj_h_log = round(float(vel_bph) / max(1, int(nom["unidades_por_caja"])), 1) if vel_bph else "--"
            self._registrar_trama(
                "CONFIG",
                lid,
                f"Parámetros reales actualizados en {eq_meta['nombre']}: {cj_h_log} cj/h · {int(vel_bph) if vel_bph else '--'} bph ({vel_bpm or '--'} bpm)",
                "INFO",
            )
            return {"ok": True, "linea": lid, "equipo_id": equipo_id, "config": saved}

    def restablecer_config_equipo(self, linea_id: str, equipo_id: str) -> dict:
        """Restaura la configuración por defecto de un equipo eliminando su override en SQLite."""
        with self.lock:
            lid = str(linea_id or "").upper()
            if lid not in TOPOLOGIA_PLANTAS:
                return {"ok": False, "error": "Línea inválida"}
            eq_meta = next((e for e in TOPOLOGIA_PLANTAS[lid]["equipos"] if e["id"] == equipo_id), None)
            if not eq_meta:
                return {"ok": False, "error": "Equipo no encontrado"}
            restablecer_config_equipo_sinoptico(equipo_id)
            self.overrides_equipos.pop(equipo_id, None)
            self._registrar_trama("CONFIG", lid, f"Parámetros de {eq_meta['nombre']} restablecidos por defecto", "INFO")
            return {"ok": True, "linea": lid, "equipo_id": equipo_id}

    def _registrar_trama(self, origen: str, linea: str, mensaje: str, nivel="INFO"):
        self.log_tramas.appendleft({
            "ts": datetime.now().strftime("%H:%M:%S"),
            "origen": origen,
            "linea": linea,
            "nivel": nivel,
            "mensaje": mensaje
        })

    def toggle_simulacion(self, activar=None) -> bool:
        with self.lock:
            if activar is None:
                self.activo = not self.activo
            else:
                self.activo = bool(activar)
            self._last_tick = time.time()
            self._registrar_trama("CONTROL", "ALL", f"Simulación {'INICIADA' if self.activo else 'PAUSADA'}", "INFO")
            return self.activo

    def configurar_auto_sync(self, activar=None, velocidad_sim=None) -> dict:
        with self.lock:
            if activar is not None:
                self.auto_sync_dashboard = bool(activar)
                if self.auto_sync_dashboard and not self.activo:
                    self.activo = True
                self._registrar_trama(
                    "DASHBOARD-SYNC",
                    "ALL",
                    f"Auto-subida SIMULADA Paletizado → Dashboard {'ACTIVADA' if self.auto_sync_dashboard else 'DESACTIVADA'} (velocidad {self.velocidad_sim}x)",
                    "SYNC" if self.auto_sync_dashboard else "INFO",
                )
            if velocidad_sim is not None:
                v = int(velocidad_sim)
                if v not in (1, 15, 30, 60):
                    v = max(1, min(60, v))
                self.velocidad_sim = v
                self._registrar_trama(
                    "CONTROL",
                    "ALL",
                    f"Velocidad de simulación ajustada a {self.velocidad_sim}x",
                    "INFO",
                )
            self._last_tick = time.time()
            return {
                "ok": True,
                "auto_sync_dashboard": self.auto_sync_dashboard,
                "velocidad_sim": self.velocidad_sim,
                "simulacion_activa": self.activo,
            }

    def _subir_paleta_simulada_a_dashboard(self, lid: str, nom: dict, topo: dict, origen_manual: bool = False) -> dict:
        """
        Registra automáticamente 1 paleta terminada desde el Paletizado en cortes_produccion
        (exclusivamente en modo simulación, etiquetada [SIM-SCADA] para limpieza segura).
        """
        paletizador = next((e for e in reversed(topo["equipos"]) if e.get("rol") == "final"), topo["equipos"][-1])
        ts_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        turno_act = turno_actual()
        caj_pal = max(1, int(nom["cajas_por_paleta"]))
        pal_h_nom = max(0.5, float(nom.get("paletas_hora_nominal_100") or 10.0))
        min_op_paleta = round(60.0 / pal_h_nom, 2)
        ip_lbl = paletizador.get("ip") or "PLC Simulado"
        modo_lbl = "Pulso demo +1 paleta" if origen_manual else f"Automático {self.velocidad_sim}x"

        corte_id = registrar_corte(
            linea=lid,
            timestamp=ts_now,
            turno=turno_act,
            lote="SIM-SCADA",
            producto=nom.get("sku") or f"Producto {lid}",
            meta_paletas=nom.get("meta_default", 50),
            paletas_corte=1,
            cajas_por_paleta=caj_pal,
            minutos_operativos=min_op_paleta,
            operador="PLC Paletizado (SIM)",
            observaciones=f"[SIM-SCADA] Paleta automática desde {paletizador['nombre']} ({ip_lbl}) · {modo_lbl} · Sin talonario",
        )

        lin_st = self.estado_lineas[lid]
        lin_st["paletas_enviadas_db"] += 1
        lin_st["cajas_enviadas_db"] += caj_pal
        envio = {
            "ts": datetime.now().strftime("%H:%M:%S"),
            "epoch": time.time(),
            "corte_id": corte_id,
            "paleta_num": lin_st["paletas_enviadas_db"],
            "cajas": caj_pal,
            "equipo": paletizador["nombre"],
        }
        lin_st["ultimo_envio_db"] = envio
        self._invalidar_cache_sim_stats()
        self._registrar_trama(
            paletizador.get("ip") or paletizador["nombre"],
            lid,
            f"PALETA #{corte_id} (+1 pal / +{caj_pal} cj) enviada automáticamente al Dashboard desde {paletizador['nombre']} (Sin talonario)",
            "SYNC",
        )
        return envio

    def forzar_paleta_simulada(self, linea_id: str) -> dict:
        """Simula de inmediato la salida de 1 paleta terminada en Paletizado y la sube al Dashboard."""
        with self.lock:
            lid = linea_id.upper()
            if lid not in TOPOLOGIA_PLANTAS:
                return {"ok": False, "error": "Línea inválida"}
            cfg_all = get_config_lineas_frontend()
            nom = self._cargar_velocidad_nominal(lid, cfg_all)
            topo = TOPOLOGIA_PLANTAS[lid]
            lin_st = self.estado_lineas[lid]
            bot_por_pal = max(1, nom["unidades_por_caja"] * nom["cajas_por_paleta"])
            lin_st["botellas_linea"] += bot_por_pal
            lin_st["botellas_paleta_actual"] = 0.0
            envio = self._subir_paleta_simulada_a_dashboard(lid, nom, topo, origen_manual=True)
            return {"ok": True, "linea": lid, "envio": envio}

    def limpiar_simulacion_dashboard(self, linea_id: str = None) -> dict:
        """Borra únicamente los datos marcados [SIM-SCADA] en SQLite y reinicia los contadores de demo."""
        with self.lock:
            lid = linea_id.upper() if linea_id else None
            res = limpiar_datos_simulacion_sinoptico(lid)
            self._invalidar_cache_sim_stats()
            targets = [lid] if (lid and lid in self.estado_lineas) else list(self.estado_lineas.keys())
            for k in targets:
                self.estado_lineas[k]["paletas_enviadas_db"] = 0
                self.estado_lineas[k]["cajas_enviadas_db"] = 0
                self.estado_lineas[k]["ultimo_envio_db"] = None
            self._registrar_trama(
                "DASHBOARD-SYNC",
                lid or "ALL",
                f"Limpieza de datos [SIM-SCADA]: {res['cortes_eliminados']} paletas y {res['paradas_eliminadas']} paradas de prueba eliminadas del Dashboard",
                "INFO",
            )
            return {"ok": True, **res}

    def inyectar_falla(self, linea_id: str, equipo_id: str, causa: str = None) -> dict:
        with self.lock:
            lid = linea_id.upper()
            if lid not in TOPOLOGIA_PLANTAS:
                return {"ok": False, "error": "Línea inválida"}
            eq_meta = next((e for e in TOPOLOGIA_PLANTAS[lid]["equipos"] if e["id"] == equipo_id), None)
            if not eq_meta:
                return {"ok": False, "error": "Equipo no encontrado"}

            st = self.estado_lineas[lid]["equipos"][equipo_id]
            causa_txt = causa or random.choice(CATALOGO_FALLAS_SIM.get(eq_meta["rol"], ["Parada de equipo"]))
            st["falla_inyectada"] = causa_txt
            st["estado"] = "FALLA"
            st["codigo_parada"] = random.choice([101, 102, 103, 204])
            st["velocidad_bpm"] = 0.0
            self.estado_lineas[lid]["paradas_turno"] += 1
            self.estado_lineas[lid]["fallas_inicio"][equipo_id] = {
                "inicio_str": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "inicio_ts": time.time(),
                "causa": causa_txt,
                "equipo": eq_meta["nombre"],
                "codigo": st["codigo_parada"],
            }

            self._registrar_trama(
                eq_meta["ip"] or eq_meta["nombre"],
                lid,
                f"FALLA en {eq_meta['nombre']}: {causa_txt} (DB1.DBX0.1=1, DB1.DBW4={st['codigo_parada']})",
                "ALERTA"
            )
            return {"ok": True, "linea": lid, "equipo": eq_meta["nombre"], "causa": causa_txt}

    def restablecer_equipo(self, linea_id: str, equipo_id: str = None) -> dict:
        with self.lock:
            lid = linea_id.upper()
            if lid not in TOPOLOGIA_PLANTAS:
                return {"ok": False, "error": "Línea inválida"}
            fallas_inicio = self.estado_lineas[lid]["fallas_inicio"]
            for eq_meta in TOPOLOGIA_PLANTAS[lid]["equipos"]:
                if equipo_id and eq_meta["id"] != equipo_id:
                    continue
                st = self.estado_lineas[lid]["equipos"][eq_meta["id"]]
                f_info = fallas_inicio.pop(eq_meta["id"], None)
                if f_info and self.auto_sync_dashboard:
                    dur_s = max(15.0, round((time.time() - f_info["inicio_ts"]) * self.velocidad_sim, 1))
                    fin_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    try:
                        registrar_parada(
                            inicio=f_info["inicio_str"],
                            fin=fin_str,
                            causa=f"{f_info['equipo']}: {f_info['causa']}",
                            linea=lid,
                            turno=turno_actual(),
                            duracion_s=dur_s,
                            tipo_parada="Operativa",
                            operador="PLC SCADA (SIM)",
                            comentarios=f"[SIM-SCADA] Parada automática detectada en {f_info['equipo']} (Código {f_info['codigo']})",
                        )
                        self._invalidar_cache_sim_stats()
                        self._registrar_trama(
                            "DASHBOARD-SYNC",
                            lid,
                            f"PARADA registrada automáticamente en Dashboard ({f_info['equipo']} · {round(dur_s / 60.0, 1)} min)",
                            "SYNC",
                        )
                    except Exception as e_p:
                        print("[PLC SIM] Error registrando parada simulada:", e_p)
                st["falla_inyectada"] = None
                st["codigo_parada"] = 0
                st["estado"] = "RUN" if eq_meta["tiene_ethernet"] else "SIN_CP"
            self._registrar_trama("OPERADOR", lid, f"Restablecimiento aplicado en {equipo_id or 'toda la línea ' + lid} (DB1.DBX0.1=0)", "OK")
            return {"ok": True, "linea": lid}

    def _avanzar_tick(self, cfg_all: dict):
        ahora = time.time()
        dt = min(5.0, max(0.0, ahora - self._last_tick))
        if not self.activo or dt < 0.4:
            return
        self._last_tick = ahora

        for lid, topo in TOPOLOGIA_PLANTAS.items():
            nom = self._cargar_velocidad_nominal(lid, cfg_all)
            lin_st = self.estado_lineas[lid]
            equipos_st = lin_st["equipos"]
            equipos_list = topo["equipos"]

            # Encontrar índices de equipos con falla activa (primero y último)
            fault_indices = [
                idx for idx, eq in enumerate(equipos_list)
                if equipos_st[eq["id"]]["falla_inyectada"] is not None
            ]
            hay_falla = len(fault_indices) > 0
            first_fault_idx = fault_indices[0] if hay_falla else None
            last_fault_idx = fault_indices[-1] if hay_falla else None

            # Si el usuario editó la velocidad nominal real del equipo Maestro (Llenadora), usarla como ritmo base de la línea
            master_eq = next((e for e in equipos_list if e.get("rol") == "critico" and float(e.get("factor_nominal", 1.0)) == 1.0), None)
            master_res = self._resolver_equipo_config(master_eq, nom) if master_eq else None
            vel_nom = master_res["vel_nominal_bpm"] if (master_res and master_res["tiene_config_personalizada"]) else nom["vel_nominal_bpm"]
            vel_base_run = round(vel_nom * random.uniform(0.86, 0.96), 1)

            # Física real de línea de envasado:
            # - Equipos ANTES de la falla: se acumulan hasta 100% -> BLOQUEADO (0 bpm)
            # - Equipo EN falla: FALLA (0 bpm)
            # - Equipos DESPUÉS de la falla: siguen andando en VACIANDO mientras drena el remanente
            #   del transportador (buffer_pct baja a 0%), y luego quedan en SIN_MATERIAL (marcha en vacío, 0 bpm efectivo)
            for idx, eq in enumerate(equipos_list):
                st = equipos_st[eq["id"]]
                if st["falla_inyectada"]:
                    st["estado"] = "FALLA"
                    st["velocidad_bpm"] = 0.0
                    st["buffer_pct"] = max(0.0, round(st["buffer_pct"] - 10.0 * dt, 1))
                elif hay_falla:
                    if idx < first_fault_idx:
                        # Aguas arriba: se llena la acumulación y se bloquea
                        st["buffer_pct"] = min(100.0, round(st["buffer_pct"] + 16.0 * dt, 1))
                        if st["buffer_pct"] >= 95.0:
                            st["estado"] = "BLOQUEADO"
                            st["velocidad_bpm"] = 0.0
                        else:
                            st["estado"] = "RUN" if eq["tiene_ethernet"] else "SIN_CP"
                            st["velocidad_bpm"] = round(vel_nom * 0.35, 1) if eq["tiene_ethernet"] else 0.0
                    elif idx > last_fault_idx:
                        # Aguas abajo: sigue trabajando en vacío drenando lo que quedó en banda
                        st["buffer_pct"] = max(0.0, round(st["buffer_pct"] - 18.0 * dt, 1))
                        if st["buffer_pct"] > 5.0:
                            st["estado"] = "VACIANDO"
                            frac = st["buffer_pct"] / 100.0
                            st["velocidad_bpm"] = round(vel_nom * 0.55 * frac, 1)
                        else:
                            st["estado"] = "SIN_MATERIAL"
                            st["velocidad_bpm"] = 0.0
                    else:
                        # Entre dos fallas
                        st["buffer_pct"] = max(0.0, round(st["buffer_pct"] - 20.0 * dt, 1))
                        st["estado"] = "SIN_MATERIAL"
                        st["velocidad_bpm"] = 0.0
                else:
                    # Operación normal: se recupera buffer y velocidad nominal
                    st["buffer_pct"] = min(92.0, round(st["buffer_pct"] + 22.0 * dt, 1))
                    if eq["tiene_ethernet"]:
                        st["estado"] = "RUN"
                        st["velocidad_bpm"] = round(vel_base_run * random.uniform(0.97, 1.02), 1)
                        st["latencia_ms"] = round(random.uniform(1.0, 3.6), 1)
                    else:
                        st["estado"] = "SIN_CP"
                        st["velocidad_bpm"] = 0.0

                eq_cfg = self._resolver_equipo_config(eq, nom)
                if eq.get("tiene_horno"):
                    if eq_cfg["temperatura_base"] is not None:
                        tb = eq_cfg["temperatura_base"]
                        st["temperatura_c"] = round(max(0.0, tb + random.uniform(-1.0, 1.0)), 1)
                    else:
                        cur_t = st.get("temperatura_c") if st.get("temperatura_c") is not None else 175.0
                        st["temperatura_c"] = round(max(150.0, min(200.0, cur_t + random.uniform(-0.6, 0.6))), 1)
                else:
                    st["temperatura_c"] = None

            # La producción real de salida la determina el Paletizado (rol='final') de la línea
            paletizador_meta = next((e for e in reversed(equipos_list) if e.get("rol") == "final"), equipos_list[-1])
            ultimo_st = equipos_st[paletizador_meta["id"]]
            if not hay_falla:
                vel_salida_bpm = vel_base_run
            elif ultimo_st["estado"] == "VACIANDO":
                # Aún salen las últimas cajas remanentes de la banda, pero cayendo rápido
                vel_salida_bpm = ultimo_st["velocidad_bpm"]
            else:
                vel_salida_bpm = 0.0

            dt_sim = dt * self.velocidad_sim
            botellas_delta = (vel_salida_bpm / 60.0) * dt_sim
            lin_st["botellas_linea"] += botellas_delta
            lin_st["botellas_paleta_actual"] = lin_st.get("botellas_paleta_actual", 0.0) + botellas_delta

            # Verificar si el Paletizado completó una paleta entera en simulación
            bot_por_pal = max(1, nom["unidades_por_caja"] * nom["cajas_por_paleta"])
            paletas_completadas = 0
            while lin_st["botellas_paleta_actual"] >= bot_por_pal and paletas_completadas < 3:
                lin_st["botellas_paleta_actual"] -= bot_por_pal
                paletas_completadas += 1
                if self.auto_sync_dashboard:
                    try:
                        self._subir_paleta_simulada_a_dashboard(lid, nom, topo, origen_manual=False)
                    except Exception as e_sync:
                        print(f"[PLC SIM] Error subiendo paleta simulada {lid}:", e_sync)

            # Calcular cajas perdidas respecto a la velocidad nominal cuando hay falla
            if hay_falla:
                botellas_esperadas = (vel_nom * 0.88 / 60.0) * dt_sim
                botellas_perdidas = max(0.0, botellas_esperadas - botellas_delta)
                lin_st["cajas_perdidas"] += botellas_perdidas / max(1, nom["unidades_por_caja"])

            bot_total = int(lin_st["botellas_linea"])
            caj_total = int(bot_total // max(1, nom["unidades_por_caja"]))
            pal_total = round(caj_total / max(1, nom["cajas_por_paleta"]), 2)

            for eq in equipos_list:
                st = equipos_st[eq["id"]]
                st["botellas_turno"] = bot_total
                st["cajas_turno"] = caj_total
                st["paletas_turno"] = pal_total

    def obtener_sinoptico(self, plc_real: dict = None) -> dict:
        with self.lock:
            cfg_all = self._get_cfg_cached()
            self._avanzar_tick(cfg_all)

            db2_real = None
            if plc_real and plc_real.get("conectado") and (plc_real.get("db_datos") or {}).get("existe"):
                db2_real = plc_real["db_datos"].get("decodificado")

            db_sim_stats = self._get_db_sim_stats_cached()
            lineas_out = []
            total_equipos = 0
            total_con_eth = 0
            total_en_falla = 0

            for lid in ("L1", "L2", "L3", "L4"):
                topo = TOPOLOGIA_PLANTAS[lid]
                nom = self._cargar_velocidad_nominal(lid, cfg_all)
                lin_st = self.estado_lineas[lid]
                equipos_out = []
                fallas_linea = []
                cc_l4_real = (plc_real or {}).get("carbocooler_l4") if (plc_real and plc_real.get("conectado")) else None
                es_plc_carbocooler_l4 = bool(cc_l4_real and cc_l4_real.get("detectado"))
                usar_plc_real_l1 = (lid == "L1" and db2_real is not None and not es_plc_carbocooler_l4)

                for eq in topo["equipos"]:
                    st = lin_st["equipos"][eq["id"]]
                    total_equipos += 1
                    if eq["tiene_ethernet"]:
                        total_con_eth += 1
                    es_eq_carbocooler_real = (lid == "L4" and eq["id"] == "l4_carbocooler" and es_plc_carbocooler_l4)
                    if (not usar_plc_real_l1) and (not es_eq_carbocooler_real) and st["estado"] == "FALLA":
                        total_en_falla += 1
                        fallas_linea.append(f"{eq['nombre']}: {st['falla_inyectada']}")

                    falla_inyectada_out = st["falla_inyectada"]
                    codigo_parada_out = st["codigo_parada"]
                    if es_eq_carbocooler_real:
                        cc_est = cc_l4_real.get("estado", "DETENIDA")
                        if cc_l4_real.get("falla_critica"):
                            estado_eq = "FALLA"
                            falla_inyectada_out = cc_l4_real.get("causa")
                            codigo_parada_out = 201
                            fallas_linea.append(f"L4 · Carbocooler: {cc_l4_real.get('causa')}")
                            total_en_falla += 1
                        elif cc_est == "CIP":
                            estado_eq = "VACIANDO"
                            falla_inyectada_out = cc_l4_real.get("causa")
                            codigo_parada_out = 202
                        elif cc_est == "RUN":
                            estado_eq = "RUN"
                            falla_inyectada_out = None
                            codigo_parada_out = 0
                        else:
                            estado_eq = "SIN_MATERIAL"
                            falla_inyectada_out = cc_l4_real.get("causa")
                            codigo_parada_out = 0
                        vel_eq = float(st["velocidad_bpm"]) if estado_eq == "RUN" else 0.0
                        bot_eq = st["botellas_turno"]
                        caj_eq = st["cajas_turno"]
                        pal_eq = st["paletas_turno"]
                        buf_eq = 90.0 if estado_eq == "RUN" else 0.0
                        lat_eq = plc_real.get("latencia_ms")
                        trama_db = {
                            "equipo": "L4 · Carbocooler (PLC Real)",
                            "estado": cc_est,
                            "causa": cc_l4_real.get("causa"),
                            "DB2.DBX0.0_CARBOCOOLER_PRODUCCION": cc_l4_real.get("produccion"),
                            "DB2.DBX0.1_falla_saturador": cc_l4_real.get("falla_saturador"),
                            "DB104_PRESION_CO2_BAR": cc_l4_real.get("presion_co2_bar"),
                            "DB104_SETPOINT_CO2_BAR": cc_l4_real.get("setpoint_co2_bar"),
                            "DB103_TEMP_INTERC_C": cc_l4_real.get("temp_activa_c"),
                            "DB102_CIP_LAVADO_S": (cc_l4_real.get("cip") or {}).get("lavado", 0),
                            "DB102_CIP_RECIRCULACION_S": (cc_l4_real.get("cip") or {}).get("recirculacion", 0),
                        }
                    elif usar_plc_real_l1:
                        falla_plc = bool(db2_real.get("falla_activa"))
                        en_marcha = bool(db2_real.get("arranque_de_linea")) and (not falla_plc) and (plc_real.get("cpu_estado") == "RUN")
                        cod_parada_plc = int(db2_real.get("codigo_parada") or 0)
                        motivo_plc = db2_real.get("motivo_parada") or "Operación Normal"
                        eq_afectado_plc = str(db2_real.get("equipo_afectado") or "l1_llenadora")
                        maq_afectada_plc = str(db2_real.get("maquina_afectada") or "L1 · Llenadora")
                        if falla_plc:
                            # Asignar FALLA únicamente al equipo específico afectado; el resto queda BLOQUEADO (en espera) sin duplicar alertas
                            if eq_afectado_plc == "linea_general":
                                estado_eq = "BLOQUEADO"
                                falla_inyectada_out = None
                                codigo_parada_out = 0
                                if eq.get("rol") == "critico" and eq.get("factor_nominal") == 1.0:
                                    fallas_linea.append(f"{maq_afectada_plc}: {motivo_plc}")
                                    total_en_falla += 1
                            elif eq["id"] == eq_afectado_plc:
                                estado_eq = "FALLA"
                                falla_inyectada_out = motivo_plc
                                codigo_parada_out = cod_parada_plc
                                fallas_linea.append(f"L1 · {eq['nombre']}: {motivo_plc}")
                                total_en_falla += 1
                            else:
                                estado_eq = "BLOQUEADO"
                                falla_inyectada_out = None
                                codigo_parada_out = 0
                        else:
                            # Cuando el PLC quita el bit falla_activa, limpiar cualquier estado de falla en L1 inmediatamente
                            st["falla_inyectada"] = None
                            st["codigo_parada"] = 0
                            falla_inyectada_out = None
                            codigo_parada_out = 0
                            estado_eq = ("RUN" if en_marcha else "SIN_MATERIAL") if eq["tiene_ethernet"] else "SIN_CP"
                        vel_eq = float(db2_real.get("tasa_por_min", 0.0)) if (eq["tiene_ethernet"] and en_marcha) else 0.0
                        bot_eq = int(db2_real.get("conteop_paquetes", 0))
                        caj_eq = int(db2_real.get("cajas_totales", 0))
                        pal_eq = round(caj_eq / max(1, nom["cajas_por_paleta"]), 2)
                        buf_eq = 90.0 if en_marcha else 0.0
                        lat_eq = plc_real.get("latencia_ms") if eq["tiene_ethernet"] else None
                        trama_db = {
                            "DB2.DBW0_conteop_paquetes": bot_eq,
                            "DB2.DBX2.0_arranque_de_linea": bool(db2_real.get("arranque_de_linea")),
                            "DB2.DBX2.1_reset": bool(db2_real.get("reset")),
                            "DB2.DBX2.2_falla_activa": falla_plc,
                            "DB2.DBX2.3_alarma_falta_tapas": bool(db2_real.get("alarma_falta_tapas")),
                            "DB2.DBX2.4_alarma_llenadora_trancad": bool(db2_real.get("alarma_llenadora_trancad")),
                            "DB2.DBX2.5_alarma_falta_envase": bool(db2_real.get("alarma_falta_envase")),
                            "DB2.DBX2.6_alarma_emergencia": bool(db2_real.get("alarma_emergencia")),
                            "DB2.DBW4_codigo_parada": cod_parada_plc,
                            "motivo_parada": motivo_plc,
                            "tasa_paquetes_min": vel_eq,
                            "cajas_totales": caj_eq,
                            "raw_hex_6bytes": (plc_real.get("db_datos") or {}).get("raw_hex", "")
                        }
                    else:
                        estado_eq = st["estado"]
                        vel_eq = st["velocidad_bpm"]
                        bot_eq = st["botellas_turno"]
                        caj_eq = st["cajas_turno"]
                        pal_eq = st["paletas_turno"]
                        buf_eq = st.get("buffer_pct", 85.0)
                        lat_eq = st["latencia_ms"]
                        trama_db = {
                            "DB2.DBW0_conteop_paquetes": bot_eq % 1000,
                            "DB2.DBX2.0_arranque_de_linea": estado_eq == "RUN",
                            "DB2.DBX2.1_reset": False,
                            "velocidad_bpm_sim": int(round(vel_eq)),
                            "cajas_totales_sim": caj_eq
                        }

                    eq_cfg = self._resolver_equipo_config(eq, nom)
                    factor_nom = eq_cfg["factor_nominal"]
                    eq_nom_bph = eq_cfg["vel_nominal_bph"]
                    eq_nom_bpm = eq_cfg["vel_nominal_bpm"]
                    eq_nom_paq_min = round(eq_nom_bpm / max(1, nom["unidades_por_caja"]), 2)
                    eq_nom_cajas_h = round(eq_nom_bph / max(1, nom["unidades_por_caja"]), 1)
                    eq_nom_paletas_h = round(eq_nom_cajas_h / max(1, nom["cajas_por_paleta"]), 2)

                    eq_actual_bph = int(round(vel_eq * 60.0))
                    eq_actual_paq_min = round(vel_eq / max(1, nom["unidades_por_caja"]), 2)
                    eq_actual_cajas_h = round((vel_eq * 60.0) / max(1, nom["unidades_por_caja"]), 1)
                    eq_actual_paletas_h = round(eq_actual_cajas_h / max(1, nom["cajas_por_paleta"]), 2)
                    carga_nom_pct = round((vel_eq / eq_nom_bpm) * 100.0, 1) if eq_nom_bpm > 0 else 0.0
                    ef_linea_pct = round((vel_eq / nom["vel_nominal_bpm"]) * 100.0, 1) if nom["vel_nominal_bpm"] > 0 else 0.0

                    fuente_vel_eq = "PLC_REAL" if (usar_plc_real_l1 and eq["tiene_ethernet"] and not st["falla_inyectada"]) else ("SIMULACION" if eq["tiene_ethernet"] else "SIN_PLC")
                    brecha_cj_h = round(eq_actual_cajas_h - eq_nom_cajas_h, 1) if eq["tiene_ethernet"] else None

                    equipos_out.append({
                        **eq,
                        "factor_nominal": factor_nom,
                        "etiqueta_curva_v": eq_cfg["etiqueta_curva_v"],
                        "observaciones": eq_cfg["observaciones"],
                        "tiene_horno": bool(eq.get("tiene_horno", False)),
                        "tiene_config_personalizada": eq_cfg["tiene_config_personalizada"],
                        "temperatura_base": eq_cfg["temperatura_base"] if eq.get("tiene_horno") else None,
                        "estado": estado_eq,
                        "falla_inyectada": falla_inyectada_out,
                        "codigo_parada": codigo_parada_out,
                        "fuente_velocidad": fuente_vel_eq,
                        "velocidad_bpm": vel_eq,
                        "velocidad_bph": eq_actual_bph,
                        "velocidad_paq_min": eq_actual_paq_min,
                        "velocidad_cajas_h": eq_actual_cajas_h,
                        "velocidad_paletas_h": eq_actual_paletas_h,
                        "vel_real_bpm": vel_eq,
                        "vel_real_bph": eq_actual_bph,
                        "vel_real_cj_h": eq_actual_cajas_h,
                        "vel_nominal_bpm": eq_nom_bpm,
                        "vel_nominal_bph": eq_nom_bph,
                        "vel_nominal_paq_min": eq_nom_paq_min,
                        "vel_nominal_cajas_h": eq_nom_cajas_h,
                        "vel_nominal_paletas_h": eq_nom_paletas_h,
                        "vel_objetivo_bpm": eq_nom_bpm,
                        "vel_objetivo_bph": eq_nom_bph,
                        "vel_objetivo_cj_h": eq_nom_cajas_h,
                        "brecha_cj_h": brecha_cj_h,
                        "carga_nominal_pct": carga_nom_pct,
                        "eficiencia_linea_pct": ef_linea_pct,
                        "buffer_pct": buf_eq,
                        "temperatura_c": st["temperatura_c"] if eq.get("tiene_horno") else None,
                        "botellas_turno": bot_eq,
                        "cajas_turno": caj_eq,
                        "paletas_turno": pal_eq,
                        "latencia_ms": lat_eq,
                        "trama_db1": trama_db
                    })

                if usar_plc_real_l1:
                    falla_plc_l1 = bool(db2_real.get("falla_activa"))
                    en_marcha_l1 = bool(db2_real.get("arranque_de_linea")) and (not falla_plc_l1) and (plc_real.get("cpu_estado") == "RUN")
                    vel_actual_bpm = float(db2_real.get("tasa_por_min", 0.0)) if en_marcha_l1 else 0.0
                    eficiencia_vel_pct = round((vel_actual_bpm / nom["vel_nominal_bpm"]) * 100.0, 1) if nom["vel_nominal_bpm"] > 0 else 0.0
                    cajas_hora_actual = float(db2_real.get("cajas_por_hora", 0.0)) if en_marcha_l1 else 0.0
                    estado_linea = "FALLA" if (falla_plc_l1 or fallas_linea) else ("RUN" if en_marcha_l1 else "DETENIDA")
                    bot_total = int(db2_real.get("conteop_paquetes", 0))
                    caj_total = int(db2_real.get("cajas_totales", 0))
                    pal_total = round(caj_total / max(1, nom["cajas_por_paleta"]), 2)
                    fuente_datos = "PLC_REAL_DB2"
                else:
                    ultimo_eq = equipos_out[-1] if equipos_out else {}
                    if fallas_linea:
                        vel_actual_bpm = ultimo_eq.get("velocidad_bpm", 0.0) if ultimo_eq.get("estado") == "VACIANDO" else 0.0
                    else:
                        vel_actual_bpm = max((e["velocidad_bpm"] for e in equipos_out), default=0.0)
                    eficiencia_vel_pct = round((vel_actual_bpm / nom["vel_nominal_bpm"]) * 100.0, 1) if nom["vel_nominal_bpm"] > 0 else 0.0
                    cajas_hora_actual = round((vel_actual_bpm * 60.0) / max(1, nom["unidades_por_caja"]), 1)
                    estado_linea = "FALLA" if fallas_linea else ("RUN" if self.activo else "PAUSADA")
                    bot_total = int(lin_st["botellas_linea"])
                    caj_total = int(bot_total // max(1, nom["unidades_por_caja"]))
                    pal_total = round(caj_total / max(1, nom["cajas_por_paleta"]), 1)
                    fuente_datos = "SIMULACION"

                bot_por_pal = max(1, nom["unidades_por_caja"] * nom["cajas_por_paleta"])
                pal_prog_bot = max(0.0, min(float(bot_por_pal), float(lin_st.get("botellas_paleta_actual", 0.0))))
                pal_prog_cajas = round(pal_prog_bot / max(1, nom["unidades_por_caja"]), 1)
                pal_prog_pct = round((pal_prog_bot / bot_por_pal) * 100.0, 1)
                db_lin_sim = (db_sim_stats.get("por_linea") or {}).get(lid, {"paletas": 0, "cajas": 0, "registros": 0})
                ult_env = lin_st.get("ultimo_envio_db")
                envio_reciente = bool(ult_env and (time.time() - float(ult_env.get("epoch", 0))) < 5.0)

                lineas_out.append({
                    "id": lid,
                    "nombre": nom["nombre"],
                    "nombre_area": topo["nombre_area"],
                    "formato": nom["formato"],
                    "formato_actual": nom.get("formato_actual", ""),
                    "formatos_disponibles": nom.get("formatos_disponibles", []),
                    "sku_codigo": nom.get("sku_codigo", ""),
                    "sku": nom["sku"],
                    "fuente_datos": fuente_datos,
                    "estado": estado_linea,
                    "vel_nominal_bpm": nom["vel_nominal_bpm"],
                    "vel_nominal_bph": nom["vel_nominal_bph"],
                    "vel_actual_bpm": round(vel_actual_bpm, 1),
                    "vel_actual_bph": int(round(vel_actual_bpm * 60)),
                    "eficiencia_vel_pct": eficiencia_vel_pct,
                    "cajas_hora_base": nom["cajas_hora_base"],
                    "cajas_hora_nominal_100": nom["cajas_hora_nominal_100"],
                    "paletas_hora_nominal_100": nom["paletas_hora_nominal_100"],
                    "objetivo_pct": nom["objetivo_pct"],
                    "cajas_hora_actual": cajas_hora_actual,
                    "cajas_perdidas": int(round(lin_st.get("cajas_perdidas", 0.0))),
                    "unidades_por_caja": nom["unidades_por_caja"],
                    "cajas_por_paleta": nom["cajas_por_paleta"],
                    "botellas_turno": bot_total,
                    "cajas_turno": caj_total,
                    "paletas_turno": pal_total,
                    "paleta_progreso_cajas": pal_prog_cajas,
                    "paleta_progreso_pct": pal_prog_pct,
                    "paletas_enviadas_db": db_lin_sim["paletas"],
                    "cajas_enviadas_db": db_lin_sim["cajas"],
                    "ultimo_envio_db": ult_env,
                    "envio_reciente": envio_reciente,
                    "paradas_turno": lin_st["paradas_turno"],
                    "fallas_activas": fallas_linea,
                    "equipos_con_ethernet": sum(1 for e in equipos_out if e["tiene_ethernet"]),
                    "equipos_total": len(equipos_out),
                    "equipos": equipos_out
                })

            return {
                "simulacion_activa": self.activo,
                "sync_dashboard": {
                    "activo": self.auto_sync_dashboard,
                    "velocidad_sim": self.velocidad_sim,
                    "paletas_en_db": db_sim_stats["paletas"],
                    "cajas_en_db": db_sim_stats["cajas"],
                    "paradas_en_db": db_sim_stats["paradas"],
                    "por_linea": db_sim_stats["por_linea"],
                },
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "resumen": {
                    "total_lineas": 4,
                    "total_equipos": total_equipos,
                    "equipos_con_ethernet": total_con_eth,
                    "equipos_sin_cp": total_equipos - total_con_eth,
                    "equipos_en_falla": total_en_falla
                },
                "lineas": lineas_out,
                "plantilla_db1": PLANTILLA_DB2_S7,
                "plantilla_db2": PLANTILLA_DB2_S7,
                "log_tramas": list(self.log_tramas)
            }


# Instancias singleton usadas por server.py
banco_pruebas_plc = BancoPruebasPLCMonitor(ip="192.168.208.69", rack=0, slot=2, db_numero=2)
sinoptico_simulador = SinopticoSimulador4Lineas()
