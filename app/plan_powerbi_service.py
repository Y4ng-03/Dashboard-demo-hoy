# -*- coding: utf-8 -*-
"""
Servicio de Ingesta de Plan Semanal (OCR de Imagen / Excel / CSV) y Conector Power BI
Planta Minalba San Pedro (RP06) · Arquitectura 100% Base de Datos SQLite (Sin datos hardcodeados).
"""

import csv
import io
import json
import os
import re
import subprocess
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import numpy as np
Image: Any = None
try:
    from PIL import Image
except ImportError:
    Image = None
import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


DIAS_SEMANA_BASE = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes"]


def _sin_acentos(texto: str) -> str:
    if not texto:
        return ""
    nfkd = unicodedata.normalize("NFKD", str(texto))
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def limpiar_nombre_sku_ocr(raw_text: str) -> str:
    """Corrige artefactos tipográficos comunes de OCR en nombres de SKU sin alterar el producto."""
    s = str(raw_text or "").strip()
    s = re.sub(r"^[^A-Za-z0-9]+", "", s)
    s = re.sub(r"\s+", " ", s)
    # Eliminar etiquetas de turno T1/T2/TI/12 que hayan quedado al final del nombre del SKU
    s = re.sub(r"\s+(?:T1|T2|TI|12|I2)\s*$", "", s, flags=re.IGNORECASE)
    reemplazos = [
        (r"(?i)\bSPARQ[A-Z]*\b", "SPARKLING"),
        (r"(?i)\bSPARKL[A-Z]*\b", "SPARKLING"),
        (r"(?i)\b(?:t?M[lI1]N|MI\s*I|MIÑ)A[A-Z0-9]*\b", "MINALBA"),
        (r"(?i)\bMINA[A-Z0-9]*\b", "MINALBA"),
        (r"(?i)\bSIG\b", "S/G"),
        (r"(?i)\bCIG\b", "C/G"),
        (r"(?i)\bTor[oa][nrj]?\S*", "Toronja"),
        (r"(?i)\bTororda\b", "Toronja"),
        (r"(?i)\b5[1l][-x]?[EQ2]UN\b", "5Lx2UN"),
        (r"(?i)\b51x2UN\b", "5Lx2UN"),
        (r"(?i)\b5Lx21JN\b", "5Lx2UN"),
        (r"(?i)PET\s*50[a-zA-Z0-9]*Lx12[a-zA-Z0-9]*", "PET500MLx12U"),
        (r"(?i)PET\s*5mMLx12[a-zA-Z0-9]*", "PET500MLx12U"),
        (r"(?i)PET\s*[I1][O0]{2,3}[A-Z0-9]*x6[A-Z0-9]*", "PET1000MLx6U"),
        (r"(?i)500MLx121JN", "500MLx12UN"),
        (r"(?i)121JN", "12UN"),
        (r"(?i)x61J\b", "x6U"),
    ]
    for pat, rep in reemplazos:
        s = re.sub(pat, rep, s)
    s = re.sub(r"\s+(?:T1|T2|TI|12|I2)\s*$", "", s, flags=re.IGNORECASE)
    return s.strip()


def identificar_sku_minalba(sku_raw: str, db_module) -> dict:
    """
    Identifica dinámicamente la Línea (L1..L4), código SAP y Cajas por Paleta
    consultando el catálogo oficial almacenado en SQLite (catalogo_skus).
    """
    limpio = limpiar_nombre_sku_ocr(sku_raw)
    norm = _sin_acentos(limpio).upper()
    catalogo = db_module.get_catalogo_skus() if db_module else []

    # Búsqueda por coincidencia de atributos clave contra el catálogo de la BD
    es_sparkling = ("SPARK" in norm) or ("C/G" in norm) or any(f in norm for f in ("LIMON", "COCO", "NARANJA", "TORONJA"))
    sabor = None
    for sab in ("LIMON", "COCO", "NARANJA", "TORONJA"):
        if sab in norm:
            sabor = sab
            break

    es_355 = "355" in norm
    es_600 = "600" in norm
    es_15 = ("1,5" in norm) or ("1.5" in norm) or ("1500" in norm)
    es_5l = ("5L" in norm or "5000" in norm) and not ("1,5" in norm or "1.5" in norm or "500ML" in norm)
    es_1000 = ("1000" in norm) or ("1L" in norm and not es_15)
    es_500 = "500" in norm and not es_5l and not es_15

    best_match = None
    best_score = -1
    for item in catalogo:
        cat_desc = _sin_acentos(item.get("descripcion", "")).upper()
        cat_cod = str(item.get("sku") or item.get("codigo") or "")
        score = 0
        if cat_cod and cat_cod in norm:
            score += 100
        if es_sparkling and ("SPARK" in cat_desc or item.get("linea") == "L4"):
            score += 25
        elif not es_sparkling and item.get("linea") in ("L1", "L2", "L3"):
            score += 20

        if sabor:
            if sabor in cat_desc:
                score += 40
            else:
                score -= 30
        else:
            if any(sab in cat_desc for sab in ("LIMON", "COCO", "NARANJA", "TORONJA")):
                score -= 25

        cat_is_15 = ("1,5" in cat_desc) or ("1.5" in cat_desc) or ("1500" in str(item.get("empaque", "")))
        cat_is_5l = (not cat_is_15) and (("5L" in cat_desc) or ("5000" in str(item.get("empaque", ""))))

        if es_355 and "355" in cat_desc:
            score += 60
        if es_600 and "600" in cat_desc:
            score += 60
        if es_15 and cat_is_15:
            score += 60
        if es_5l and cat_is_5l:
            score += 60
        if es_1000 and ("1L" in cat_desc or "1000" in str(item.get("empaque", ""))):
            score += 55
        if es_500 and ("500" in cat_desc):
            score += 55

        if score > best_score:
            best_score = score
            best_match = item

    if best_match:
        return {
            "sku": best_match.get("descripcion", limpio) if best_score >= 50 else (limpio if len(limpio) >= 10 else best_match.get("descripcion", limpio)),
            "sku_codigo": str(best_match.get("sku") or best_match.get("codigo") or ""),
            "linea": best_match.get("linea", "L4" if es_sparkling else "L1"),
            "cajas_por_paleta": int(best_match.get("cajas_por_paleta", 90))
        }

    return {
        "sku": limpio or "SKU MINALBA",
        "sku_codigo": "",
        "linea": "L4" if es_sparkling else "L1",
        "cajas_por_paleta": 90
    }


def calcular_fechas_semana(semana_num: int, anio: Optional[int] = None) -> tuple:
    """Calcula las 5 fechas (Lunes a Viernes) y etiquetas para una semana ISO dada."""
    if not anio:
        anio = datetime.now().year
    try:
        lunes = datetime.fromisocalendar(int(anio), max(1, min(53, int(semana_num))), 1)
    except Exception:
        hoy = datetime.now()
        lunes = hoy - timedelta(days=hoy.weekday())

    fechas = []
    etiquetas = []
    for d in range(5):
        dt = lunes + timedelta(days=d)
        fechas.append(dt.strftime("%Y-%m-%d"))
        etiquetas.append(f"{DIAS_SEMANA_BASE[d]} {dt.strftime('%d/%m')}")

    viernes = lunes + timedelta(days=4)
    rango = f"{lunes.strftime('%d/%m/%Y')} al {viernes.strftime('%d/%m/%Y')}"
    semana_label = f"{semana_num} ({rango})"
    return semana_label, rango, fechas, etiquetas


def _parse_num_ocr(text: str, is_decimal_col: bool = False):
    """Convierte un token numérico de OCR en entero limpando separadores de miles y decimales .0."""
    if text is None:
        return None
    s = str(text).strip()
    if s in ("-", ".", "_", "—", "–", "|", "I", "l"):
        return 0
    s = s.replace(" ", "").replace("O", "0").replace("o", "0")
    s = re.sub(r"^[Il|]+|[Il|]+$", "", s)

    m_dec = re.match(r"^([0-9.,]+)[.,]0$", s)
    if m_dec:
        s = m_dec.group(1)
    elif is_decimal_col and len(re.sub(r"[^0-9]", "", s)) >= 4 and s.endswith("0"):
        m_no_dot = re.match(r"^([0-9]{1,3}[.,][0-9]{3})0$", s)
        if m_no_dot:
            s = m_no_dot.group(1)

    m_border1 = re.match(r"^([0-9]{1,3}[.,][0-9]{3})1$", s)
    if m_border1:
        s = m_border1.group(1)

    digits = re.sub(r"[^0-9]", "", s)
    if not digits:
        return None
    return int(digits)


def _ejecutar_win_ocr(img_pil, scale: int, data_dir: Path, tag: str = "a") -> list:
    """Ejecuta el motor nativo Windows.Media.Ocr sobre una imagen PIL usando un archivo .ps1 temporal."""
    tmp_png = data_dir / f".tmp_ocr_{os.getpid()}_{tag}.png"
    tmp_ps1 = data_dir / f".tmp_ocr_{os.getpid()}_{tag}.ps1"
    img_pil.save(str(tmp_png))

    ps_script = f"""$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Foundation,ContentType=WindowsRuntime]

function Await($WinRtTask, $ResultType) {{
    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' }})[0]
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}}

$fs = [System.IO.File]::OpenRead('{str(tmp_png)}')
try {{
    $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($fs)
    try {{
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
        if (-not $engine) {{
            $langs = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages
            if ($langs -and $langs.Count -gt 0) {{
                $esLang = $langs | Where-Object {{ $_.LanguageTag -like 'es*' }} | Select-Object -First 1
                $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($(if ($esLang) {{ $esLang }} else {{ $langs[0] }}))
            }}
        }}
        if (-not $engine) {{
            throw "Windows OCR no tiene idiomas instalados en este equipo."
        }}
        $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    }} finally {{
        if ($stream) {{ $stream.Dispose() }}
    }}
}} finally {{
    if ($fs) {{ $fs.Dispose() }}
}}

$words = @()
foreach ($line in $result.Lines) {{
    foreach ($w in $line.Words) {{
        $words += [PSCustomObject]@{{
            t = $w.Text
            x = [math]::Round($w.BoundingRect.X / {scale}.0, 1)
            y = [math]::Round($w.BoundingRect.Y / {scale}.0, 1)
            w = [math]::Round($w.BoundingRect.Width / {scale}.0, 1)
            h = [math]::Round($w.BoundingRect.Height / {scale}.0, 1)
        }}
    }}
}}
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$words | ConvertTo-Json -Compress
"""
    tmp_ps1.write_text(ps_script, encoding="utf-8-sig")
    try:
        kwargs = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "stdin": subprocess.DEVNULL,
            "timeout": 30,
        }
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(tmp_ps1)],
            **kwargs,
        )
        stdout_clean = (res.stdout or "").strip()
        if res.returncode != 0 and not stdout_clean:
            err_detail = (res.stderr or "").strip()
            raise RuntimeError(f"Error ejecutando Windows OCR (código {res.returncode}): {err_detail or 'sin salida'}")
        raw_words = json.loads(stdout_clean) if stdout_clean else []
        if isinstance(raw_words, dict):
            raw_words = [raw_words]
        return raw_words
    finally:
        for tmp_f in (tmp_png, tmp_ps1):
            try:
                if tmp_f.exists():
                    tmp_f.unlink()
            except Exception:
                pass


def parsear_plan_desde_imagen(file_bytes: bytes, filename: str, db_module) -> dict:
    """
    Extrae el Plan Semanal de Producción desde una imagen (.png, .jpg, .webp)
    utilizando preprocesamiento dual sin bordes + motor OCR nativo de Windows
    y reconciliación cruzada de totales por fila/columna.
    Cero datos hardcodeados.
    """
    if Image is None:
        raise RuntimeError("La librería Pillow (PIL) no está disponible en el entorno Python. Instálela con 'pip install pillow'.")
    raw_img = Image.open(io.BytesIO(file_bytes))
    if raw_img.mode in ("RGBA", "LA") or (raw_img.mode == "P" and "transparency" in raw_img.info):
        rgba = raw_img.convert("RGBA")
        fondo_blanco = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        img = Image.alpha_composite(fondo_blanco, rgba).convert("RGB")
    else:
        img = raw_img.convert("RGB")
    arr = np.array(img, dtype=np.float32)
    gray = np.mean(arr, axis=2)
    chroma = np.max(arr, axis=2) - np.min(arr, axis=2)
    h, w = gray.shape

    # 1. Detección de bordes horizontales oscuros y grillas verticales neutras
    is_neutral_line = (gray < 212) & (chroma < 14)

    h_border = np.zeros((h, w), dtype=bool)
    h_flat = (gray < 145) & (np.abs(np.diff(gray, axis=1, prepend=gray[:, :1])) < 8)
    for r in range(h):
        row = h_flat[r]
        padded = np.concatenate(([False], row, [False]))
        starts = np.where(padded[1:] & ~padded[:-1])[0]
        ends = np.where(~padded[1:] & padded[:-1])[0]
        for s, e in zip(starts, ends):
            if (e - s) >= 16:
                c0, c1 = max(0, s - 1), min(w, e + 1)
                h_border[r, c0:c1] = True
                if np.mean(gray[r, c0:c1]) < 40:
                    if r > 0 and np.std(gray[r - 1, c0:c1]) < 12 and np.mean(gray[r - 1, c0:c1]) < 160:
                        h_border[r - 1, c0:c1] = True
                    if r + 1 < h and np.std(gray[r + 1, c0:c1]) < 12 and np.mean(gray[r + 1, c0:c1]) < 160:
                        h_border[r + 1, c0:c1] = True

    v_border = np.zeros((h, w), dtype=bool)
    v_flat = is_neutral_line & (np.abs(np.diff(gray, axis=0, prepend=gray[:1, :])) < 8)
    for c in range(w):
        col = v_flat[:, c]
        padded = np.concatenate(([False], col, [False]))
        starts = np.where(padded[1:] & ~padded[:-1])[0]
        ends = np.where(~padded[1:] & padded[:-1])[0]
        for s, e in zip(starts, ends):
            if (e - s) >= 9:
                r0, r1 = max(0, s - 1), min(h, e + 1)
                v_border[r0:r1, c] = True
                if np.mean(gray[r0:r1, c]) < 40:
                    if c > 0 and np.std(gray[r0:r1, c - 1]) < 12 and np.mean(gray[r0:r1, c - 1]) < 195 and np.mean(chroma[r0:r1, c - 1]) < 18:
                        v_border[r0:r1, c - 1] = True
                    if c + 1 < w and np.std(gray[r0:r1, c + 1]) < 12 and np.mean(gray[r0:r1, c + 1]) < 195 and np.mean(chroma[r0:r1, c + 1]) < 18:
                        v_border[r0:r1, c + 1] = True

    border_mask = h_border | v_border

    # Vista 1: Normalización por fondo horizontal local (percentil 75)
    bg = np.full_like(gray, 255.0)
    for c0 in range(0, w, 40):
        c1 = min(w, c0 + 40)
        p75 = np.percentile(gray[:, c0:c1], 75, axis=1, keepdims=True)
        bg[:, c0:c1] = np.maximum(p75, 170.0)
    diff = np.maximum(0.0, bg - gray)
    diff[border_mask] = 0.0
    norm1 = np.clip(255.0 - diff * 2.5, 0, 255).astype(np.uint8)

    # Vista 2: Contraste directo sin bordes (ideal para celdas con fondo azul claro T1)
    clean2 = gray.copy()
    clean2[border_mask] = 255.0
    norm2 = np.where(clean2 > 188, 255, np.clip((clean2 - 45) * 1.45, 0, 255)).astype(np.uint8)

    gray_u8 = np.clip(gray, 0, 255).astype(np.uint8)
    sep = np.full((20, w), 255, dtype=np.uint8)
    stacked = np.vstack([gray_u8, sep, norm1, sep, norm2])
    h_total = stacked.shape[0]
    scale = max(1, min(3, 8500 // max(1, w, h_total)))
    img_big = Image.fromarray(stacked).resize((w * scale, h_total * scale), Image.Resampling.BICUBIC)

    data_dir = Path(__file__).parent.parent / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    raw_words = _ejecutar_win_ocr(img_big, scale, data_dir, tag="triple")

    if not raw_words:
        raise ValueError("El motor OCR no detectó texto en la imagen subida.")

    band_stride = h + 20
    words = []
    for w_it in raw_words:
        w_copy = dict(w_it)
        if w_copy["y"] >= (2 * band_stride):
            w_copy["y"] = round(w_copy["y"] - (2 * band_stride), 1)
            w_copy["pass"] = 2
        elif w_copy["y"] >= band_stride:
            w_copy["y"] = round(w_copy["y"] - band_stride, 1)
            w_copy["pass"] = 1
        else:
            w_copy["pass"] = 0
        w_copy["xc"] = round(w_copy["x"] + w_copy["w"] / 2.0, 1)
        w_copy["yc"] = round(w_copy["y"] + w_copy["h"] / 2.0, 1)
        words.append(w_copy)

    # Detectar número de semana (ej. PROGRAMA SEMANA 46) sin confundir dígitos truncados como "4?"
    full_text = " ".join(str(w_i["t"]) for w_i in words)
    m_sem = re.search(r"SEMA\S*\s*(\d{1,2})(?![?\w])", full_text, re.IGNORECASE)
    if m_sem:
        semana_num = int(m_sem.group(1))
    else:
        top_nums = [int(w_i["t"]) for w_i in words if w_i["y"] < 30 and re.fullmatch(r"\d{1,2}", str(w_i["t"]))]
        semana_num = top_nums[0] if top_nums else datetime.now().isocalendar()[1]
    semana_label, rango_fechas, fechas, dias_etiquetas = calcular_fechas_semana(semana_num)

    # Unir tokens numéricos adyacentes en una misma celda (ej. "1," + "980" -> "1,980")
    merged_words = []
    for p_id in (0, 1, 2):
        p_words = sorted([w_i for w_i in words if w_i["pass"] == p_id], key=lambda k: k["yc"])
        rows_p = []
        for wi in p_words:
            if not rows_p or abs(wi["yc"] - rows_p[-1]["yc"]) > 5.0:
                rows_p.append({"yc": wi["yc"], "items": [wi]})
            else:
                rows_p[-1]["items"].append(wi)
                rows_p[-1]["yc"] = float(np.mean([x["yc"] for x in rows_p[-1]["items"]]))
        for rp in rows_p:
            items = sorted(rp["items"], key=lambda k: k["x"])
            i = 0
            while i < len(items):
                curr = dict(items[i])
                while (i + 1) < len(items) and curr["x"] > (w * 0.32) and re.search(r"\d", str(curr["t"])):
                    nxt = items[i + 1]
                    gap = nxt["x"] - (curr["x"] + curr["w"])
                    if gap < 14.0 and re.search(r"\d", str(nxt["t"])):
                        curr["t"] = str(curr["t"]) + str(nxt["t"])
                        curr["w"] = (nxt["x"] + nxt["w"]) - curr["x"]
                        curr["xc"] = round(curr["x"] + curr["w"] / 2.0, 1)
                        i += 1
                    else:
                        break
                merged_words.append(curr)
                i += 1

    # Detectar fila de encabezados (Lunes..Viernes, Total general, PDN)
    day_sub = ("lun", "mar", "mie", "mié", "mér", "mer", "mior", "jue", "juo", "vie", "mom")
    header_words = [
        w_it for w_it in merged_words
        if any(ds in str(w_it["t"]).lower() for ds in day_sub) and w_it["yc"] < (h * 0.35)
    ]
    header_y = float(np.median([w_it["yc"] for w_it in header_words])) if header_words else 54.0

    col_centers = {}
    for w_it in merged_words:
        if abs(w_it["yc"] - header_y) <= 10.0:
            tl = str(w_it["t"]).lower()
            if "lun" in tl:
                col_centers[0] = w_it["xc"]
            elif "mar" in tl:
                col_centers[1] = w_it["xc"]
            elif any(k in tl for k in ("mie", "mié", "mér", "mer", "mior", "rcol")):
                col_centers[2] = w_it["xc"]
            elif "jue" in tl or "juo" in tl:
                col_centers[3] = w_it["xc"]
            elif "vie" in tl or "mom" in tl:
                col_centers[4] = w_it["xc"]
            elif "total" in tl:
                col_centers["total"] = w_it["x"] + 28.0
            elif "pdn" in tl or "pon" in tl:
                col_centers["pdn"] = w_it["xc"]

    # Interpolar columnas de días faltantes si al menos se detectaron 2 encabezados de día
    known_days = sorted(k for k in col_centers if isinstance(k, int))
    if len(known_days) >= 2 and len(known_days) < 5:
        xs_k = np.array(known_days, dtype=float)
        ys_k = np.array([col_centers[k] for k in known_days], dtype=float)
        slope, intercept = np.polyfit(xs_k, ys_k, 1)
        for d_idx in range(5):
            if d_idx not in col_centers:
                col_centers[d_idx] = round(float(slope * d_idx + intercept), 1)

    if "total" in col_centers and "pdn" not in col_centers:
        col_centers["pdn"] = round(col_centers["total"] + 86.0, 1)

    # Fila inferior de Total General
    bottom_candidates = [
        w_it for w_it in merged_words
        if w_it["yc"] > (header_y + 80) and w_it["x"] < (w * 0.20) and "total" in str(w_it["t"]).lower()
    ]
    bottom_y = float(np.median([w_it["yc"] for w_it in bottom_candidates])) if bottom_candidates else (h - 8.0)

    # Agrupar nombres de SKU a la izquierda (antes de la columna de turnos T1/T2)
    sku_max_x = min(308.0, col_centers.get(0, w * 0.40) - 115.0)
    left_words = [
        w_it for w_it in merged_words
        if w_it["x"] < sku_max_x and (header_y + 8.0) < w_it["yc"] < (bottom_y - 4.0)
    ]
    left_words.sort(key=lambda x: x["yc"])
    sku_lines = []
    for lw in left_words:
        if not sku_lines or abs(lw["yc"] - sku_lines[-1]["yc"]) > 12.0:
            sku_lines.append({"yc": lw["yc"], "words": [lw]})
        else:
            sku_lines[-1]["words"].append(lw)
            sku_lines[-1]["yc"] = float(np.mean([w_i["yc"] for w_i in sku_lines[-1]["words"]]))

    sku_entries = []
    kw_sku = ("MINALBA", "SPARKLING", "LIMON", "COCO", "NARANJA", "TORON", "355", "600", "1,5", "1.5", "5L", "1000", "500")
    for sl in sku_lines:
        candidatos = []
        for p_idx in (0, 1, 2):
            p_w = sorted([w_i for w_i in sl["words"] if w_i["pass"] == p_idx], key=lambda x: x["x"])
            t_pass = " ".join(str(w_i["t"]) for w_i in p_w).strip()
            if t_pass:
                limp_p = limpiar_nombre_sku_ocr(t_pass).upper()
                hits = sum(1 for kw in kw_sku if kw in limp_p)
                candidatos.append((hits, len(t_pass), 1 if p_idx == 0 else 0, t_pass))
        best_txt = max(candidatos)[3] if candidatos else ""
        up = best_txt.upper()
        if "MINAL" in up or "SPARK" in up or "AGUA" in up or "PET" in up:
            sku_entries.append({"sku_raw": best_txt, "yc": sl["yc"]})

    n_skus = len(sku_entries)
    if n_skus == 0:
        raise ValueError("No se encontraron filas de SKUs en la imagen subida.")

    table_top = header_y + 6.5
    table_bot = bottom_y - 6.5
    band_h = (table_bot - table_top) / float(n_skus)

    t1_mat = np.zeros((n_skus, 5), dtype=int)
    t2_mat = np.zeros((n_skus, 5), dtype=int)
    t1_seen = np.zeros((n_skus, 5), dtype=bool)
    t2_seen = np.zeros((n_skus, 5), dtype=bool)
    row_totals = [None] * n_skus
    row_pdns = [None] * n_skus

    all_col_keys = [0, 1, 2, 3, 4, "total", "pdn"]
    min_num_x = sku_max_x + 45.0

    for w_it in merged_words:
        yc = w_it["yc"]
        xc = w_it["xc"]
        if xc < min_num_x or yc <= (table_top - 1.5) or yc >= (table_bot + 1.5):
            continue
        best_col = None
        best_dist = 999.0
        for ck in all_col_keys:
            if ck in col_centers:
                d = abs(xc - col_centers[ck])
                if d < best_dist:
                    best_dist = d
                    best_col = ck
        if best_col is None or best_dist > 45.0:
            continue

        val = _parse_num_ocr(w_it["t"], is_decimal_col=(best_col in ("total", "pdn")))
        if val is None:
            continue

        sku_idx = int(np.clip(np.floor((yc - table_top) / band_h), 0, n_skus - 1))
        band_top = table_top + sku_idx * band_h
        rel_y = (yc - band_top) / band_h

        if best_col in (0, 1, 2, 3, 4):
            if rel_y < 0.5:
                if val > t1_mat[sku_idx, best_col]:
                    t1_mat[sku_idx, best_col] = val
                t1_seen[sku_idx, best_col] = True
            else:
                if val > t2_mat[sku_idx, best_col]:
                    t2_mat[sku_idx, best_col] = val
                t2_seen[sku_idx, best_col] = True
        elif best_col == "total":
            if row_totals[sku_idx] is None or val > row_totals[sku_idx]:
                row_totals[sku_idx] = val
        elif best_col == "pdn":
            if row_pdns[sku_idx] is None or val > row_pdns[sku_idx]:
                row_pdns[sku_idx] = val

    # Extraer fila inferior de totales diarios de planta
    col_totals = [None] * 5
    for w_it in merged_words:
        if abs(w_it["yc"] - bottom_y) <= 8.0 and w_it["xc"] >= min_num_x:
            best_col = None
            best_dist = 999.0
            for ck in (0, 1, 2, 3, 4):
                if ck in col_centers:
                    d = abs(w_it["xc"] - col_centers[ck])
                    if d < best_dist:
                        best_dist = d
                        best_col = ck
            if best_col is not None and best_dist <= 45.0:
                val = _parse_num_ocr(w_it["t"], is_decimal_col=False)
                if val is not None and (col_totals[best_col] is None or val > col_totals[best_col]):
                    col_totals[best_col] = val

    # Reconciliación matemática cruzada fila/columna si alguna celda no fue vista
    for i in range(n_skus):
        rt = row_totals[i]
        curr_row_sum = int(np.sum(t1_mat[i, :] + t2_mat[i, :]))
        if rt is not None and curr_row_sum > 0 and abs(rt - curr_row_sum * 10) <= 10:
            rt = rt // 10
            row_totals[i] = rt
        if rt is not None and rt > curr_row_sum:
            row_diff = rt - curr_row_sum
            for j in range(5):
                ct = col_totals[j]
                if ct is not None:
                    curr_col_sum = int(np.sum(t1_mat[:, j] + t2_mat[:, j]))
                    if (ct - curr_col_sum) == row_diff:
                        if not t1_seen[i, j]:
                            t1_mat[i, j] = row_diff
                            t1_seen[i, j] = True
                        elif not t2_seen[i, j]:
                            t2_mat[i, j] = row_diff
                            t2_seen[i, j] = True
                        break

    # Construir diccionario estructurado para guardar_plan_semanal_db
    lineas_out = {
        "L1": {"nombre": "Línea 1 · 355ml", "skus": []},
        "L2": {"nombre": "Línea 2 · 1.5L / 600ml", "skus": []},
        "L3": {"nombre": "Línea 3 · 5L", "skus": []},
        "L4": {"nombre": "Línea 4 · Sparkling", "skus": []}
    }

    for i, se in enumerate(sku_entries):
        meta_sku = identificar_sku_minalba(se["sku_raw"], db_module)
        lid = meta_sku["linea"]
        row_sum = int(np.sum(t1_mat[i, :] + t2_mat[i, :]))
        pdn_val = row_pdns[i] if row_pdns[i] is not None else row_sum
        if pdn_val > 0 and row_sum > 0 and abs(pdn_val - row_sum * 10) <= 100:
            pdn_val = pdn_val // 10

        cant_cajas = {}
        turnos_sku = {}
        for j, f_str in enumerate(fechas):
            c1 = int(t1_mat[i, j])
            c2 = int(t2_mat[i, j])
            cant_cajas[f_str] = c1 + c2
            turnos_sku[f_str] = {"T1": c1, "T2": c2}
        cant_cajas["total"] = row_sum
        cant_cajas["pdn"] = int(pdn_val)

        lineas_out[lid]["skus"].append({
            "sku": meta_sku["sku"],
            "sku_codigo": meta_sku["sku_codigo"],
            "cajas_por_paleta": meta_sku["cajas_por_paleta"],
            "pdn": int(pdn_val),
            "cantidades_cajas": cant_cajas,
            "turnos": turnos_sku
        })

    plan_extraido = {
        "semana": semana_label,
        "rango_fechas": rango_fechas,
        "fechas": fechas,
        "dias_etiquetas": dias_etiquetas,
        "lineas": lineas_out
    }
    return db_module.guardar_plan_semanal_db(plan_extraido)


def _limpiar_entero_celda(val) -> int:
    if val is None:
        return 0
    if isinstance(val, (int, float)):
        if np.isnan(val):
            return 0
        return int(round(float(val)))
    s = str(val).strip()
    if not s or s in ("-", ".", "—", "–", "N/A", "None"):
        return 0
    s = s.replace(" ", "")
    m_dec = re.match(r"^([0-9.,]+)[.,]0+$", s)
    if m_dec:
        s = m_dec.group(1)
    digits = re.sub(r"[^0-9-]", "", s)
    try:
        return max(0, int(digits))
    except Exception:
        return 0


def parsear_plan_desde_excel_o_csv(file_bytes: bytes, filename: str, db_module) -> dict:
    """
    Extrae el Plan Semanal desde un archivo Excel (.xlsx) o CSV (.csv),
    soportando tanto el formato matricial de Minalba (SKU + filas T1/T2 + Lunes..Viernes + PDN)
    como el formato tabular Power BI (Fact_Plan_Semanal).
    Persiste directamente en SQLite (data/produccion.db).
    """
    fname = (filename or "").lower()
    rows = []

    if fname.endswith(".csv"):
        text = file_bytes.decode("utf-8-sig", errors="replace")
        delim = ";" if text.count(";") > text.count(",") else ","
        reader = csv.reader(io.StringIO(text), delimiter=delim)
        rows = [list(r) for r in reader]
    else:
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        # Preferir hoja Programa_Semanal_Minalba o la primera hoja
        sheet_name = wb.sheetnames[0]
        for sn in wb.sheetnames:
            if "programa" in sn.lower() or "semana" in sn.lower() or "plan" in sn.lower():
                sheet_name = sn
                break
        ws = wb[sheet_name]
        for r in ws.iter_rows(values_only=True):
            rows.append(["" if c is None else c for c in r])

    if not rows:
        raise ValueError("El archivo Excel/CSV está vacío.")

    # Verificar si es formato tabular plano (Fact_Plan_Semanal)
    first_non_empty = next((r for r in rows if any(str(c).strip() for c in r)), [])
    headers_norm = [_sin_acentos(str(c)).strip().lower() for c in first_non_empty]
    if "cajas_t1" in headers_norm and "fecha" in headers_norm and "sku" in headers_norm:
        idx_sem = headers_norm.index("semana") if "semana" in headers_norm else -1
        idx_sku = headers_norm.index("sku")
        idx_fecha = headers_norm.index("fecha")
        idx_t1 = headers_norm.index("cajas_t1")
        idx_t2 = headers_norm.index("cajas_t2") if "cajas_t2" in headers_norm else -1
        idx_pdn = headers_norm.index("pdn_meta") if "pdn_meta" in headers_norm else -1

        fechas_set = []
        sku_buckets = {}
        semana_txt = None
        for r in rows[1:]:
            if not any(str(c).strip() for c in r):
                continue
            sku_str = str(r[idx_sku]).strip()
            f_str = str(r[idx_fecha]).strip()[:10]
            if not sku_str or not f_str:
                continue
            if idx_sem >= 0 and not semana_txt and str(r[idx_sem]).strip():
                semana_txt = str(r[idx_sem]).strip()
            if f_str not in fechas_set:
                fechas_set.append(f_str)
            c1 = _limpiar_entero_celda(r[idx_t1])
            c2 = _limpiar_entero_celda(r[idx_t2]) if idx_t2 >= 0 else 0
            pdn_v = _limpiar_entero_celda(r[idx_pdn]) if idx_pdn >= 0 else 0
            if sku_str not in sku_buckets:
                sku_buckets[sku_str] = {"turnos": {}, "pdn": pdn_v}
            sku_buckets[sku_str]["turnos"][f_str] = {"T1": c1, "T2": c2}
            if pdn_v > 0:
                sku_buckets[sku_str]["pdn"] = pdn_v

        fechas_set.sort()
        m_sem = re.search(r"(\d{1,2})", str(semana_txt or ""))
        sem_num = int(m_sem.group(1)) if m_sem else datetime.now().isocalendar()[1]
        sem_label, rango_f, fechas_calc, etiq_calc = calcular_fechas_semana(sem_num)
        fechas_final = fechas_set if len(fechas_set) == 5 else fechas_calc

        lineas_out = {
            "L1": {"nombre": "Línea 1 · 355ml", "skus": []},
            "L2": {"nombre": "Línea 2 · 1.5L / 600ml", "skus": []},
            "L3": {"nombre": "Línea 3 · 5L", "skus": []},
            "L4": {"nombre": "Línea 4 · Sparkling", "skus": []}
        }
        for sku_s, b_data in sku_buckets.items():
            meta = identificar_sku_minalba(sku_s, db_module)
            lid = meta["linea"]
            cant_c = {}
            turnos_s = {}
            tot_s = 0
            for f_s in fechas_final:
                t_pair = b_data["turnos"].get(f_s, {"T1": 0, "T2": 0})
                c_dia = int(t_pair["T1"]) + int(t_pair["T2"])
                cant_c[f_s] = c_dia
                turnos_s[f_s] = t_pair
                tot_s += c_dia
            pdn_final = b_data["pdn"] if b_data["pdn"] > 0 else tot_s
            cant_c["total"] = tot_s
            cant_c["pdn"] = pdn_final
            lineas_out[lid]["skus"].append({
                "sku": meta["sku"],
                "sku_codigo": meta["sku_codigo"],
                "cajas_por_paleta": meta["cajas_por_paleta"],
                "pdn": pdn_final,
                "cantidades_cajas": cant_c,
                "turnos": turnos_s
            })

        return db_module.guardar_plan_semanal_db({
            "semana": semana_txt or sem_label,
            "rango_fechas": rango_f,
            "fechas": fechas_final,
            "dias_etiquetas": etiq_calc,
            "lineas": lineas_out
        })

    # Formato Matricial Minalba (PROGRAMA SEMANA XX, columnas Lunes..Viernes, filas T1/T2)
    semana_num = datetime.now().isocalendar()[1]
    header_row_idx = None
    col_map = {}

    for r_idx, r in enumerate(rows):
        row_text = " ".join(str(c) for c in r if c is not None)
        m_sem = re.search(r"SEMANA\s*(\d{1,2})", row_text, re.IGNORECASE)
        if m_sem:
            semana_num = int(m_sem.group(1))
        norms = [_sin_acentos(str(c)).strip().lower() for c in r]
        if any("lunes" in n for n in norms) and any("martes" in n for n in norms):
            header_row_idx = r_idx
            for c_idx, n in enumerate(norms):
                if "sku" in n or "producto" in n:
                    col_map["sku"] = c_idx
                elif "turno" in n:
                    col_map["turno"] = c_idx
                elif "lunes" in n:
                    col_map[0] = c_idx
                elif "martes" in n:
                    col_map[1] = c_idx
                elif "miercoles" in n:
                    col_map[2] = c_idx
                elif "jueves" in n:
                    col_map[3] = c_idx
                elif "viernes" in n:
                    col_map[4] = c_idx
                elif "total" in n:
                    col_map["total"] = c_idx
                elif "pdn" in n:
                    col_map["pdn"] = c_idx
            break

    if header_row_idx is None or 0 not in col_map:
        raise ValueError("No se encontró la fila de encabezados (Lunes a Viernes) en el archivo Excel/CSV.")

    sku_col = col_map.get("sku", 0)
    turno_col = col_map.get("turno", sku_col + 1 if col_map.get(0, 2) > sku_col + 1 else None)
    semana_label, rango_fechas, fechas, dias_etiquetas = calcular_fechas_semana(semana_num)

    sku_records = []
    curr_rec = None

    for r in rows[header_row_idx + 1:]:
        if not any(str(c).strip() for c in r):
            continue
        raw_sku = str(r[sku_col]).strip() if sku_col < len(r) else ""
        if "total general" in raw_sku.lower() or raw_sku.lower() == "total":
            break

        raw_turno = ""
        if turno_col is not None and turno_col < len(r):
            raw_turno = str(r[turno_col]).strip().upper()

        vals_dias = [_limpiar_entero_celda(r[col_map[d]]) if col_map.get(d) is not None and col_map[d] < len(r) else 0 for d in range(5)]
        val_tot = _limpiar_entero_celda(r[col_map["total"]]) if "total" in col_map and col_map["total"] < len(r) else 0
        val_pdn = _limpiar_entero_celda(r[col_map["pdn"]]) if "pdn" in col_map and col_map["pdn"] < len(r) else 0

        if raw_sku and "MINALBA" in raw_sku.upper():
            # En hojas donde el nombre del SKU está en la fila T1 o en la fila T2 (celda combinada o inferior)
            if raw_turno == "T2" and curr_rec is not None and not curr_rec.get("sku_finalizado"):
                curr_rec["sku"] = raw_sku
                curr_rec["t2"] = vals_dias
                if val_tot > 0:
                    curr_rec["total"] = val_tot
                if val_pdn > 0:
                    curr_rec["pdn"] = val_pdn
                curr_rec["sku_finalizado"] = True
            else:
                curr_rec = {
                    "sku": raw_sku,
                    "t1": vals_dias if raw_turno != "T2" else [0] * 5,
                    "t2": vals_dias if raw_turno == "T2" else [0] * 5,
                    "total": val_tot,
                    "pdn": val_pdn,
                    "sku_finalizado": (raw_turno not in ("T1", "T2"))
                }
                sku_records.append(curr_rec)
        elif raw_turno in ("T1", "T2"):
            if raw_turno == "T1":
                curr_rec = {
                    "sku": "",
                    "t1": vals_dias,
                    "t2": [0] * 5,
                    "total": val_tot,
                    "pdn": val_pdn,
                    "sku_finalizado": False
                }
                sku_records.append(curr_rec)
            elif raw_turno == "T2" and curr_rec is not None:
                curr_rec["t2"] = vals_dias
                if val_tot > 0:
                    curr_rec["total"] = val_tot
                if val_pdn > 0:
                    curr_rec["pdn"] = val_pdn
                curr_rec["sku_finalizado"] = True

    lineas_out = {
        "L1": {"nombre": "Línea 1 · 355ml", "skus": []},
        "L2": {"nombre": "Línea 2 · 1.5L / 600ml", "skus": []},
        "L3": {"nombre": "Línea 3 · 5L", "skus": []},
        "L4": {"nombre": "Línea 4 · Sparkling", "skus": []}
    }

    for rec in sku_records:
        if not rec.get("sku"):
            continue
        meta = identificar_sku_minalba(rec["sku"], db_module)
        lid = meta["linea"]
        cant_c = {}
        turnos_s = {}
        row_sum = 0
        for d_idx, f_str in enumerate(fechas):
            c1 = int(rec["t1"][d_idx])
            c2 = int(rec["t2"][d_idx])
            if c1 > 0 and c2 == 0 and rec.get("sku_finalizado") and turno_col is None:
                # Si el Excel no tenía columna T1/T2 separada, repartir según línea
                if lid == "L4":
                    c1, c2 = 0, c1
                elif lid == "L3":
                    c1, c2 = c1, 0
                else:
                    tot_d = c1
                    c1 = int(round(tot_d * (8.5 / 16.5)))
                    c2 = max(0, tot_d - c1)
            cant_c[f_str] = c1 + c2
            turnos_s[f_str] = {"T1": c1, "T2": c2}
            row_sum += (c1 + c2)

        pdn_val = rec["pdn"] if rec["pdn"] > 0 else (rec["total"] if rec["total"] > 0 else row_sum)
        cant_c["total"] = row_sum
        cant_c["pdn"] = pdn_val
        lineas_out[lid]["skus"].append({
            "sku": meta["sku"],
            "sku_codigo": meta["sku_codigo"],
            "cajas_por_paleta": meta["cajas_por_paleta"],
            "pdn": pdn_val,
            "cantidades_cajas": cant_c,
            "turnos": turnos_s
        })

    return db_module.guardar_plan_semanal_db({
        "semana": semana_label,
        "rango_fechas": rango_fechas,
        "fechas": fechas,
        "dias_etiquetas": dias_etiquetas,
        "lineas": lineas_out
    })


def obtener_dataset_powerbi(db_module, fecha_str: Optional[str] = None) -> dict:
    """
    Construye el modelo Estrella (Star Schema) en vivo desde SQLite (data/produccion.db)
    para conexión directa desde Power BI Desktop (Obtener datos -> Web) o exportación Excel.
    """
    if not fecha_str:
        fecha_str = datetime.now().strftime("%Y-%m-%d")

    plan = db_module.get_plan_semanal()
    fechas = plan.get("fechas") or []
    etiquetas = plan.get("dias_etiquetas") or []
    semana = plan.get("semana", "")

    # 1. Dim_Catalogo_SKUs
    dim_skus = db_module.get_catalogo_skus()

    # 2. Fact_Plan_Semanal
    fact_plan = []
    for lid in ["L1", "L2", "L3", "L4"]:
        l_obj = (plan.get("lineas") or {}).get(lid) or {}
        for s_it in (l_obj.get("skus") or []):
            cpp = max(1, int(s_it.get("cajas_por_paleta") or 90))
            pdn_meta = int(s_it.get("pdn") or (s_it.get("cantidades_cajas") or {}).get("pdn", 0) or 0)
            tot_sku = int((s_it.get("cantidades_cajas") or {}).get("total", 0) or 0)
            for idx_f, f_dia in enumerate(fechas):
                etq_dia = etiquetas[idx_f] if idx_f < len(etiquetas) else f_dia
                t_dia = (s_it.get("turnos") or {}).get(f_dia) or {}
                c_t1 = int(t_dia.get("T1", 0) or 0)
                c_t2 = int(t_dia.get("T2", 0) or 0)
                c_tot = int((s_it.get("cantidades_cajas") or {}).get(f_dia, c_t1 + c_t2) or 0)
                fact_plan.append({
                    "Semana": semana,
                    "Linea": lid,
                    "Nombre_Linea": l_obj.get("nombre", lid),
                    "SKU_Codigo": s_it.get("sku_codigo", ""),
                    "SKU": s_it.get("sku", ""),
                    "Cajas_Por_Paleta": cpp,
                    "Fecha": f_dia,
                    "Dia_Semana": etq_dia,
                    "Cajas_T1": c_t1,
                    "Cajas_T2": c_t2,
                    "Cajas_Total_Dia": c_tot,
                    "Paletas_T1": round(c_t1 / float(cpp), 2),
                    "Paletas_T2": round(c_t2 / float(cpp), 2),
                    "Paletas_Total_Dia": round(c_tot / float(cpp), 2),
                    "Total_General_SKU_Semana": tot_sku
                })

    # 3. KPIs_Ejecutivos_Lineas
    kpis_lineas = []
    for lid in ["L1", "L2", "L3", "L4"]:
        try:
            k_man = db_module.get_kpis_linea_manual(lid, fecha_str=fecha_str, turno_filtro="DIA")
            cat_cpp = db_module.get_cat_cpp_linea(lid, fecha_str=fecha_str, turno_filtro="DIA")
            kpis_lineas.append({
                "Fecha": fecha_str,
                "Linea": lid,
                "Nombre_Linea": k_man.get("nombre_linea", lid),
                "Producto_Activo": k_man.get("producto", ""),
                "Cajas_Reales": int(k_man.get("cajas_conformes", 0) or 0),
                "Cajas_Plan_Dia": int(k_man.get("meta_cajas", 0) or 0),
                "Paletas_Reales": int(k_man.get("paletas_conformes", 0) or 0),
                "Paletas_Plan_Dia": int(k_man.get("meta_paletas", 0) or 0),
                "Cumplimiento_Plan_Pct": float(k_man.get("cumplimiento_pct", 0.0) or 0.0),
                "CAT_Pct": float(cat_cpp.get("cat_pct", 0.0) or 0.0),
                "CPP_Pct": float(cat_cpp.get("cpp_pct", 0.0) or 0.0),
                "OEE_Global_Pct": float(k_man.get("oee", 0.0) or 0.0),
                "Disponibilidad_Pct": float(k_man.get("disponibilidad", 0.0) or 0.0),
                "Rendimiento_Pct": float(k_man.get("rendimiento", 0.0) or 0.0),
                "Calidad_Pct": float(k_man.get("calidad", 100.0) or 100.0),
                "Minutos_Operativos": float(k_man.get("minutos_operativos", 0.0) or 0.0),
                "Minutos_Parada": float(k_man.get("minutos_parada", 0.0) or 0.0)
            })
        except Exception:
            pass

    # 4. Consultar tablas transaccionales reales en SQLite (cortes_produccion, paradas, inspecciones)
    conn = db_module.get_connection()
    try:
        cortes_rows = conn.execute("""
            SELECT id, linea, timestamp, turno, lote, producto, meta_paletas,
                   paletas_corte, paletas_acumuladas, ticket_inicio, ticket_fin,
                   cajas_por_paleta, cajas_conformes, cajas_mermas,
                   minutos_operativos, minutos_parada, causa_parada, operador, observaciones
            FROM cortes_produccion
            ORDER BY timestamp DESC
            LIMIT 500
        """).fetchall()
        fact_cortes = [dict(r) for r in cortes_rows]

        paradas_rows = conn.execute("""
            SELECT id, linea, inicio, fin, ROUND(duracion_s / 60.0, 2) AS duracion_min,
                   causa, tipo_parada, turno, justificada, operador, comentarios
            FROM paradas
            ORDER BY inicio DESC
            LIMIT 500
        """).fetchall()
        fact_paradas = [dict(r) for r in paradas_rows]

        insp_rows = conn.execute("""
            SELECT substr(timestamp, 1, 10) AS fecha,
                   linea,
                   turno,
                   COUNT(*) AS total_inspecciones,
                   SUM(CASE WHEN resultado='OK' THEN 1 ELSE 0 END) AS conformes_ok,
                   SUM(CASE WHEN resultado!='OK' THEN 1 ELSE 0 END) AS defectos_nok
            FROM inspecciones
            GROUP BY substr(timestamp, 1, 10), linea, turno
            ORDER BY fecha DESC
            LIMIT 200
        """).fetchall()
        fact_inspecciones = [dict(r) for r in insp_rows]
    finally:
        conn.close()

    return {
        "metadata": {
            "planta": "Empresas Polar · Planta Minalba San Pedro (RP06)",
            "motor_bd": "SQLite (data/produccion.db)",
            "semana_activa": semana,
            "fecha_consulta": fecha_str,
            "generado_en": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        },
        "KPIs_Ejecutivos_Lineas": kpis_lineas,
        "Fact_Plan_Semanal": fact_plan,
        "Fact_Cortes_Produccion": fact_cortes,
        "Fact_Paradas_Bitacora": fact_paradas,
        "Fact_Inspecciones_Calidad": fact_inspecciones,
        "Dim_Catalogo_SKUs": dim_skus
    }


def _autoajustar_columnas(ws):
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val_str = str(cell.value or "")
            if len(val_str) > max_len:
                max_len = len(val_str)
        ws.column_dimensions[col_letter].width = max(11, min(42, max_len + 3))


def generar_workbook_powerbi_excel(db_module, fecha_str: Optional[str] = None, linea_id: Optional[str] = None) -> bytes:
    """
    Genera un libro Excel (.xlsx) corporativo multi-hoja listo para Power BI Desktop
    y compatible para re-importación directa del Programa Semanal.
    """
    dataset = obtener_dataset_powerbi(db_module, fecha_str=fecha_str)
    plan = db_module.get_plan_semanal()
    fechas = plan.get("fechas") or []
    semana = plan.get("semana") or "46"
    m_sem = re.search(r"^(\d+)", str(semana).strip())
    sem_corto = m_sem.group(1) if m_sem else semana

    wb = openpyxl.Workbook()

    # Estilos corporativos Minalba
    header_fill = PatternFill("solid", fgColor="8EA9DB")
    t1_fill = PatternFill("solid", fgColor="D9E1F2")
    sku_fill = PatternFill("solid", fgColor="D9D9D9")
    total_fill = PatternFill("solid", fgColor="FFFF00")
    navy_fill = PatternFill("solid", fgColor="0F172A")

    font_title = Font(name="Calibri", size=11, bold=True, color="000000")
    font_header = Font(name="Calibri", size=10, bold=True, color="000000")
    font_header_white = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    font_cell = Font(name="Calibri", size=10, bold=False, color="000000")
    font_bold = Font(name="Calibri", size=10, bold=True, color="000000")

    thin_side = Side(style="thin", color="595959")
    thick_side = Side(style="medium", color="000000")
    border_cell = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    border_box = Border(left=thick_side, right=thick_side, top=thick_side, bottom=thick_side)

    # ── HOJA 1: Programa_Semanal_Minalba (Formato idéntico al cuadro oficial Minalba) ──
    ws1 = wb.active
    ws1.title = "Programa_Semanal_Minalba"

    ws1.cell(row=2, column=5, value=f"PROGRAMA SEMANA {sem_corto}").font = font_title
    headers_p1 = ["SKU", "Turno", "Lunes", "Martes", "Miercoles", "Jueves", "Viernes", "Total general"]
    for c_i, h_text in enumerate(headers_p1, start=1):
        c = ws1.cell(row=4, column=c_i, value=h_text if h_text != "Turno" else "")
        c.fill = header_fill
        c.font = font_header
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border_cell

    curr_row = 5
    for lid in ["L1", "L2", "L3", "L4"]:
        l_obj = (plan.get("lineas") or {}).get(lid) or {}
        for s_it in (l_obj.get("skus") or []):
            sku_name = s_it.get("sku", "")
            tot_sku = int((s_it.get("cantidades_cajas") or {}).get("total", 0) or 0)

            # Fila T1 y Fila T2
            r_t1 = curr_row
            r_t2 = curr_row + 1

            c_sku1 = ws1.cell(row=r_t1, column=1, value=sku_name)
            c_sku2 = ws1.cell(row=r_t2, column=1, value=sku_name)
            ws1.merge_cells(start_row=r_t1, start_column=1, end_row=r_t2, end_column=1)
            c_sku1.fill = sku_fill
            c_sku2.fill = sku_fill
            c_sku1.font = font_cell
            c_sku1.alignment = Alignment(horizontal="left", vertical="bottom")
            c_sku1.border = border_cell
            c_sku2.border = border_cell

            c_tr1 = ws1.cell(row=r_t1, column=2, value="T1")
            c_tr1.fill = t1_fill
            c_tr1.font = font_cell
            c_tr1.border = border_cell

            c_tr2 = ws1.cell(row=r_t2, column=2, value="T2")
            c_tr2.font = font_cell
            c_tr2.border = border_cell

            for d_i in range(5):
                f_str = fechas[d_i] if d_i < len(fechas) else ""
                t_pair = (s_it.get("turnos") or {}).get(f_str) or {}
                v1 = int(t_pair.get("T1", 0) or 0)
                v2 = int(t_pair.get("T2", 0) or 0)

                cell1 = ws1.cell(row=r_t1, column=3 + d_i, value=v1 if v1 > 0 else None)
                cell1.fill = t1_fill
                cell1.font = font_cell
                cell1.number_format = "#,##0"
                cell1.alignment = Alignment(horizontal="right", vertical="center")
                cell1.border = border_cell

                cell2 = ws1.cell(row=r_t2, column=3 + d_i, value=v2 if v2 > 0 else None)
                cell2.font = font_cell
                cell2.number_format = "#,##0"
                cell2.alignment = Alignment(horizontal="right", vertical="center")
                cell2.border = border_cell

            c_tot = ws1.cell(row=r_t1, column=8, value=tot_sku if tot_sku > 0 else None)
            ws1.merge_cells(start_row=r_t1, start_column=8, end_row=r_t2, end_column=8)
            c_tot.font = font_cell
            c_tot.number_format = "#,##0"
            c_tot.alignment = Alignment(horizontal="right", vertical="center")
            c_tot.border = border_box
            ws1.cell(row=r_t2, column=8).border = border_box

            curr_row += 2

    # Fila Total general
    c_tg = ws1.cell(row=curr_row, column=1, value="Total general")
    c_tg.fill = total_fill
    c_tg.font = font_bold
    c_tg.border = border_cell
    ws1.cell(row=curr_row, column=2, value="").fill = total_fill
    ws1.cell(row=curr_row, column=2).border = border_cell

    tot_planta = plan.get("totales_diarios_planta") or {}
    for d_i in range(5):
        f_str = fechas[d_i] if d_i < len(fechas) else ""
        v_d = int(tot_planta.get(f_str, 0) or 0)
        cd = ws1.cell(row=curr_row, column=3 + d_i, value=v_d)
        cd.fill = total_fill
        cd.font = font_bold
        cd.number_format = "#,##0"
        cd.alignment = Alignment(horizontal="right", vertical="center")
        cd.border = border_cell

    ct_sem = ws1.cell(row=curr_row, column=8, value=int(tot_planta.get("total_semana", tot_planta.get("total", 0)) or 0))
    ct_sem.fill = total_fill
    ct_sem.font = font_bold
    ct_sem.number_format = "#,##0"
    ct_sem.border = border_cell

    _autoajustar_columnas(ws1)

    # ── Función auxiliar para crear hojas de tablas Power BI ──
    def _crear_hoja_tabla(titulo: str, registros: list):
        ws = wb.create_sheet(title=titulo)
        if not registros:
            ws.cell(row=1, column=1, value="Sin registros disponibles")
            return
        cols = list(registros[0].keys())
        for c_idx, col_name in enumerate(cols, start=1):
            hc = ws.cell(row=1, column=c_idx, value=col_name)
            hc.fill = navy_fill
            hc.font = font_header_white
            hc.alignment = Alignment(horizontal="center", vertical="center")
        for r_idx, reg in enumerate(registros, start=2):
            for c_idx, col_name in enumerate(cols, start=1):
                vc = ws.cell(row=r_idx, column=c_idx, value=reg.get(col_name))
                vc.font = font_cell
                vc.border = border_cell
        _autoajustar_columnas(ws)

    _crear_hoja_tabla("Fact_Plan_Semanal", dataset["Fact_Plan_Semanal"])
    _crear_hoja_tabla("KPIs_Ejecutivos_Lineas", dataset["KPIs_Ejecutivos_Lineas"])
    _crear_hoja_tabla("Fact_Cortes_Produccion", dataset["Fact_Cortes_Produccion"])
    _crear_hoja_tabla("Fact_Paradas_Bitacora", dataset["Fact_Paradas_Bitacora"])
    _crear_hoja_tabla("Fact_Inspecciones_Calidad", dataset["Fact_Inspecciones_Calidad"])
    _crear_hoja_tabla("Dim_Catalogo_SKUs", dataset["Dim_Catalogo_SKUs"])

    out_buf = io.BytesIO()
    wb.save(out_buf)
    return out_buf.getvalue()
